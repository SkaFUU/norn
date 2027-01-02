"""The Reolink driver against a pretend camera: reolink_aio is real, only its two transports are not."""

from __future__ import annotations

import io
import zipfile
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace

import httpx
import pytest
from reolink_aio.exceptions import ApiError, ReolinkConnectionError

from norn.drivers.base import DriverError
from norn.drivers.reolink import ReolinkDriver, ReolinkOptions

# The answer to message 199. netPort > 1: "I have an HTTP API".
ABILITIES = """<?xml version="1.0" encoding="UTF-8" ?>
<body><Support version="1.1"><netPort>{net_port}</netPort>
<item><chnID>0</chnID>{ai}<motion>1</motion></item></Support></body>"""
DEVICE = """<?xml version="1.0" encoding="UTF-8" ?>
<body><VersionInfo version="1.1"><name>Camera</name><type>RLC-410-5MP</type>
<firmwareVersion>v3.0.0.1_20010100</firmwareVersion></VersionInfo></body>"""
NETWORK = """<?xml version="1.0" encoding="UTF-8" ?>
<body><Ip version="1.1"><ip>192.0.2.1</ip><mac>00:00:5e:00:53:01</mac></Ip></body>"""
LED = """<?xml version="1.0" encoding="UTF-8" ?>
<body><LedState version="1.1"><channelId>0</channelId>
<state>auto</state><lightState>open</lightState></LedState></body>"""
PORTS = """<?xml version="1.0" encoding="UTF-8" ?>
<body><HttpPort version="1.1"><httpPort>80</httpPort><enable>1</enable></HttpPort>
<HttpsPort version="1.1"><httpsPort>443</httpsPort><enable>1</enable></HttpsPort></body>"""

Camera = Callable[..., tuple[ReolinkDriver, list[str]]]


@pytest.fixture
async def camera(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Camera]:
    drivers: list[ReolinkDriver] = []

    def make(ai: str, net_port: int = 55) -> tuple[ReolinkDriver, list[str]]:
        driver = ReolinkDriver("cam", ReolinkOptions(host="camera.invalid", password="x"))
        drivers.append(driver)
        api = driver.api
        api._channels, api._stream_channels, api._num_channels = [0], [0], 1  # from the login
        abilities = ABILITIES.format(ai=ai, net_port=net_port)
        answers = {199: abilities, 80: DEVICE, 76: NETWORK, 93: NETWORK, 208: LED, 37: PORTS}

        async def send(cmd_id: int, *args: object, **kwargs: object) -> str:
            if cmd_id in answers:
                return answers[cmd_id]
            raise ApiError(f"message {cmd_id}: not supported", rspCode=400)

        http: list[str] = []

        async def login() -> None:
            http.append("login")
            raise ReolinkConnectionError("the web server doesn't answer")

        async def newest(channel: int | None) -> bool:
            return False  # instead of asking reolink.com

        monkeypatch.setattr(api, "_check_reolink_firmware", newest)
        monkeypatch.setattr(api.baichuan, "send", send)
        monkeypatch.setattr(api, "_login_open_port", login)
        return driver, http

    yield make
    for driver in drivers:
        await driver.api._aiohttp_session.close()


@pytest.mark.parametrize("ai", ["", "<aitype>0</aitype>", "<aitype>1</aitype>"])
async def test_camera_without_ai_never_uses_http(camera: Camera, ai: str) -> None:
    driver, http = camera(ai)
    device = await driver.info()
    assert device.online and device.error is None
    assert device.model == "RLC-410-5MP"
    controls = {c.id: c.value for c in await driver.controls()}
    assert controls["ir"] is True
    assert controls["https"] is True
    assert await driver.firmware_online_check() is None
    assert await driver.presets() == []
    assert driver.event_kinds() == ["motion"]
    driver._connected = False  # a dropped session reads the abilities again
    assert (await driver.info()).online
    assert driver.api.baichuan_only
    assert http == []


async def test_camera_with_ai_keeps_reolink_aios_choice(camera: Camera) -> None:
    driver, http = camera("<aitype>6</aitype>")
    assert not (await driver.info()).online  # its HTTP API is used, and is down here
    assert not driver.api.baichuan_only
    assert http

    driver, http = camera("<aitype>6</aitype>", net_port=1)  # has no HTTP API
    assert (await driver.info()).online
    assert driver.api.baichuan_only
    assert http == []


@pytest.mark.parametrize(
    ("error", "restores"),
    [(ReolinkConnectionError("lost"), True), (ApiError("validation failed", rspCode=402), False)],
)
async def test_firmware_is_uploaded_once(
    camera: Camera, monkeypatch: pytest.MonkeyPatch, error: Exception, restores: bool
) -> None:
    """A second upload could hit a camera that is installing the first."""
    driver, _ = camera("")
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("camera.pak", b"firmware")
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=package.getvalue()))
    client = httpx.AsyncClient
    monkeypatch.setattr("norn.drivers.reolink.httpx.AsyncClient", lambda **_: client(transport=transport))
    driver._latest = SimpleNamespace(version_string="v2", download_url="https://reolink.com/camera.zip")
    uploads: list[str] = []

    async def upload(_image: bytes, name: str) -> None:
        uploads.append(name)
        raise error

    monkeypatch.setattr(driver.api.baichuan, "upload_firmware", upload)
    with pytest.raises(DriverError):
        await driver.firmware_online_update()
    assert uploads == ["camera.pak"]
    assert (driver._restore is not None) == restores  # it may install: its ports are watched
    if driver._restore:
        driver._restore.cancel()

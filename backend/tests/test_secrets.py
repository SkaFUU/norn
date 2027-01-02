from __future__ import annotations

from fastapi.testclient import TestClient

from norn.secrets import hide_url, keep, public
from norn.settings import Settings


def test_public_and_keep() -> None:
    options = {
        "host": "10.0.0.2",
        "password": "s3cret",
        "api_key": "k",
        "url": "rtsp://admin:p%23w@cam:554/1",
    }
    shown, secrets = public(options)
    assert shown == {"host": "10.0.0.2", "url": "rtsp://admin:•••@cam:554/1"}
    assert secrets == ["password", "api_key"]
    # A form sends back what it got: the secrets come back from the config.
    assert keep(shown, options) == options
    # A new password, or a new address, is taken as given.
    assert keep({**shown, "password": "new"}, options)["password"] == "new"
    assert keep({"url": "rtsp://admin:other@cam2/1"}, options)["url"] == "rtsp://admin:other@cam2/1"
    assert hide_url("rtsp://cam/1") == "rtsp://cam/1"


def test_api_never_returns_passwords(client: TestClient, settings: Settings) -> None:
    body = {"id": "door", "name": "Door", "driver": "rtsp", "url": "rtsp://u:topsecret@cam/1"}
    created = client.post("/api/cameras", json=body).json()
    assert "topsecret" not in str(created) and created["options"]["url"] == "rtsp://u:•••@cam/1"
    assert "topsecret" not in client.get("/api/cameras").text
    # Saving the form as it came keeps the password.
    form = {"name": "Front door", "driver": "rtsp", **created["options"]}
    assert client.put("/api/cameras/door", json=form).status_code == 200
    assert "rtsp://u:topsecret@cam/1" in settings.config_path.read_text()
    assert "Front door" in settings.config_path.read_text()


def test_secrets_in_odd_addresses() -> None:
    reolink = "rtmp://cam/bcs/channel0_main.bcs?channel=0&user=admin&password=s3cret"
    assert hide_url(reolink) == "rtmp://cam/bcs/channel0_main.bcs?channel=0&user=admin&password=•••"
    for url in ("rtsp://u:s3cret@cam:99999/x", "rtsp://u:s3#cret@cam/x", "rtsp://u:s3/cret@cam/x"):
        assert "cret" not in hide_url(url) and "cam" in hide_url(url)
        assert keep({"url": hide_url(url)}, {"url": url})["url"] == url


def test_a_bad_port_doesnt_break_the_camera_list(client: TestClient) -> None:
    for driver, extra in (
        ("rtsp", {"url": "rtsp://u:topsecret@cam:99999/1"}),
        ("hikvision", {"host": "192.0.2.5:8080", "password": "topsecret"}),
    ):
        r = client.post("/api/cameras", json={"id": driver, "name": "x", "driver": driver, **extra})
        assert r.status_code in (200, 201)
    cameras = client.get("/api/cameras")
    assert cameras.status_code == 200 and "topsecret" not in cameras.text
    assert next(c for c in cameras.json() if c["id"] == "hikvision")["error"]  # says what's wrong
    assert client.delete("/api/cameras/hikvision").status_code == 204

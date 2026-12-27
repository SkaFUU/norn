"""Instant live video: each stream's newest keyframe, and what followed, kept ready.

A viewer can start decoding only at a keyframe, and cameras send one every few seconds. A
GopCache reads a stream from go2rtc as fMP4 (MSE's format) all the time and keeps the init
segment and the fragments since the newest video keyframe. New MSE viewers get those at once;
the player catches up to live. The keyframe also gives a still without waiting.

go2rtc sends one frame per message (moof + mdat), video and audio separately; the fragment's
track header (tfhd) flags keyframes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import struct
import time
from collections.abc import AsyncIterator, Iterator
from itertools import cycle

import websockets

log = logging.getLogger("norn.gop")

# What Norn asks go2rtc for: H.264/H.265, and the audio go2rtc sends without transcoding (AAC;
# FLAC for G.711; Opus). The same list as the player's.
CODECS = "avc1.640029,avc1.64002A,avc1.640033,hvc1.1.6.L153.B0,mp4a.40.2,mp4a.40.5,flac,opus"
MAX_BYTES = 12 * 1024 * 1024  # a GOP larger than this isn't kept
QUEUE = 512  # fragments a viewer may lag behind before it's dropped
LEAD_IN = 40  # frames sent ahead for a player to analyse; FFmpeg takes about 20
HOLD, HOLD_EVERY = 1.5, 0.15  # seconds the keyframe is repeated, and how often
CATCH_UP = 0.01  # seconds between the kept frames after that
CATCH_UP_MAX = 3.0  # seconds for all: a long GOP goes faster, or its viewer's queue would fill
CONTAINERS = {b"moov", b"trak", b"mdia", b"moof", b"traf"}
NON_SYNC = 0x00010000  # sample_is_non_sync_sample


def _boxes(data: bytes, start: int = 0, end: int | None = None) -> Iterator[tuple[bytes, int, int]]:
    """(type, content start, end) of each box in data[start:end]."""
    end = len(data) if end is None else end
    while start + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, start)
        if size < 8 or start + size > end:
            return
        yield kind, start + 8, start + size
        start += size


def _find(
    data: bytes, path: list[bytes], start: int = 0, end: int | None = None
) -> Iterator[tuple[int, int]]:
    """(content start, end) of the boxes at `path`, e.g. moof/traf/tfhd."""
    for kind, body, stop in _boxes(data, start, end):
        if kind == path[0]:
            if len(path) == 1:
                yield body, stop
            elif kind in CONTAINERS:
                yield from _find(data, path[1:], body, stop)


def video_track(init: bytes) -> int | None:
    """The id of the track with a 'vide' handler."""
    for trak, trak_end in _find(init, [b"moov", b"trak"]):
        handler = next(_find(init, [b"mdia", b"hdlr"], trak, trak_end), None)
        header = next(_find(init, [b"tkhd"], trak, trak_end), None)
        if handler and header and init[handler[0] + 8 : handler[0] + 12] == b"vide":
            version = init[header[0]]
            return int(struct.unpack_from(">I", init, header[0] + (12 if version == 0 else 20))[0])
    return None


def fragment_info(fragment: bytes) -> tuple[int | None, bool]:
    """The track of a fragment, and whether its first sample is a keyframe."""
    traf = next(_find(fragment, [b"moof", b"traf"]), None)
    tfhd = traf and next(_find(fragment, [b"tfhd"], *traf), None)
    if not traf or not tfhd:
        return None, False
    body = tfhd[0]
    flags, track = struct.unpack_from(">II", fragment, body)
    flags &= 0xFFFFFF
    offset = body + 8 + sum(size for bit, size in ((0x1, 8), (0x2, 4), (0x8, 4), (0x10, 4)) if flags & bit)
    sample = struct.unpack_from(">I", fragment, offset)[0] if flags & 0x20 else None
    for run, _ in _find(fragment, [b"trun"], *traf):  # its first-sample flags win
        run_flags = struct.unpack_from(">I", fragment, run)[0] & 0xFFFFFF
        if run_flags & 0x4:
            sample = struct.unpack_from(">I", fragment, run + 8 + (4 if run_flags & 0x1 else 0))[0]
    return int(track), sample is not None and not sample & NON_SYNC


def timescales(init: bytes) -> dict[int, int]:
    """Track id -> its clock's ticks per second."""
    found = {}
    for trak, end in _find(init, [b"moov", b"trak"]):
        tkhd = next(_find(init, [b"tkhd"], trak, end), None)
        mdhd = next(_find(init, [b"mdia", b"mdhd"], trak, end), None)
        if tkhd and mdhd:
            track, scale = (
                int(struct.unpack_from(">I", init, body + (12 if init[body] == 0 else 20))[0])
                for body, _ in (tkhd, mdhd)
            )
            found[track] = scale
    return found


def _tfdt(fragment: bytes) -> tuple[int, str] | None:
    """Where a fragment's decode time is, and its struct format."""
    body = next(_find(fragment, [b"moof", b"traf", b"tfdt"]), None)
    return (body[0] + 4, ">Q" if fragment[body[0]] else ">I") if body else None


def decode_time(fragment: bytes) -> int:
    at = _tfdt(fragment)
    return int(struct.unpack_from(at[1], fragment, at[0])[0]) if at else 0


def with_time(fragment: bytes, time: int) -> bytes:
    """The fragment with another decode time."""
    if (at := _tfdt(fragment)) is None:
        return fragment
    out = bytearray(fragment)
    struct.pack_into(at[1], out, at[0], time)
    return bytes(out)


def duration(fragment: bytes) -> int:
    """How long a fragment's one sample lasts, by its track header (go2rtc sets it there)."""
    body = next(_find(fragment, [b"moof", b"traf", b"tfhd"]), None)
    if body is None:
        return 0
    flags = struct.unpack_from(">I", fragment, body[0])[0]
    offset = body[0] + 8 + (8 if flags & 0x1 else 0) + (4 if flags & 0x2 else 0)
    return int(struct.unpack_from(">I", fragment, offset)[0]) if flags & 0x8 else 0


class Retimer:
    """New decode times for a player that starts in the past (at the newest keyframe) and must
    catch up. A browser skips frames whose times say they are late, and frames sent faster than
    their times look like that. So until the player has caught up, a video frame's time is when it
    is sent; from then on times pass as in the stream."""

    def __init__(self, video: int | None, scales: dict[int, int]) -> None:
        self.video, self.scales = video, scales
        self.now = 0.0  # the newest video frame's new time, in seconds
        self.ends: dict[int, float] = {}  # where each other track's last fragment ends
        self.offset: float | None = None  # new time minus the stream's, once live

    def _put(self, fragment: bytes, time: float) -> bytes | None:
        """The fragment at `time`; None for audio that would overlap the audio before it."""
        track = fragment_info(fragment)[0]
        if track is None or track not in self.scales:
            return None
        scale = self.scales[track]
        if track != self.video:
            if time < self.ends.get(track, 0.0) - 0.001:
                return None
            self.ends[track] = time + duration(fragment) / scale
        return with_time(fragment, round(time * scale))

    def lead_in(self, gop: list[bytes]) -> Iterator[bytes]:
        """The GOP's first LEAD_IN video frames (a short GOP: again and again), a millisecond
        apart, and only as much audio as fits: a receiver counts each audio frame at its full
        length, and one that analyses a second or two of sound would be done before the picture.
        The lead-in is for FFmpeg with `-fflags nobuffer`, which is how Home Assistant's go2rtc
        reads a Generic Camera: it throws away the frames it analyses the stream with, and would
        wait for the camera's next keyframe if it only got one."""
        frames = 0
        for fragment in cycle(gop):
            track = fragment_info(fragment)[0]
            if track == self.video:
                if frames == LEAD_IN:
                    return
                frames += 1
                self.now += 0.001
            if (out := self._put(fragment, self.now)) is not None:
                yield out

    def still(self, keyframe: bytes, sound: list[bytes]) -> Iterator[bytes]:
        """The keyframe once more, and audio until the next time: FFmpeg sends a stream's
        packets on only when it has some of each track."""
        self.now += HOLD_EVERY
        if (out := self._put(keyframe, self.now)) is not None:
            yield out
        for fragment in cycle(sound):
            end = max(self.ends.get(fragment_info(fragment)[0] or 0, 0.0), self.now)
            if end >= self.now + HOLD_EVERY or not duration(fragment):
                return
            if (out := self._put(fragment, end)) is not None:
                yield out

    def fast(self, fragment: bytes, pace: float) -> bytes | None:
        """A fragment of the past; None to leave it out: only as much audio as fits."""
        if fragment_info(fragment)[0] == self.video:
            self.now += pace
        return self._put(fragment, self.now)

    def live(self, fragment: bytes) -> bytes | None:
        track = fragment_info(fragment)[0]
        if track is None or track not in self.scales:
            return None
        time = decode_time(fragment) / self.scales[track]
        if self.offset is None:
            self.offset = self.now + 0.001 - time
        time += self.offset
        if track == self.video:
            time = self.now = max(self.now + 0.001, time)
        return self._put(fragment, time)


def _box(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(body), kind) + body


def video_only(init: bytes) -> bytes:
    """The init segment without its other tracks."""
    video = video_track(init)
    out = b""
    for kind, body, stop in _boxes(init):
        if kind != b"moov":
            out += init[body - 8 : stop]
            continue
        moov = b""
        for inner, start, end in _boxes(init, body, stop):
            if inner == b"trak":
                if video_track(_box(b"moov", init[start - 8 : end])) == video:
                    moov += init[start - 8 : end]
            elif inner == b"mvex":  # one trex per track: version and flags, then the track's id
                kept = (
                    init[s - 8 : e]
                    for k, s, e in _boxes(init, start, end)
                    if k != b"trex" or struct.unpack_from(">I", init, s + 4)[0] == video
                )
                moov += _box(b"mvex", b"".join(kept))
            else:
                moov += init[start - 8 : end]
        out += _box(b"moov", moov)
    return out


def codecs_fit(offered: str, wanted: str) -> bool:
    """Whether a browser offering `offered` (an MSE codec list) plays the MSE type `wanted`."""
    have = {c.strip().split(".")[0] for c in offered.split(",")}
    inner = wanted.split("codecs=")[-1].strip('"')
    return all(c.strip().split(".")[0] in have for c in inner.split(","))


class GopCache:
    """One go2rtc stream: its newest GOP kept, its fragments passed on to viewers."""

    def __init__(self, url: str, name: str, source: str = "", connect: bool = True) -> None:
        self.url, self.name, self.source = url, name, source  # source: restart when it changes
        self.codec: str | None = None  # the MSE type go2rtc chose
        self.init: bytes | None = None
        self.gop: list[bytes] = []  # from the newest video keyframe on
        self.gop_bytes = 0
        self.sample: list[bytes] = []  # the start of the GOP before, for a player to analyse
        self.keyframe_at = 0.0  # monotonic
        self.last_used = time.monotonic()
        self._video: int | None = None
        self._viewers: set[asyncio.Queue[bytes | None]] = set()
        self._jpeg: tuple[bytes, bytes] | None = None  # (keyframe, its still)
        self.task = asyncio.create_task(self._run(), name=f"gop-{name}") if connect else None

    @property
    def ready(self) -> bool:
        return bool(self.codec and self.init and self.gop)

    @property
    def viewers(self) -> int:
        return len(self._viewers)

    def keyframe(self) -> tuple[bytes, bytes] | None:
        """The init segment and the newest keyframe."""
        return (self.init, self.gop[0]) if self.init and self.gop else None

    def cached_jpeg(self) -> bytes | None:
        return self._jpeg[1] if self._jpeg and self.gop and self._jpeg[0] is self.gop[0] else None

    def keep_jpeg(self, keyframe: bytes, jpeg: bytes) -> None:
        self._jpeg = (keyframe, jpeg)

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        self._end_viewers()

    def subscribe(self) -> tuple[str, bytes, asyncio.Queue[bytes | None]]:
        """(MSE type, init + GOP as one message, a queue of the fragments after it). None in the
        queue: the stream restarted or the viewer fell behind; it must start over."""
        if not self.codec or not self.init or not self.gop:
            raise LookupError("not ready")
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(QUEUE)
        self._viewers.add(queue)
        self.last_used = time.monotonic()
        return self.codec, self.init + b"".join(self.gop), queue

    def unsubscribe(self, queue: asyncio.Queue[bytes | None]) -> None:
        self._viewers.discard(queue)
        self.last_used = time.monotonic()

    async def stream(self) -> AsyncIterator[bytes]:
        """One continuous fMP4 for another player. It ends when the stream restarts or the viewer
        falls behind. After the init segment:

        1. A lead-in for the player to analyse (`Retimer.lead_in`).
        2. The newest keyframe again and again for HOLD seconds: a still picture. A browser is
           still connecting to Home Assistant then (WebRTC); it gets what was sent meanwhile in
           one burst and skips part of it, and a skipped keyframe would leave it black.
        3. The GOP in fast motion, then the fragments as they come.

        Audio is left out when it is FLAC (what go2rtc makes of G.711): FFmpeg can't send that on
        as RTSP, and Home Assistant would show nothing."""
        if not self.codec or not self.init or not self.gop:  # it restarted just now
            return
        init, video = self.init, self._video
        silent = "flac" in self.codec.lower()

        def wanted(fragment: bytes) -> bool:
            return not silent or fragment_info(fragment)[0] == video

        clock = Retimer(video, timescales(init))
        # Not the GOP itself: just after its keyframe it has no audio yet.
        start = [f for f in self.sample or self.gop if wanted(f)]
        yield (video_only(init) if silent else init) + b"".join(clock.lead_in(start))

        sound = [f for f in start if fragment_info(f)[0] != video]
        for _ in range(round(HOLD / HOLD_EVERY)):
            if self.init is not init or not self.gop:
                return
            yield b"".join(clock.still(self.gop[0], sound))
            await asyncio.sleep(HOLD_EVERY)

        if self.init is not init or not self.gop:
            return
        gop = list(self.gop)
        pace = min(CATCH_UP, CATCH_UP_MAX / len(gop))
        _, _, queue = self.subscribe()
        try:
            behind = True
            fragment: bytes | None = gop.pop(0)
            while fragment is not None:
                behind = behind and (bool(gop) or not queue.empty())
                if wanted(fragment):
                    out = clock.fast(fragment, pace) if behind else clock.live(fragment)
                    if out is not None:
                        yield out
                if behind and fragment_info(fragment)[0] == video:
                    await asyncio.sleep(pace)
                fragment = gop.pop(0) if gop else await queue.get()
        finally:
            self.unsubscribe(queue)

    def _drop(self, queue: asyncio.Queue[bytes | None]) -> None:
        """End a viewer: room for the None that tells it, even in a full queue."""
        self._viewers.discard(queue)
        with contextlib.suppress(asyncio.QueueEmpty):
            if queue.full():
                queue.get_nowait()
        queue.put_nowait(None)

    def _end_viewers(self) -> None:
        for queue in list(self._viewers):
            self._drop(queue)

    def _head(self) -> list[bytes]:
        """The GOP up to its LEAD_IN-th video frame."""
        head, frames = [], 0
        for fragment in self.gop:
            frames += fragment_info(fragment)[0] == self._video
            if frames > LEAD_IN:
                break
            head.append(fragment)
        return head

    def _take(self, data: bytes) -> None:
        if data[4:8] == b"ftyp":  # a new init segment, a new timeline
            self.init, self._video = data, video_track(data)
            self.gop, self.gop_bytes, self.sample = [], 0, []
            self._end_viewers()
            return
        track, key = fragment_info(data)
        if track == self._video and key:
            self.sample = self._head() or self.sample
            self.gop, self.gop_bytes, self.keyframe_at = [data], len(data), time.monotonic()
        elif self.gop:
            self.gop.append(data)
            self.gop_bytes += len(data)
            if self.gop_bytes > MAX_BYTES:
                self.gop, self.gop_bytes = [], 0
        for queue in list(self._viewers):
            try:
                queue.put_nowait(data)
            except asyncio.QueueFull:
                self._drop(queue)

    async def _run(self) -> None:
        delay = 2.0
        while True:
            try:
                async with websockets.connect(self.url, max_size=None, open_timeout=10) as ws:
                    await ws.send(json.dumps({"type": "mse", "value": CODECS}))
                    async for message in ws:
                        if isinstance(message, bytes):
                            self._take(message)
                            delay = 2.0
                            continue
                        msg = json.loads(message)
                        if msg.get("type") == "mse":
                            self.codec = msg.get("value")
                        elif msg.get("type") == "error":
                            raise OSError(msg.get("value"))
            except Exception as e:
                log.info("%s: %s", self.name, e)
            self.codec, self.init, self.gop, self.gop_bytes, self.sample = None, None, [], 0, []
            self._end_viewers()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

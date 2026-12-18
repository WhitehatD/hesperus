"""
Hesperus — Live video for network cameras, at the camera's full quality.

One RTSP reader per camera, shared by every viewer. It pulls the camera's main
stream (live1, 1280x720 H.264) through the device tunnel and REMUXES it, without
decoding or re-encoding, into fragmented MP4 (one fragment per frame). Browsers
play that natively with Media Source Extensions, so what they see is the
camera's own encoded video, bit for bit.

Measured 2026-12-18: the tunnel carries live1 at ~20 fps / ~3 Mbit/s. The first
version decoded every frame in Python and re-encoded JPEGs, which capped it at a
few fps and froze.

A new viewer gets the init segment plus every fragment since the last keyframe,
so playback starts immediately at the current GOP. The reader starts with the
first viewer and stops IDLE_STOP_S after the last one leaves.
"""

import asyncio
import struct
import threading
import time

IDLE_STOP_S = 20
RECONNECT_S = 2
MAX_QUEUE = 300          # fragments; a viewer this far behind is dropped
STREAM_PATH = "live1.sdp"


def _boxes(buf: bytearray):
    """Yield complete top-level MP4 boxes (type, bytes) and remove them from buf."""
    while len(buf) >= 8:
        size, kind = struct.unpack(">I4s", buf[:8])
        header = 8
        if size == 1:
            if len(buf) < 16:
                return
            size = struct.unpack(">Q", buf[8:16])[0]
            header = 16
        if size < header or len(buf) < size:
            return
        box = bytes(buf[:size])
        del buf[:size]
        yield kind, box


def _has_idr(mdat: bytes) -> bool:
    """mdat payload is length-prefixed H.264 NAL units; IDR is type 5."""
    i, end = 8, len(mdat)
    while i + 5 <= end:
        n = struct.unpack(">I", mdat[i:i + 4])[0]
        if mdat[i + 4] & 0x1F == 5:
            return True
        i += 4 + n
    return False


def _codec(init: bytes) -> str:
    i = init.find(b"avcC")
    if i < 0:
        return "avc1.42E01F"
    profile, compat, level = init[i + 5], init[i + 6], init[i + 7]
    return f"avc1.{profile:02X}{compat:02X}{level:02X}"


class _Sink:
    """File-like target for the MP4 muxer; splits its output into segments."""

    def __init__(self, feed: "LiveFeed"):
        self.feed = feed
        self.buf = bytearray()
        self.init = b""
        self.moof = b""

    def write(self, data) -> int:
        self.buf += data
        for kind, box in _boxes(self.buf):
            if kind in (b"ftyp", b"moov"):
                self.init += box
                if kind == b"moov":
                    self.feed._set_init(self.init)
            elif kind == b"moof":
                self.moof = box
            elif kind == b"mdat" and self.moof:
                self.feed._publish(self.moof + box, _has_idr(box))
                self.moof = b""
        return len(data)

    def flush(self) -> None:
        pass


class LiveFeed:
    def __init__(self, device_id: int):
        self.device_id = device_id
        self.url = ""
        self.init: bytes = b""
        self.codec = ""
        self.gop: list[bytes] = []
        self.viewers: set[asyncio.Queue] = set()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.last_viewer = time.monotonic()
        self.last_frame = 0.0
        self.error = ""
        self.fps = 0.0
        self.width = self.height = 0
        self._frames = 0
        self._window = time.monotonic()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    # ── lifecycle ──
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def ensure(self, url: str) -> None:
        self.url = url
        self.loop = asyncio.get_running_loop()
        self.last_viewer = time.monotonic()
        if not self.running:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name=f"live-{self.device_id}",
                                            daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict:
        return {
            "running": self.running,
            "streaming": self.running and time.monotonic() - self.last_frame < 3,
            "fps": round(self.fps, 1),
            "width": self.width,
            "height": self.height,
            "viewers": len(self.viewers),
            "error": self.error or None,
        }

    # ── viewers ──
    async def subscribe(self, timeout: float = 15) -> asyncio.Queue:
        deadline = time.monotonic() + timeout
        while not self.init or not self.gop:
            if time.monotonic() > deadline:
                raise TimeoutError(self.error or "No video from the camera")
            await asyncio.sleep(0.1)
        q: asyncio.Queue = asyncio.Queue()
        with self._lock:
            q.put_nowait(self.init)
            for frag in self.gop:
                q.put_nowait(frag)
            self.viewers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self.viewers.discard(q)
        self.last_viewer = time.monotonic()

    def _deliver(self, q: asyncio.Queue, frag: bytes) -> None:
        if q.qsize() > MAX_QUEUE:
            self.viewers.discard(q)
            q.put_nowait(None)  # tells the response to end; the browser reconnects
        else:
            q.put_nowait(frag)

    # ── reader thread ──
    def _set_init(self, init: bytes) -> None:
        with self._lock:
            self.init = init
            self.codec = _codec(init)
            self.gop = []

    def _publish(self, frag: bytes, key: bool) -> None:
        with self._lock:
            if key:
                self.gop = [frag]
            elif self.gop:
                self.gop.append(frag)
            else:
                return  # never start a viewer mid-GOP
            viewers = list(self.viewers)
        self.last_frame = time.monotonic()
        self._frames += 1
        elapsed = self.last_frame - self._window
        if elapsed >= 2:
            self.fps = self._frames / elapsed
            self._frames, self._window = 0, self.last_frame
        if self.loop is not None:
            for q in viewers:
                self.loop.call_soon_threadsafe(self._deliver, q, frag)

    def _idle(self) -> bool:
        return not self.viewers and time.monotonic() - self.last_viewer > IDLE_STOP_S

    def _run(self) -> None:
        import av  # heavy import, only when someone watches

        av.logging.set_level(av.logging.PANIC)
        while not self._stop.is_set() and not self._idle():
            try:
                with av.open(self.url, options={
                    "rtsp_transport": "tcp", "analyzeduration": "1000000", "probesize": "500000",
                }, timeout=(10, 10)) as src:
                    vin = src.streams.video[0]
                    self.width, self.height = vin.codec_context.width, vin.codec_context.height
                    sink = _Sink(self)
                    with av.open(sink, "w", format="mp4", options={
                        "movflags": "frag_every_frame+empty_moov+default_base_moof",
                    }) as out:
                        vout = out.add_stream_from_template(vin)
                        last_dts = None
                        for pkt in src.demux(vin):
                            if self._stop.is_set() or self._idle():
                                break
                            if pkt.dts is None:
                                continue
                            if last_dts is not None and pkt.dts <= last_dts:
                                pkt.dts = last_dts + 1
                            if pkt.pts is None or pkt.pts < pkt.dts:
                                pkt.pts = pkt.dts
                            last_dts = pkt.dts
                            pkt.stream = vout
                            out.mux(pkt)
                            self.error = ""
            except Exception as e:  # noqa: BLE001 — any failure means reconnect
                self.error = f"{type(e).__name__}: {e}"[:160]
            self.fps = 0.0
            with self._lock:
                self.init, self.gop = b"", []
            if not self._stop.is_set() and not self._idle():
                self._stop.wait(RECONNECT_S)

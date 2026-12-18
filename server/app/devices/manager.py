"""
Hesperus — Device manager: the controller side of every adopted camera.

  - adoption codes and enrolment (called by the gateway)
  - which devices have a live tunnel (attach / detach from the gateway)
  - health loop: every HEALTH_INTERVAL_S each connected camera is checked, its clock
    is synced on connect and hourly, last_seen / last_error are stored
  - the primary camera answers the board command topic exactly like the board and
    the phone page did (capture_now, capture_sequence, ping), and heartbeats "online"
    on the board status topic while it is healthy, so the agent, schedules and
    dashboard work unchanged
"""

import asyncio
import hashlib
import json
import secrets
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.config import settings
from app.db import database
from app.devices import secrets as device_secrets
from app.devices.dlink import CameraError, DLinkCamera
from app.devices.models import Device

ADOPTION_TTL = timedelta(hours=1)
HEALTH_INTERVAL_S = 10
CLOCK_SYNC_INTERVAL_S = 3600
MAX_SEQUENCE = 16
DEVICE_FIRMWARE = "dlink-dcs5222l"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _port_pool() -> range:
    lo, hi = (int(x) for x in settings.device_gateway_port_range.split("-"))
    return range(lo, hi + 1)


class DeviceManager:
    def __init__(self):
        self.gateway = None          # set by main.py when the gateway is running
        self.sessions: dict[int, object] = {}
        self.health: dict[int, dict] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._synced_at: dict[int, float] = {}
        self._task: asyncio.Task | None = None
        self._busy = False
        self._registered: dict[int, str] = {}   # device id -> src registered in go2rtc

    # ── adoption ──
    def adoption_code(self, token: str) -> str:
        if self.gateway is None or not self.gateway.public_key:
            raise RuntimeError("Device gateway is not running")
        if not settings.device_gateway_public_host:
            raise RuntimeError("DEVICE_GATEWAY_PUBLIC_HOST is not configured")
        return "~".join(("HSP1", settings.device_gateway_public_host,
                         str(settings.device_gateway_public_port or settings.device_gateway_port),
                         self.gateway.public_key, token))

    @staticmethod
    def new_token(device: Device) -> str:
        token = secrets.token_hex(32)
        device.token_hash = _hash(token)
        device.token_expires = _utcnow() + ADOPTION_TTL
        return token

    async def enroll(self, token: str, key) -> tuple[int, int] | str:
        """Bind *key* to the pending device holding *token*. Returns the two gateway
        ports, or a short reason on refusal."""
        if not token or len(token) > 128:
            return "bad token"
        fingerprint = key.get_fingerprint("sha256")
        public_key = key.export_public_key("openssh").decode().strip()
        async with database.async_session() as db:
            device = (await db.execute(
                select(Device).where(Device.token_hash == _hash(token)))).scalar_one_or_none()
            if device is None or device.status != "pending":
                return "unknown token"
            if device.token_expires is None or device.token_expires < _utcnow():
                return "token expired"
            taken = (await db.execute(
                select(Device.id).where(Device.key_fingerprint == fingerprint))).first()
            if taken:
                return "key already enrolled"
            used = set()
            for h, r in (await db.execute(select(Device.https_port, Device.rtsp_port))).all():
                used.update(p for p in (h, r) if p)
            free = [p for p in _port_pool() if p not in used]
            if len(free) < 2:
                return "gateway port pool exhausted"
            device.https_port, device.rtsp_port = free[0], free[1]
            device.public_key = public_key
            device.key_fingerprint = fingerprint
            device.status = "enrolled"
            device.enrolled_at = _utcnow()
            device.token_hash = None
            device.token_expires = None
            await db.commit()
            print(f"[DEVICES] Enrolled #{device.id} {device.name} ({fingerprint}) "
                  f"ports {device.https_port}/{device.rtsp_port}")
            return device.https_port, device.rtsp_port

    async def device_for_key(self, fingerprint: str) -> tuple[int, int, int] | None:
        async with database.async_session() as db:
            device = (await db.execute(select(Device).where(
                Device.key_fingerprint == fingerprint,
                Device.status == "enrolled"))).scalar_one_or_none()
            if device is None:
                return None
            return device.id, device.https_port, device.rtsp_port

    # ── tunnels ──
    def attach(self, device_id: int, session) -> None:
        old = self.sessions.get(device_id)
        self.sessions[device_id] = session
        self._synced_at.pop(device_id, None)
        if old is not None and old is not session:
            old.close()
        print(f"[DEVICES] #{device_id} connected from {getattr(session, 'peer', '?')}")

    def detach(self, device_id: int, session) -> None:
        if self.sessions.get(device_id) is session:
            del self.sessions[device_id]
            self.health[device_id] = {"state": "offline", "checked": time.time()}
            print(f"[DEVICES] #{device_id} disconnected")

    def disconnect(self, device_id: int) -> None:
        session = self.sessions.pop(device_id, None)
        if session is not None:
            session.close()

    def state(self, device: Device) -> str:
        if device.status != "enrolled":
            return "pending"
        if device.id not in self.sessions:
            return "offline"
        return self.health.get(device.id, {}).get("state", "connected")

    # ── camera access ──
    def lock(self, device_id: int) -> asyncio.Lock:
        return self._locks.setdefault(device_id, asyncio.Lock())

    def driver(self, device: Device) -> DLinkCamera:
        if device.id not in self.sessions:
            raise CameraError("Camera is not connected")
        if not device.password_encrypted:
            raise CameraError("Camera login not set")
        return DLinkCamera(device.https_port, device.username,
                           device_secrets.decrypt(device.password_encrypted),
                           device.tls_pin, device.timezone)

    async def call(self, device_id: int, fn, *args):
        """Run fn(driver, *args) in a thread, serialised per camera. Learns the TLS pin."""
        async with self.lock(device_id):
            async with database.async_session() as db:
                device = await db.get(Device, device_id)
                if device is None:
                    raise CameraError("No such device")
                cam = self.driver(device)
                pin_before = device.tls_pin
                try:
                    return await asyncio.to_thread(fn, cam, *args)
                finally:
                    if pin_before is None and cam.pin:
                        device.tls_pin = cam.pin
                        await db.commit()

    async def live_stream(self, device_id: int) -> str:
        """Register (or refresh) the camera's main RTSP stream with go2rtc and
        return the go2rtc stream name. Credentials live only in go2rtc's memory."""
        import urllib.parse

        import httpx
        if not settings.go2rtc_url:
            raise CameraError("Live video relay is not configured")
        async with database.async_session() as db:
            device = await db.get(Device, device_id)
            if device is None:
                raise CameraError("No such device")
            if device.id not in self.sessions:
                raise CameraError("Camera is not connected")
            if not device.password_encrypted:
                raise CameraError("Camera login not set")
            password = urllib.parse.quote(device_secrets.decrypt(device.password_encrypted), safe="")
            user = urllib.parse.quote(device.username, safe="")
            src = (f"rtsp://{user}:{password}@{settings.device_tunnel_host}:"
                   f"{device.rtsp_port}/live1.sdp#media=video")
        name = f"device{device_id}"
        if self._registered.get(device_id) != src:
            async with httpx.AsyncClient(base_url=settings.go2rtc_url, timeout=10) as client:
                # PATCH keeps it in memory; PUT would write the camera password
                # into go2rtc.yaml
                r = await client.patch("/api/streams", params={"name": name, "src": src})
                if r.status_code >= 400:
                    raise CameraError(f"Live relay refused the stream ({r.status_code})")
            self._registered[device_id] = src
        return name

    async def primary(self) -> Device | None:
        async with database.async_session() as db:
            return (await db.execute(select(Device).where(
                Device.primary.is_(True), Device.status == "enrolled"))).scalars().first()

    # ── health ──
    async def check(self, device_id: int) -> None:
        now = time.time()
        sync_due = now - self._synced_at.get(device_id, 0) > CLOCK_SYNC_INTERVAL_S
        try:
            if sync_due:
                offset = await self.call(device_id, lambda c: c.sync_clock())
                self._synced_at[device_id] = now
                if abs(offset) >= 4:
                    print(f"[DEVICES] #{device_id} clock corrected by {offset:+.0f}s")
            else:
                await self.call(device_id, lambda c: c.clock())
            self.health[device_id] = {"state": "online", "checked": now}
            error = None
        except (CameraError, OSError, ValueError) as e:
            error = str(e)[:200] or type(e).__name__
            self.health[device_id] = {"state": "error", "checked": now, "error": error}
        async with database.async_session() as db:
            device = await db.get(Device, device_id)
            if device is not None:
                if error is None:
                    device.last_seen = _utcnow()
                device.last_error = error
                await db.commit()

    async def _loop(self) -> None:
        while True:
            try:
                if not self.sessions:
                    await asyncio.sleep(HEALTH_INTERVAL_S)
                    continue
                for device_id in list(self.sessions):
                    await self.check(device_id)
                primary = await self.primary()
                if primary is not None and self.state(primary) == "online" and not self._busy:
                    self._publish("online", detail=primary.name)
            except Exception as e:  # noqa: BLE001 — the loop must survive anything
                print(f"[DEVICES] health loop error: {type(e).__name__}: {e}")
            await asyncio.sleep(HEALTH_INTERVAL_S)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        for device_id in list(self.sessions):
            self.disconnect(device_id)

    # ── board command topic ──
    def _publish(self, status: str, task_id: int | None = None, detail: str = "") -> None:
        from app.mqtt.client import mqtt_client
        payload: dict = {"status": status, "firmware": DEVICE_FIRMWARE}
        if task_id is not None:
            payload["task_id"] = task_id
        if detail:
            payload["detail"] = detail[:200]
        mqtt_client.publish(settings.mqtt_topic_status, json.dumps(payload))

    async def capture(self, device_id: int, task_id: int = 0) -> int:
        """Snapshot the camera and feed it into the normal upload pipeline (gallery,
        analysis, dashboard notification). Returns the task_id used."""
        from app.api.routes import _process_uploaded_image
        from app.benchmark.ids import next_task_id
        if task_id == 0 or 10000 <= task_id <= 40000:
            task_id = next_task_id()
        self._publish("capturing", task_id)
        try:
            jpeg = await self.call(device_id, lambda c: c.snapshot())
        except (CameraError, OSError, ValueError) as e:
            self._publish("error", task_id, f"snapshot failed: {e}")
            raise
        self._publish("uploading", task_id)
        await _process_uploaded_image(task_id, jpeg)
        self._publish("uploaded", task_id)
        return task_id

    async def handle_command(self, cmd: dict) -> None:
        primary = await self.primary()
        if primary is None or self.state(primary) not in ("online", "connected"):
            return
        kind = cmd.get("type")
        if kind == "ping":
            self._publish("ping_received")
            return
        if kind not in ("capture_now", "capture_sequence"):
            return
        if self._busy:
            print(f"[DEVICES] busy, skipped {kind}")
            return
        self._busy = True
        try:
            if kind == "capture_now":
                await self._safe_capture(primary.id, int(cmd.get("task_id") or 0))
            else:
                base = int(cmd.get("task_id") or 0)
                delays = [max(0, int(float(d or 0))) for d in (cmd.get("delays_ms") or [])]
                start = time.monotonic()
                for i, delay in enumerate(delays[:MAX_SEQUENCE]):
                    wait = start + delay / 1000 - time.monotonic()
                    if wait > 0:
                        await asyncio.sleep(wait)
                    await self._safe_capture(primary.id, base + i if base else 0)
        finally:
            self._busy = False

    async def _safe_capture(self, device_id: int, task_id: int) -> None:
        try:
            await self.capture(device_id, task_id)
        except (CameraError, OSError, ValueError) as e:
            print(f"[DEVICES] capture failed on #{device_id}: {e}")


manager = DeviceManager()

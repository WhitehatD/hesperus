"""
Hesperus — D-Link DCS-5222L (rev B, firmware 2.x) driver.

Talks to the camera's own web API through the device's reverse tunnel, i.e. to
127.0.0.1:<https_port> inside this server. Blocking I/O; callers run it in a thread
(see manager.py) and serialise calls per camera.

TLS: the camera only speaks TLS 1.0 with AES256-SHA, so those are enabled for this
socket only. Certificates are self-signed, so the SHA-256 of the camera's
certificate is pinned per device: learned on the first connection (which already
arrived over the device's authenticated SSH tunnel) and enforced afterwards.

Native D-Link calls (vb.htm, longcctv*.cgi) do moves, presets and the clock;
ONVIF (WS-Security digest) reads the pan/tilt position.
"""

import base64
import datetime as dt
import hashlib
import http.client
import os
import re
import socket
import ssl
import time
import urllib.parse
import warnings
from zoneinfo import ZoneInfo

from defusedxml.ElementTree import fromstring

DIRECTIONS = ("left", "right", "up", "down")
_ONVIF = "http://www.onvif.org/ver20/ptz/wsdl"
_WSS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-"


class CameraError(Exception):
    """The camera refused, failed or answered something unexpected."""


class PinMismatch(CameraError):
    """The camera presented a different TLS certificate than the pinned one."""


def _tls_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # replaced by the certificate pin
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        ctx.minimum_version = ssl.TLSVersion.TLSv1
    ctx.set_ciphers("AES256-SHA:@SECLEVEL=0")
    ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    return ctx


class DLinkCamera:
    def __init__(self, port: int, username: str, password: str, pin: str | None,
                 timezone: str = "Europe/Bucharest", host: str = "127.0.0.1"):
        self.host, self.port = host, port
        self.username, self.password = username, password
        self.pin = pin
        self.tz = ZoneInfo(timezone)
        self._auth = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()
        self._ctx = _tls_context()
        self._session = None

    # ── transport ──
    def request(self, path: str, body: bytes | None = None, action: str | None = None,
                timeout: float = 12) -> bytes:
        raw = socket.create_connection((self.host, self.port), timeout)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            try:
                conn.sock = self._ctx.wrap_socket(raw, session=self._session)
            except (ssl.SSLError, OSError):
                self._session = None
                raise
            pin = hashlib.sha256(conn.sock.getpeercert(True)).hexdigest()
            if self.pin is None:
                self.pin = pin
            elif pin != self.pin:
                raise PinMismatch("Camera certificate changed")
            self._session = conn.sock.session
            headers = {"Connection": "close", "Authorization": self._auth, "Host": "camera"}
            if action:
                headers["Content-Type"] = f'application/soap+xml; charset=utf-8; action="{action}"'
            conn.request("POST" if body else "GET", path, body=body, headers=headers)
            r = conn.getresponse()
            data = r.read(3_000_000)
            if r.status == 401:
                raise CameraError("Camera rejected the login")
            if r.status != 200 and not (action and b"Fault" in data):
                raise CameraError(f"Camera HTTP {r.status}")
            return data
        finally:
            conn.close()
            raw.close()

    def _onvif(self, method: str, args: str = "") -> object:
        nonce = os.urandom(16)
        created = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        digest = base64.b64encode(
            hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()).decode()
        user = self.username.replace("&", "&amp;").replace("<", "&lt;")
        xml = (
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
            f'xmlns:t="{_ONVIF}" xmlns:tt="http://www.onvif.org/ver10/schema"><s:Header>'
            f'<wsse:Security s:mustUnderstand="1" xmlns:wsse="{_WSS}wssecurity-secext-1.0.xsd" '
            f'xmlns:wsu="{_WSS}wssecurity-utility-1.0.xsd"><wsse:UsernameToken>'
            f"<wsse:Username>{user}</wsse:Username>"
            f'<wsse:Password Type="{_WSS}username-token-profile-1.0#PasswordDigest">{digest}'
            "</wsse:Password>"
            f'<wsse:Nonce EncodingType="{_WSS}soap-message-security-1.0#Base64Binary">'
            f"{base64.b64encode(nonce).decode()}</wsse:Nonce>"
            f"<wsu:Created>{created}</wsu:Created></wsse:UsernameToken></wsse:Security>"
            f"</s:Header><s:Body><t:{method}>{args}</t:{method}></s:Body></s:Envelope>"
        )
        root = fromstring(self.request("/onvif/device_service", xml.encode(), f"{_ONVIF}/{method}"))
        if root.find(".//{*}Fault") is not None:
            raise CameraError(f"ONVIF {method} fault")
        return root

    # ── state ──
    def clock(self) -> dt.datetime:
        page = self.request("/setup_time_ady.htm").decode("latin1")
        try:
            parts = [int(re.search(r"var g_" + k + r'\s*=\s*"(\d+)"', page)[1])
                     for k in ("date0", "date1", "date2", "time0", "time1", "time2")]
        except TypeError as e:
            raise CameraError("Camera clock page not understood") from e
        return dt.datetime(*parts)

    def _local_now(self) -> dt.datetime:
        return dt.datetime.now(self.tz).replace(tzinfo=None)

    def clock_offset(self) -> float:
        return (self.clock() - self._local_now()).total_seconds()

    def sync_clock(self, tolerance: float = 4) -> float:
        """Set the camera clock to the device timezone's wall time. Returns the
        offset (seconds) found before syncing."""
        offset = self.clock_offset()
        if abs(offset) < tolerance:
            return offset

        def stamped_path():
            tick = int(time.time()) + 1
            target = dt.datetime.fromtimestamp(tick + 1, self.tz)
            time.sleep(max(0, tick - time.time()))
            return target.strftime("/vb.htm?language=ie&newdate=%Y_%m_%d&newtime=%H:%M:%S")

        reply = self.request(stamped_path())
        if b"OK newdate" not in reply or b"OK newtime" not in reply:
            raise CameraError("Clock update rejected")
        time.sleep(1)
        if abs(self.clock_offset()) > tolerance:
            raise CameraError("Clock verification failed")
        return offset

    def snapshot(self) -> bytes:
        data = self.request("/dms?nowprofileid=1")
        if not data.startswith(b"\xff\xd8") or b"\xff\xd9" not in data[-128:]:
            raise CameraError("No valid JPEG returned")
        return data

    def position(self) -> tuple[float, float]:
        root = self._onvif("GetStatus", "<t:ProfileToken>Profile1</t:ProfileToken>")
        p = root.find(".//{*}Position/{*}PanTilt")
        if p is None:
            raise CameraError("No position reported")
        return float(p.get("x")), float(p.get("y"))

    # ── presets (D-Link native slots 1..32; unused slots are named "nonsetting") ──
    def _slots(self) -> dict[str, str]:
        body = self.request("/vb.htm?paratest=longcctvpstlistname").decode("utf8", "replace")
        return {i: n.strip() for i, n in re.findall(r";(\d+)-([^;\r\n]+)", body) if 1 <= int(i) <= 32}

    def presets(self) -> dict[str, str]:
        return {k: v for k, v in self._slots().items() if v != "nonsetting"}

    def save_preset(self, name: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_]{1,14}", name) or name.lower() == "nonsetting":
            raise ValueError("Use 1 to 14 letters, numbers or underscores")
        slots = self._slots()
        if name.casefold() in {v.casefold() for v in slots.values()}:
            raise ValueError("A view with that name exists")
        slot = next((k for k, v in slots.items() if v == "nonsetting"), None)
        if slot is None:
            raise ValueError("No free preset slot")
        self.request(f"/cgi-bin/longcctvpst.cgi?action=add&name={name}&number={slot}")
        for _ in range(4):
            time.sleep(0.25)
            if self.presets().get(slot) == name:
                return slot
        raise CameraError("Preset did not verify")

    def goto_preset(self, slot: str) -> None:
        name = self.presets().get(str(slot))
        if not name:
            raise ValueError("Unknown preset")
        reply = self.request(
            f"/cgi-bin/longcctvpst.cgi?action=goto&name={urllib.parse.quote(name, safe='')}&number={slot}")
        if b"NG " in reply or b"ERROR" in reply:
            raise CameraError("Preset recall rejected")

    def move(self, direction: str, steps: int = 1) -> None:
        if direction not in DIRECTIONS or not isinstance(steps, int) or not 1 <= steps <= 3:
            raise ValueError("Direction must be left/right/up/down and steps 1-3")
        reply = self.request(
            f"/cgi-bin/longcctvmove.cgi?action=move&direction={direction}"
            f"&panstep={steps}&tiltstep={steps}")
        if b"NG " in reply or b"ERROR" in reply:
            raise CameraError("Movement rejected")

    def move_checked(self, direction: str, steps: int = 1) -> dict:
        """Move and report whether the head actually turned. At a pan/tilt limit the
        camera accepts the command but stays put; callers should say so."""
        before = self.position()
        self.move(direction, steps)
        after = before
        for _ in range(6):
            time.sleep(0.3)
            after = self.position()
            if after != before:
                break
        return {"moved": after != before, "position": list(after)}

    # ── Hesperus agent on the camera ──
    def agent_status(self) -> dict[str, str]:
        body = self.request("/cgi-bin/hesperus.cgi").decode("utf8", "replace")
        return dict(line.split("=", 1) for line in body.splitlines() if "=" in line)

    def forget(self) -> None:
        """Ask the camera agent to drop this controller (accepted only through the tunnel)."""
        self.request("/cgi-bin/hesperus.cgi?action=forget")

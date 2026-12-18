"""
Hesperus — Device gateway: the SSH server cameras dial out to.

Cameras sit behind home routers with no inbound access. Each one runs the Hesperus
device agent, which keeps an outbound SSH session to this gateway and reverse-
forwards its own HTTPS (443) and RTSP (554). The server then talks to the camera on
loopback ports inside this process's network namespace; nothing is published on the
host for them.

Two logins, public key only (ed25519), no passwords, no shells:

  enroll   any ed25519 key may log in, but the only thing it can do is run
           "enroll <token>". A valid, unexpired one-time adoption token binds that
           key to its pending device and assigns the device two gateway ports.
           Reply: "OK <https_port> <rtsp_port>". Failures are rate-limited per IP.
  device   only keys bound to an enrolled device. No session, no exec; the only
           requests allowed are reverse forwards of exactly that device's two
           ports, bound to 127.0.0.1 here. A new session for the same device
           replaces the old one.

The gateway host key is generated once and kept in DEVICE_DATA_DIR; its public half
goes into adoption codes so the camera pins it (no trust-on-first-use on the camera).
"""

import asyncio
import base64
import os
import time
from pathlib import Path

import asyncssh

from app.config import settings

MAX_ENROLL_FAILURES = 10
ENROLL_WINDOW_S = 15 * 60


def load_host_key() -> asyncssh.SSHKey:
    path = Path(settings.device_data_dir) / "gateway_host_key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        key = asyncssh.generate_private_key("ssh-ed25519", comment="hesperus-device-gateway")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key.export_private_key("openssh"))
        print(f"[GATEWAY] Generated host key {key.get_fingerprint('sha256')}")
    return asyncssh.read_private_key(str(path))


def public_key_b64url(key: asyncssh.SSHKey) -> str:
    """Host key blob in base64url, the form carried by adoption codes."""
    blob = key.export_public_key("openssh").decode().split()[1]
    return base64.urlsafe_b64encode(base64.b64decode(blob)).decode().rstrip("=")


class _DeviceSSHServer(asyncssh.SSHServer):
    def __init__(self, gateway: "DeviceGateway"):
        self.gateway = gateway
        self.conn: asyncssh.SSHServerConnection | None = None
        self.peer = "?"
        self.username = ""
        self.key: asyncssh.SSHKey | None = None
        self.device_id: int | None = None
        self.ports: set[int] = set()
        self.listeners: list = []

    def connection_made(self, conn):
        self.conn = conn
        peer = conn.get_extra_info("peername")
        self.peer = peer[0] if peer else "?"

    def connection_lost(self, exc):
        for listener in self.listeners:
            listener.close()
        if self.device_id is not None:
            self.gateway.manager.detach(self.device_id, self)

    def begin_auth(self, username):
        self.username = username
        return True

    def password_auth_supported(self):
        return False

    def kbdint_auth_supported(self):
        return False

    def public_key_auth_supported(self):
        return True

    async def validate_public_key(self, username, key):
        if key.get_algorithm() != "ssh-ed25519":
            return False
        if username == "enroll":
            if self.gateway.enroll_blocked(self.peer):
                return False
            self.key = key
            return True
        if username == "device":
            found = await self.gateway.manager.device_for_key(key.get_fingerprint("sha256"))
            if found is None:
                return False
            self.device_id, https_port, rtsp_port = found
            self.ports = {https_port, rtsp_port}
            self.key = key
            return True
        return False

    def auth_completed(self):
        if self.username == "device" and self.device_id is not None:
            self.gateway.manager.attach(self.device_id, self)

    def server_requested(self, listen_host, listen_port):
        if self.username != "device" or listen_port not in self.ports:
            return False
        return self._listen(listen_host, listen_port)

    async def _listen(self, listen_host, listen_port):
        # Bound to DEVICE_TUNNEL_BIND (loopback, or the private compose network in
        # production), never published on the host. The forwarded channel carries
        # back the address the device asked for, which its client matches on.
        for attempt in range(10):
            try:
                listener = await self.conn.forward_local_port(
                    settings.device_tunnel_bind, listen_port, listen_host, listen_port)
                self.listeners.append(listener)
                return listener
            except OSError:
                # previous session for this device still closing
                await asyncio.sleep(0.3 * (attempt + 1))
        return None

    def close(self):
        if self.conn is not None:
            self.conn.close()


class DeviceGateway:
    def __init__(self, manager):
        self.manager = manager
        self.server = None
        self.host_key: asyncssh.SSHKey | None = None
        self._failures: dict[str, tuple[int, float]] = {}

    def enroll_blocked(self, ip: str) -> bool:
        count, since = self._failures.get(ip, (0, time.time()))
        if time.time() - since > ENROLL_WINDOW_S:
            self._failures.pop(ip, None)
            return False
        return count >= MAX_ENROLL_FAILURES

    def _enroll_failed(self, ip: str) -> None:
        count, since = self._failures.get(ip, (0, time.time()))
        if time.time() - since > ENROLL_WINDOW_S:
            count, since = 0, time.time()
        self._failures[ip] = (count + 1, since)

    async def _process(self, process: asyncssh.SSHServerProcess) -> None:
        owner: _DeviceSSHServer = process.get_extra_info("connection").get_owner()
        args = (process.command or "").split()
        if owner.username != "enroll":
            # devices get no command, shell or subsystem; only their forwards
            process.exit(1)
            return
        try:
            if len(args) != 2 or args[0] != "enroll" or owner.key is None:
                self._enroll_failed(owner.peer)
                process.stdout.write("DENIED usage: enroll <token>\n")
                process.exit(1)
                return
            result = await self.manager.enroll(args[1], owner.key)
            if isinstance(result, str):
                self._enroll_failed(owner.peer)
                print(f"[GATEWAY] Enrolment refused from {owner.peer}: {result}")
                process.stdout.write(f"DENIED {result}\n")
                process.exit(1)
                return
            https_port, rtsp_port = result
            self._failures.pop(owner.peer, None)
            process.stdout.write(f"OK {https_port} {rtsp_port}\n")
            process.exit(0)
        except (OSError, asyncssh.Error) as e:
            print(f"[GATEWAY] Enrolment session error: {e}")
            process.exit(1)

    @property
    def public_key(self) -> str:
        return public_key_b64url(self.host_key) if self.host_key else ""

    async def start(self) -> None:
        self.host_key = load_host_key()
        self.server = await asyncssh.create_server(
            lambda: _DeviceSSHServer(self),
            "",
            settings.device_gateway_port,
            server_host_keys=[self.host_key],
            process_factory=self._process,
            allow_scp=False,
            agent_forwarding=False,
            x11_forwarding=False,
            login_timeout=30,
            keepalive_interval=30,
            keepalive_count_max=3,
            server_version="Hesperus",
        )
        print(f"[GATEWAY] Device gateway on :{settings.device_gateway_port}, "
              f"host key {self.host_key.get_fingerprint('sha256')}")

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

"""Camera gateway (app/devices): adoption, enrolment, tunnel permissions, API."""

import asyncio
import base64
import socket

import asyncssh
import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db import database
from app.devices import secrets as device_secrets
from app.devices.gateway import DeviceGateway
from app.devices.manager import DeviceManager
from app.devices.models import Device


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def device_env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "device_data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "device_secret_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "device_gateway_port", _free_port())
    monkeypatch.setattr(settings, "device_gateway_public_host", "gw.example.test")
    monkeypatch.setattr(settings, "device_gateway_public_port", 0)
    base = _free_port() + 1
    monkeypatch.setattr(settings, "device_gateway_port_range", f"{base}-{base + 9}")
    device_secrets.reset_cache()
    yield
    device_secrets.reset_cache()


@pytest.fixture
async def stack(device_env, monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", session)
    async with engine.begin() as conn:
        await conn.run_sync(database.Base.metadata.create_all)
    manager = DeviceManager()
    gateway = DeviceGateway(manager)
    await gateway.start()
    manager.gateway = gateway
    yield manager, gateway, session
    await gateway.stop()
    await engine.dispose()


async def _pending(session, manager, name="Gate") -> tuple[int, str]:
    async with session() as db:
        device = Device(name=name)
        token = manager.new_token(device)
        db.add(device)
        await db.commit()
        return device.id, token


def _client_opts(gateway, key, username):
    known = asyncssh.import_known_hosts(
        f"[127.0.0.1]:{settings.device_gateway_port} "
        + gateway.host_key.export_public_key("openssh").decode())
    return dict(host="127.0.0.1", port=settings.device_gateway_port, username=username,
                client_keys=[key], known_hosts=known)


async def _enroll(gateway, key, token):
    async with asyncssh.connect(**_client_opts(gateway, key, "enroll")) as conn:
        r = await conn.run(f"enroll {token}")
        return r.stdout.strip()


async def test_adoption_code_carries_pinned_gateway_key(stack):
    manager, gateway, _ = stack
    code = manager.adoption_code("ab" * 32)
    tag, host, port, key, token = code.split("~")
    assert (tag, host, port, token) == ("HSP1", "gw.example.test",
                                        str(settings.device_gateway_port), "ab" * 32)
    blob = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
    assert blob == base64.b64decode(gateway.host_key.export_public_key("openssh").split()[1])


async def test_enrolment_binds_key_and_ports_once(stack):
    manager, gateway, session = stack
    device_id, token = await _pending(session, manager)
    key = asyncssh.generate_private_key("ssh-ed25519")

    reply = await _enroll(gateway, key, token)
    assert reply.startswith("OK ")
    https_port, rtsp_port = map(int, reply.split()[1:])
    async with session() as db:
        device = await db.get(Device, device_id)
        assert device.status == "enrolled"
        assert device.key_fingerprint == key.get_fingerprint("sha256")
        assert (device.https_port, device.rtsp_port) == (https_port, rtsp_port)
        assert device.token_hash is None

    # the token is single use
    other = asyncssh.generate_private_key("ssh-ed25519")
    assert (await _enroll(gateway, other, token)).startswith("DENIED")


async def test_enrolment_refuses_bad_and_expired_tokens(stack):
    manager, gateway, session = stack
    device_id, token = await _pending(session, manager)
    key = asyncssh.generate_private_key("ssh-ed25519")
    assert (await _enroll(gateway, key, "00" * 32)).startswith("DENIED")

    from datetime import datetime, timedelta
    async with session() as db:
        device = await db.get(Device, device_id)
        device.token_expires = datetime(2000, 1, 1) + timedelta(seconds=1)
        await db.commit()
    assert (await _enroll(gateway, key, token)) == "DENIED token expired"


async def test_unknown_key_cannot_open_device_session(stack):
    _, gateway, _ = stack
    stranger = asyncssh.generate_private_key("ssh-ed25519")
    with pytest.raises(asyncssh.PermissionDenied):
        async with asyncssh.connect(**_client_opts(gateway, stranger, "device")):
            pass


async def test_device_may_forward_only_its_own_ports_and_traffic_flows(stack):
    manager, gateway, session = stack
    device_id, token = await _pending(session, manager)
    key = asyncssh.generate_private_key("ssh-ed25519")
    https_port, rtsp_port = map(int, (await _enroll(gateway, key, token)).split()[1:])

    # a stand-in for the camera's own HTTPS port
    async def echo(reader, writer):
        writer.write(b"camera:" + await reader.read(100))
        await writer.drain()
        writer.close()
    camera = await asyncio.start_server(echo, "127.0.0.1", 0)
    camera_port = camera.sockets[0].getsockname()[1]

    async with asyncssh.connect(**_client_opts(gateway, key, "device")) as conn:
        listener = await conn.forward_remote_port("0.0.0.0", https_port, "127.0.0.1", camera_port)
        assert listener is not None
        for _ in range(20):
            if device_id in manager.sessions:
                break
            await asyncio.sleep(0.05)
        assert device_id in manager.sessions

        reader, writer = await asyncio.open_connection("127.0.0.1", https_port)
        writer.write(b"hello")
        await writer.drain()
        assert await reader.read(100) == b"camera:hello"
        writer.close()

        # any other port is refused
        with pytest.raises(asyncssh.ChannelListenError):
            await conn.forward_remote_port("0.0.0.0", rtsp_port + 100, "127.0.0.1", camera_port)
        # no shell or command for devices
        r = await conn.run("id")
        assert r.exit_status == 1 and r.stdout == ""

    for _ in range(20):
        if device_id not in manager.sessions:
            break
        await asyncio.sleep(0.05)
    assert device_id not in manager.sessions
    camera.close()


async def test_new_session_replaces_old_one(stack):
    manager, gateway, session = stack
    device_id, token = await _pending(session, manager)
    key = asyncssh.generate_private_key("ssh-ed25519")
    https_port, _ = map(int, (await _enroll(gateway, key, token)).split()[1:])
    first = await asyncssh.connect(**_client_opts(gateway, key, "device"))
    await first.forward_remote_port("0.0.0.0", https_port, "127.0.0.1", 9)
    second = await asyncssh.connect(**_client_opts(gateway, key, "device"))
    assert await second.forward_remote_port("0.0.0.0", https_port, "127.0.0.1", 9) is not None
    await asyncio.wait_for(first.wait_closed(), 5)
    second.close()
    await second.wait_closed()


def test_camera_login_is_encrypted_at_rest(device_env):
    token = device_secrets.encrypt("s3cret")
    assert "s3cret" not in token
    assert device_secrets.decrypt(token) == "s3cret"


def test_devices_api_requires_owner_login(client, monkeypatch):
    monkeypatch.setattr(settings, "owner_password", "pw")
    assert client.get("/api/devices").status_code == 401


def test_devices_api_lists_and_creates(client, device_env, monkeypatch):
    from app.devices.manager import manager

    class _Gateway:
        public_key = "A" * 68
    monkeypatch.setattr(manager, "gateway", _Gateway())
    r = client.post("/api/devices", json={"name": "Front door"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["device"]["state"] == "pending"
    assert body["device"]["primary"] is True
    assert body["adoption_code"].startswith("HSP1~gw.example.test~")
    listed = client.get("/api/devices").json()["devices"]
    assert [d["name"] for d in listed] == ["Front door"]
    # the token is never stored or returned except inside the one adoption code
    assert "token" not in str(listed)
    assert client.post("/api/devices", json={"name": "x", "kind": "nope"}).status_code == 422


def test_live_fragments_start_at_keyframe_and_late_viewers_get_the_gop():
    import struct
    from app.devices.live import LiveFeed, _Sink, _codec

    def box(kind, payload=b""):
        return struct.pack(">I", 8 + len(payload)) + kind + payload

    def mdat(nal_type):
        nal = bytes([nal_type]) + b"\x00" * 3
        return box(b"mdat", struct.pack(">I", len(nal)) + nal)

    avcc = b"avcC" + bytes([1, 0x64, 0x00, 0x1F])
    feed = LiveFeed(1)
    sink = _Sink(feed)
    stream = box(b"ftyp") + box(b"moov", avcc)
    stream += box(b"moof") + mdat(1)          # P-frame before any keyframe: dropped
    stream += box(b"moof") + mdat(5)          # IDR starts the GOP
    stream += box(b"moof") + mdat(1)
    sink.write(stream[:13])                   # arrives in arbitrary pieces
    sink.write(stream[13:])
    assert feed.codec == "avc1.64001F"
    assert feed.init.startswith(box(b"ftyp"))
    assert len(feed.gop) == 2
    assert _codec(b"") == "avc1.42E01F"

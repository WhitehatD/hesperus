"""
Hesperus — Camera management API (owner login required, see app/auth.py).

  GET    /api/devices                      list with live state
  POST   /api/devices                      new camera -> adoption code (1 h)
  POST   /api/devices/{id}/adoption        fresh adoption code for a pending camera
  PATCH  /api/devices/{id}                 name, primary, login, timezone
  DELETE /api/devices/{id}                 drop the tunnel, tell the camera to forget, delete
  WS     /api/devices/{id}/stream          live video via go2rtc (WebRTC, MSE fallback)
  GET    /api/devices/{id}/snapshot        current full-resolution JPEG (not stored)
  POST   /api/devices/{id}/capture         snapshot into the gallery + analysis
  POST   /api/devices/{id}/move            {direction, steps}
  GET    /api/devices/{id}/presets         saved views
  POST   /api/devices/{id}/presets         {name} save the current view
  POST   /api/devices/{id}/presets/{slot}  go to a saved view
  POST   /api/devices/{id}/clock           sync the camera clock now
"""

from datetime import datetime

import asyncio

from fastapi import APIRouter, HTTPException, WebSocket
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select, update

from app.auth import COOKIE_NAME, auth_enabled, valid_session_token
from app.config import settings
from app.db import database
from app.devices import secrets as device_secrets
from app.devices.dlink import CameraError, DLinkCamera
from app.devices.manager import manager
from app.devices.models import Device

router = APIRouter(prefix="/devices", tags=["Devices"])

KINDS = {"dlink-dcs5222l"}


class DeviceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    kind: str = "dlink-dcs5222l"


class DeviceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    primary: bool | None = None
    username: str | None = Field(default=None, min_length=1, max_length=64)
    password: str | None = Field(default=None, min_length=1, max_length=128)
    timezone: str | None = Field(default=None, max_length=64)


class Move(BaseModel):
    direction: str
    steps: int = Field(default=1, ge=1, le=3)


class PresetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=14)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


def _view(device: Device) -> dict:
    health = manager.health.get(device.id, {})
    return {
        "id": device.id,
        "name": device.name,
        "kind": device.kind,
        "status": device.status,
        "state": manager.state(device),
        "primary": device.primary,
        "has_login": bool(device.password_encrypted),
        "username": device.username,
        "timezone": device.timezone,
        "fingerprint": device.key_fingerprint,
        "tls_pinned": bool(device.tls_pin),
        "created_at": _iso(device.created_at),
        "enrolled_at": _iso(device.enrolled_at),
        "last_seen": _iso(device.last_seen),
        "last_error": health.get("error") or device.last_error,
        "adoption_expires": _iso(device.token_expires) if device.status == "pending" else None,
    }


async def _get(db, device_id: int) -> Device:
    device = await db.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="No such camera")
    return device


async def _camera(device_id: int, fn, *args):
    """Run a driver call and map camera failures to HTTP errors."""
    try:
        return await manager.call(device_id, fn, *args)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except (CameraError, OSError) as e:
        raise HTTPException(status_code=502, detail=str(e) or "Camera did not answer") from e


@router.get("")
async def list_devices():
    async with database.async_session() as db:
        devices = (await db.execute(select(Device).order_by(Device.id))).scalars().all()
        return {"devices": [_view(d) for d in devices]}


@router.post("", status_code=201)
async def create_device(body: DeviceCreate):
    if body.kind not in KINDS:
        raise HTTPException(status_code=422, detail=f"Unsupported camera kind '{body.kind}'")
    async with database.async_session() as db:
        has_primary = (await db.execute(select(Device.id).where(Device.primary.is_(True)))).first()
        device = Device(name=body.name.strip(), kind=body.kind, primary=not has_primary)
        token = manager.new_token(device)
        try:
            code = manager.adoption_code(token)
        except RuntimeError as e:
            raise HTTPException(status_code=503, detail=str(e)) from e
        db.add(device)
        await db.commit()
        await db.refresh(device)
        return {"device": _view(device), "adoption_code": code}


@router.post("/{device_id}/adoption")
async def renew_adoption(device_id: int):
    async with database.async_session() as db:
        device = await _get(db, device_id)
        if device.status != "pending":
            raise HTTPException(status_code=409, detail="Camera is already adopted")
        token = manager.new_token(device)
        try:
            code = manager.adoption_code(token)
        except RuntimeError as e:
            raise HTTPException(status_code=503, detail=str(e)) from e
        await db.commit()
        return {"device": _view(device), "adoption_code": code}


@router.patch("/{device_id}")
async def update_device(device_id: int, body: DeviceUpdate):
    async with database.async_session() as db:
        device = await _get(db, device_id)
        if body.name is not None:
            device.name = body.name.strip()
        if body.username is not None:
            device.username = body.username
        if body.timezone is not None:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                ZoneInfo(body.timezone)
            except (ZoneInfoNotFoundError, ValueError) as e:
                raise HTTPException(status_code=422, detail="Unknown timezone") from e
            device.timezone = body.timezone
        if body.primary is True:
            await db.execute(update(Device).where(Device.id != device_id).values(primary=False))
            device.primary = True
        elif body.primary is False:
            device.primary = False
        new_login = body.password is not None or body.username is not None
        if body.password is not None:
            device.password_encrypted = device_secrets.encrypt(body.password)
        await db.commit()
        await db.refresh(device)
    if new_login and device.id in manager.sessions:
        await manager.check(device.id)
        async with database.async_session() as db:
            device = await _get(db, device_id)
    return {"device": _view(device)}


@router.delete("/{device_id}")
async def delete_device(device_id: int):
    async with database.async_session() as db:
        device = await _get(db, device_id)
        forgotten = False
        if device.id in manager.sessions and device.password_encrypted:
            try:
                await manager.call(device.id, DLinkCamera.forget)
                forgotten = True
            except (CameraError, OSError, ValueError):
                pass
        manager.disconnect(device.id)
        manager.health.pop(device.id, None)
        await db.delete(device)
        await db.commit()
    return {"ok": True, "camera_forgot": forgotten}


@router.websocket("/{device_id}/stream")
async def stream(websocket: WebSocket, device_id: int):
    """Live video signalling for the go2rtc player (WebRTC, MSE fallback).

    Proxies the browser's WebSocket to go2rtc's /api/ws for this camera; go2rtc
    itself is never exposed. WebSockets bypass OwnerAuthMiddleware (it only
    handles HTTP scopes), so the owner cookie is checked here."""
    import websockets

    if auth_enabled() and not valid_session_token(websocket.cookies.get(COOKIE_NAME)):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    try:
        name = await manager.live_stream(device_id)
    except (CameraError, ValueError, OSError) as e:
        await websocket.send_json({"type": "error", "value": str(e)})
        await websocket.close(code=1011)
        return
    upstream_url = settings.go2rtc_url.replace("http", "ws", 1) + f"/api/ws?src={name}"
    try:
        async with websockets.connect(upstream_url, max_size=None, open_timeout=10) as upstream:
            async def to_upstream():
                while True:
                    msg = await websocket.receive()
                    if msg["type"] == "websocket.disconnect":
                        return
                    if msg.get("text") is not None:
                        await upstream.send(msg["text"])
                    elif msg.get("bytes") is not None:
                        await upstream.send(msg["bytes"])

            async def to_browser():
                async for msg in upstream:
                    if isinstance(msg, bytes):
                        await websocket.send_bytes(msg)
                    else:
                        await websocket.send_text(msg)

            tasks = [asyncio.create_task(to_upstream()), asyncio.create_task(to_browser())]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
    except (OSError, websockets.WebSocketException):
        pass
    finally:
        try:
            await websocket.close()
        except RuntimeError:
            pass


@router.get("/{device_id}/snapshot")
async def snapshot(device_id: int):
    jpeg = await _camera(device_id, DLinkCamera.snapshot)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/{device_id}/capture")
async def capture(device_id: int):
    try:
        task_id = await manager.capture(device_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except (CameraError, OSError) as e:
        raise HTTPException(status_code=502, detail=str(e) or "Camera did not answer") from e
    return {"task_id": task_id}


@router.post("/{device_id}/move")
async def move(device_id: int, body: Move):
    return await _camera(device_id, DLinkCamera.move_checked, body.direction, body.steps)


@router.get("/{device_id}/presets")
async def presets(device_id: int):
    return {"presets": await _camera(device_id, DLinkCamera.presets)}


@router.post("/{device_id}/presets")
async def save_preset(device_id: int, body: PresetCreate):
    slot = await _camera(device_id, DLinkCamera.save_preset, body.name)
    return {"slot": slot, "presets": await _camera(device_id, DLinkCamera.presets)}


@router.post("/{device_id}/presets/{slot}")
async def goto_preset(device_id: int, slot: str):
    await _camera(device_id, DLinkCamera.goto_preset, slot)
    return {"ok": True}


@router.post("/{device_id}/clock")
async def sync_clock(device_id: int):
    offset = await _camera(device_id, lambda c: c.sync_clock(tolerance=1))
    return {"offset_before_s": round(offset, 1)}

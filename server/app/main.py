"""
Thesis IoT Server — FastAPI Application Entry Point
"""

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.api.routes import router as api_router
from app.api.scheduler_routes import router as scheduler_router
from app.api.firmware_routes import router as firmware_router
from app.api.wifi_routes import router as wifi_router
from app.api.agent_routes import router as agent_router
from app.api.benchmark_routes import router as benchmark_router
from app.api.camera_routes import router as camera_router
from app.api.device_routes import router as device_router
from app.mqtt.client import mqtt_client, mqtt_config
from app.auth import OwnerAuthMiddleware, router as auth_router
from app.db.database import create_tables


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    # Ensure upload and firmware directories exist
    os.makedirs(settings.upload_dir, exist_ok=True)
    os.makedirs(settings.firmware_dir, exist_ok=True)

    # Create DB tables
    await create_tables()
    print("[OK] Database tables ready")

    # Continue task_ids after the highest one already stored (see
    # app/benchmark/ids.py for why restarting at 1 broke the gallery).
    from app.benchmark.ids import seed_task_ids
    from app.db.database import highest_task_id
    seed_task_ids(await highest_task_id())

    # Connect MQTT
    await mqtt_client.connection()
    print(f"[OK] MQTT connected to {settings.mqtt_broker_host}:{settings.mqtt_broker_port}")

    # Clean up stale quick-capture sequences and old completed schedules
    from app.db.database import async_session
    from app.scheduler.service import cleanup_stale_schedules
    async with async_session() as db:
        cleaned = await cleanup_stale_schedules(db)
        if cleaned:
            print(f"[OK] Cleaned {cleaned} stale schedule(s)")

    # Security: warn if WiFi credential encryption key is not set
    if not settings.wifi_config_encryption_key:
        print("[WARN] wifi_config_encryption_key is not set — WiFi credentials stored unencrypted")

    # Camera gateway + device manager (app/devices)
    from app.devices.gateway import DeviceGateway
    from app.devices.manager import manager as device_manager
    gateway = None
    if settings.device_gateway_port:
        gateway = DeviceGateway(device_manager)
        try:
            await gateway.start()
            device_manager.gateway = gateway
        except OSError as e:
            print(f"[WARN] Device gateway not started: {e}")
            gateway = None
    device_manager.start()

    yield

    await device_manager.stop()
    if gateway is not None:
        await gateway.stop()

    # Disconnect MQTT
    await mqtt_client.client.disconnect()
    print("[WARN] MQTT disconnected")


app = FastAPI(
    title=settings.app_name,
    description=(
        "Cloud server for Autonomous IoT Visual Monitoring. "
        "Handles AI planning, MQTT command dispatch, image upload, and visual analysis."
    ),
    version="0.2.0",
    lifespan=lifespan,
)

# ── CORS (allow dashboard) ──────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://89.167.11.147",
        "http://89.167.11.147:8000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Owner login: every route below needs it, see app/auth.py ──
# Added after CORS, so Starlette runs it outside CORS: a 401 carries no CORS
# headers. Fine here, the dashboard is same-origin (nginx serves both).
app.add_middleware(OwnerAuthMiddleware)

# ── Routes ───────────────────────────────────────────────
app.include_router(auth_router, prefix="/api")
app.include_router(api_router, prefix="/api")
app.include_router(scheduler_router, prefix="/api")
app.include_router(firmware_router, prefix="/api")
app.include_router(wifi_router, prefix="/api")
app.include_router(agent_router, prefix="/api")
app.include_router(benchmark_router, prefix="/api")
app.include_router(camera_router, prefix="/api")
app.include_router(device_router, prefix="/api")


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "ok",
        "service": settings.app_name,
        "mqtt_broker": f"{settings.mqtt_broker_host}:{settings.mqtt_broker_port}",
    }

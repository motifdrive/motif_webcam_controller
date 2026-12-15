"""HTTP/WebSocket API + dashboard for external software and operators."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import __version__
from .manager import CameraManager
from .protocol.messages import CameraMode
from .transport import scan

WEB_DIR = Path(__file__).parent / "web"


class Selection(BaseModel):
    cameras: list[str] | None = None   # None = all cameras
    label: str | None = None


class StopRequest(Selection):
    sleep: bool | None = None          # None = config sleep_after_record


class ModeRequest(BaseModel):
    mode: str | int


class ConnectRequest(BaseModel):
    cameras: list[str] | None = None
    force_verify: bool = False


def create_app(manager: CameraManager, manage_lifecycle: bool = True) -> FastAPI:
    """manage_lifecycle=False when the manager is owned by someone else (the desktop app)."""
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if manage_lifecycle:
            await manager.start()
        yield
        if manage_lifecycle:
            await manager.shutdown()

    app = FastAPI(title="Osmo Action Controller", version=__version__, lifespan=lifespan)

    def cam_or_404(cam_id: str):
        try:
            return manager.get(cam_id)
        except KeyError as e:
            raise HTTPException(404, str(e)) from None

    def check_ids(ids: list[str] | None) -> None:
        for i in ids or []:
            cam_or_404(i)

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/api/cameras")
    async def list_cameras():
        return manager.snapshot()

    @app.get("/api/cameras/{cam_id}")
    async def get_camera(cam_id: str):
        return cam_or_404(cam_id).snapshot()

    @app.post("/api/connect")
    async def connect(req: ConnectRequest | None = None):
        req = req or ConnectRequest()
        check_ids(req.cameras)
        return {"errors": await manager.connect(req.cameras, req.force_verify)}

    @app.post("/api/disconnect")
    async def disconnect(req: Selection | None = None):
        req = req or Selection()
        check_ids(req.cameras)
        await manager.disconnect(req.cameras)
        return {"ok": True}

    @app.post("/api/record/start")
    async def record_start(req: Selection | None = None):
        req = req or Selection()
        check_ids(req.cameras)
        return await manager.start_recording(req.cameras, req.label)

    @app.post("/api/record/stop")
    async def record_stop(req: StopRequest | None = None):
        req = req or StopRequest()
        check_ids(req.cameras)
        return await manager.stop_recording(req.cameras, sleep=req.sleep)

    @app.get("/api/session")
    async def session():
        return manager.session

    @app.post("/api/cameras/{cam_id}/mode")
    async def set_mode(cam_id: str, req: ModeRequest):
        cam = cam_or_404(cam_id)
        if isinstance(req.mode, int):
            mode = req.mode
        else:
            try:
                mode = CameraMode[req.mode.upper()].value
            except KeyError:
                raise HTTPException(400, f"unknown mode; use one of {[m.name.lower() for m in CameraMode]}") from None
        return (await cam.set_mode(mode)).as_dict()

    @app.post("/api/cameras/{cam_id}/sleep")
    async def sleep(cam_id: str):
        return (await cam_or_404(cam_id).sleep()).as_dict()

    @app.post("/api/cameras/{cam_id}/wake")
    async def wake(cam_id: str):
        return (await cam_or_404(cam_id).wake()).as_dict()

    @app.post("/api/sleep")
    async def sleep_all(req: Selection | None = None):
        req = req or Selection()
        check_ids(req.cameras)
        return await manager.sleep(req.cameras)

    @app.post("/api/wake")
    async def wake_all(req: Selection | None = None):
        req = req or Selection()
        check_ids(req.cameras)
        return await manager.wake(req.cameras)

    @app.get("/api/scan")
    async def do_scan(timeout: float = 5.0):
        try:
            return {"devices": await scan(timeout, manager.config.adapter)}
        except Exception as e:  # no adapter / BlueZ not running
            raise HTTPException(503, f"BLE scan failed: {e}") from None

    @app.websocket("/api/events")
    async def events(ws: WebSocket):
        await ws.accept()
        q = manager.events.subscribe()
        try:
            await ws.send_json({"type": "snapshot", **manager.snapshot()})
            while True:
                await ws.send_json(await q.get())
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        finally:
            manager.events.unsubscribe(q)

    return app

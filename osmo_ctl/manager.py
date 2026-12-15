"""Group control of several cameras: connect, synchronized record start/stop, events."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path

from .camera import CameraError, CommandResult, OsmoCamera
from .config import CameraConfig, Config
from .simulator import SimulatedTransport
from .transport import BleakTransport

log = logging.getLogger(__name__)


class EventBus:
    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def publish(self, event: dict) -> None:
        for q in list(self._subs):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass  # slow consumer: drop


class CameraManager:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.events = EventBus()
        self.cameras: dict[str, OsmoCamera] = {}
        self.connect_lock = asyncio.Lock()
        self.session: dict | None = None        # current / last recording session
        self.config.log_dir.mkdir(parents=True, exist_ok=True)
        for cc in config.cameras:
            self.add_camera(cc)

    # ------------------------------------------------------------- setup
    def add_camera(self, cc: CameraConfig) -> OsmoCamera:
        if cc.id in self.cameras:
            raise ValueError(f"camera {cc.id!r} already exists")
        if cc.address.startswith("SIM:"):
            transport = SimulatedTransport(cc.address)
        else:
            transport = BleakTransport(cc.address, self.config.adapter)
        cam = OsmoCamera(cc.id, cc.name, cc.address, cc.number, transport, self.config.identity,
                         on_event=self._on_camera_event,
                         approve_timeout=self.config.approve_timeout,
                         connect_timeout=self.config.connect_timeout,
                         command_timeout=self.config.command_timeout)
        self.cameras[cc.id] = cam
        return cam

    def get(self, cam_id: str) -> OsmoCamera:
        try:
            return self.cameras[cam_id]
        except KeyError:
            raise KeyError(f"unknown camera {cam_id!r}") from None

    def _select(self, ids: list[str] | None) -> list[OsmoCamera]:
        return [self.get(i) for i in ids] if ids else list(self.cameras.values())

    def _on_camera_event(self, cam: OsmoCamera, kind: str, data: dict) -> None:
        if kind != "status":
            log.info("[%s] event %s %s", cam.id, kind, data)
        self.events.publish({"type": kind, "camera": cam.id, "ts": time.time(), **data})

    # -------------------------------------------------------- connections
    async def start(self) -> None:
        """Connect everything and keep reconnecting (used by the server)."""
        if self.config.auto_connect:
            for cam in self.cameras.values():
                cam.want_connected = True
                cam.start_reconnect_loop(self.connect_lock)

    async def connect(self, ids: list[str] | None = None, force_verify: bool = False) -> dict[str, str | None]:
        cams = self._select(ids)

        async def one(cam: OsmoCamera) -> str | None:
            try:
                await cam.connect(self.connect_lock, force_verify=force_verify)
                cam.start_reconnect_loop(self.connect_lock)
                return None
            except CameraError as e:
                return str(e)

        # BLE link setup is serialised by connect_lock; the handshakes overlap.
        results = await asyncio.gather(*(one(c) for c in cams))
        return {c.id: r for c, r in zip(cams, results)}

    async def disconnect(self, ids: list[str] | None = None) -> None:
        await asyncio.gather(*(c.disconnect() for c in self._select(ids)))

    async def shutdown(self) -> None:
        await self.disconnect()

    # ---------------------------------------------------------- recording
    async def start_recording(self, ids: list[str] | None = None, label: str | None = None) -> dict:
        cams = self._select(ids)
        # A repeated start while the session is still running must not replace the
        # session that holds the real start times.
        if (self.session and self.session.get("stop") is None
                and all(c.is_recording for c in cams)
                and {c.id for c in cams} <= set(self.session.get("cameras", []))):
            return self.session
        t_req = time.time()
        results = await asyncio.gather(*(self._start_one(c) for c in cams))
        res = {c.id: r.as_dict() for c, r in zip(cams, results)}
        sent = [r["sent_at"] for r in res.values() if r.get("sent_at")]
        self.session = {
            "session_id": time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6],
            "label": label,
            "requested_at": t_req,
            "cameras": [c.id for c in cams],
            "start": res,
            "send_skew_ms": round((max(sent) - min(sent)) * 1000, 1) if len(sent) > 1 else 0.0,
            "stop": None,
        }
        self._log_session("start")
        self.events.publish({"type": "session", "action": "start", "ts": t_req, "session": self.session})
        return self.session

    async def stop_recording(self, ids: list[str] | None = None) -> dict:
        cams = self._select(ids)
        t_req = time.time()
        # Collect the camera-side start times before they are cleared by the stop.
        started = {c.id: c.record_started_at for c in cams}
        results = await asyncio.gather(*(self._stop_one(c) for c in cams))
        res = {c.id: r.as_dict() for c, r in zip(cams, results)}
        stop = {"requested_at": t_req, "result": res, "camera_record_started_at": started}
        if self.session is None:
            self.session = {"session_id": None, "cameras": [c.id for c in cams], "start": None}
        self.session["stop"] = stop
        self._log_session("stop")
        self.events.publish({"type": "session", "action": "stop", "ts": t_req, "session": self.session})
        return self.session

    @staticmethod
    async def _start_one(cam: OsmoCamera) -> CommandResult:
        if cam.is_recording:
            return CommandResult(True, error="already recording")
        return await cam.start_record()

    @staticmethod
    async def _stop_one(cam: OsmoCamera) -> CommandResult:
        if cam.status is not None and not cam.is_recording:
            return CommandResult(True, error="not recording")
        return await cam.stop_record()

    def _log_session(self, action: str) -> None:
        path: Path = self.config.log_dir / "sessions.jsonl"
        with path.open("a") as f:
            f.write(json.dumps({"action": action, "ts": time.time(), **(self.session or {})}) + "\n")

    # -------------------------------------------------------------- query
    def snapshot(self) -> dict:
        cams = [c.snapshot() for c in self.cameras.values()]
        return {
            "cameras": cams,
            "summary": {
                "total": len(cams),
                "connected": sum(c["state"] in ("connected", "sleeping") for c in cams),
                "recording": sum(bool(c["status"] and c["status"]["recording"]) for c in cams),
            },
            "session": self.session,
        }

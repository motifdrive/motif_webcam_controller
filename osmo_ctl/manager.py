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
from .gps import GpsService
from .simulator import SimulatedTransport
from .transport import BleakTransport

log = logging.getLogger(__name__)

# A camera found recording after a restart belongs to the logged open session when its
# start (PC time - record_time, whole seconds) is this close to the logged send time.
# Covers BLE latency, second truncation and a WSL clock that was corrected meanwhile.
RESUME_TOLERANCE_S = 10.0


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
        # Session left open in sessions.jsonl by an app that ended while recording;
        # resumed or closed once its cameras report in (see _check_open_session).
        self._open_session: dict | None = None
        self._open_idle: set[str] = set()       # cameras of it seen not recording
        self._rewake_task: asyncio.Task | None = None
        self._record_lock = asyncio.Lock()       # one start/stop sequence at a time
        self.config.log_dir.mkdir(parents=True, exist_ok=True)
        self.gps = GpsService(config.gps, self, config.log_dir) if config.gps.enabled else None
        for cc in config.cameras:
            self.add_camera(cc)
        self._open_session = self._load_open_session()
        if self._open_session:
            log.info("session %s was still open when the app last ended",
                     self._open_session.get("session_id"))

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
                         command_timeout=self.config.command_timeout,
                         wake_timeout=self.config.wake_timeout)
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
        if self._open_session and kind in ("recording", "status"):
            self._check_open_session(cam, kind, data)

    # ------------------------------------------------- session after restart
    def _load_open_session(self) -> dict | None:
        """The last session in sessions.jsonl if it was started (or resumed) but never stopped."""
        path = self.config.log_dir / "sessions.jsonl"
        try:
            lines = path.read_text().splitlines()
        except OSError:
            return None
        for line in reversed(lines):
            try:
                entry = json.loads(line)
            except ValueError:
                continue            # torn last line (killed mid-write): look further up
            if entry.get("action") not in ("start", "resume") or not entry.get("session_id"):
                return None
            entry.pop("action", None)
            entry.pop("ts", None)
            return entry
        return None

    def _check_open_session(self, cam: OsmoCamera, kind: str, data: dict) -> None:
        sess = self._open_session
        if cam.id not in sess.get("cameras", []):
            return
        if kind == "recording" and data.get("recording"):
            if self.session is None and self._matches_open_session(cam.id, data.get("at")):
                self._resume_session(cam.id)
        elif kind == "status" and not cam.is_recording:
            # Stopped while the app was not running (e.g. on the camera itself).
            self._open_idle.add(cam.id)
            if self._open_idle >= set(sess["cameras"]):
                self._close_open_session()

    def _matches_open_session(self, cam_id: str, started_at: float | None) -> bool:
        if started_at is None:
            return False
        sess = self._open_session
        sent = ((sess.get("start") or {}).get(cam_id) or {}).get("sent_at")
        ref = sent or sess.get("requested_at")
        return ref is not None and abs(started_at - ref) <= RESUME_TOLERANCE_S

    def _resume_session(self, cam_id: str) -> None:
        """A camera of the open session is still recording: carry on with that session,
        so the later stop is logged under the same session_id."""
        sess = self._open_session
        self._open_session = None
        sess.setdefault("resumed", []).append({"at": time.time(), "first_camera": cam_id})
        self.session = sess
        log.info("resumed session %s: %s is still recording", sess["session_id"], cam_id)
        self._log_session("resume")
        self.events.publish({"type": "session", "action": "resume", "ts": time.time(),
                             "session": self.session})

    def _close_open_session(self) -> None:
        """Every camera of the open session reports it is no longer recording: log the
        stop, marked as not sent by the app (no stop time is known)."""
        sess = self._open_session
        self._open_session = None
        now = time.time()
        sess["stop"] = {"requested_at": None, "result": None, "camera_record_started_at": None,
                        "sleep": None, "stopped_while_app_down": True, "noticed_at": now}
        self.session = sess
        log.info("session %s was stopped while the app was not running", sess["session_id"])
        self._log_session("stop")
        self.events.publish({"type": "session", "action": "stop", "ts": now, "session": self.session})

    # -------------------------------------------------------- connections
    async def start(self) -> None:
        """Connect everything and keep reconnecting (used by the server)."""
        if self.config.auto_connect:
            for cam in self.cameras.values():
                cam.want_connected = True
                cam.start_reconnect_loop(self.connect_lock)
        if self.config.rewake_minutes > 0 and self._rewake_task is None:
            self._rewake_task = asyncio.get_running_loop().create_task(self._rewake_loop())
        if self.gps:
            self.gps.start()

    @property
    def record_busy(self) -> bool:
        """A record start/stop sequence (incl. wake-up) is running."""
        return self._record_lock.locked()

    async def _rewake_loop(self, period: float = 30.0) -> None:
        """Cameras can only be woken over BLE within 30 min of falling asleep, so
        wake each sleeping camera briefly and put it back to sleep before that."""
        while True:
            await asyncio.sleep(period)
            try:
                await self.rewake_due()
            except Exception:
                log.exception("rewake check failed")

    async def rewake_due(self) -> list[str]:
        limit = self.config.rewake_minutes * 60
        now = time.monotonic()
        due = [c for c in self.cameras.values()
               if c.asleep and c.sleep_since is not None and now - c.sleep_since >= limit
               and (c.next_rewake_at is None or now >= c.next_rewake_at)]
        if due:
            log.info("keep-alive wake: %s", [c.id for c in due])
            await asyncio.gather(*(c.rewake() for c in due))
        return [c.id for c in due]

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
        if self._rewake_task:
            self._rewake_task.cancel()
            self._rewake_task = None
        if self.gps:
            await self.gps.stop()
        await self.disconnect()

    # -------------------------------------------------------------- power
    async def sleep(self, ids: list[str] | None = None) -> dict:
        cams = self._select(ids)
        res = await asyncio.gather(*(c.sleep() for c in cams))
        return {c.id: r.as_dict() for c, r in zip(cams, res)}

    async def wake(self, ids: list[str] | None = None) -> dict:
        cams = self._select(ids)
        res = await asyncio.gather(*(c.wake() for c in cams))
        return {c.id: r.as_dict() for c, r in zip(cams, res)}

    # ---------------------------------------------------------- recording
    async def start_recording(self, ids: list[str] | None = None, label: str | None = None) -> dict:
        cams = self._select(ids)
        async with self._record_lock:
            # A repeated start while the session is still running must not replace the
            # session that holds the real start times.
            if (self.session and self.session.get("stop") is None
                    and all(c.is_recording for c in cams)
                    and {c.id for c in cams} <= set(self.session.get("cameras", []))):
                return self.session
            t_req = time.time()
            # Wake sleeping cameras first, then start all together to keep them in sync.
            asleep = [c for c in cams if c.asleep]
            woke: dict = {}
            if asleep:
                wake_res = await asyncio.gather(*(c.wake() for c in asleep))
                woke = {c.id: r.as_dict() for c, r in zip(asleep, wake_res)}
            failed_wake = {cid for cid, r in woke.items() if not r["ok"]}
            results = await asyncio.gather(*(
                self._start_one(c) if c.id not in failed_wake else self._failed(woke[c.id]["error"])
                for c in cams))
            return self._finish_start(cams, results, t_req, woke, label)

    @staticmethod
    async def _failed(error: str) -> CommandResult:
        return CommandResult(False, error=error)

    def _finish_start(self, cams, results, t_req, woke, label) -> dict:
        self._open_session = None       # a new session supersedes the one left open
        res = {c.id: r.as_dict() for c, r in zip(cams, results)}
        sent = [r["sent_at"] for r in res.values() if r.get("sent_at")]
        self.session = {
            "session_id": time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6],
            "label": label,
            "requested_at": t_req,
            "cameras": [c.id for c in cams],
            "start": res,
            "send_skew_ms": round((max(sent) - min(sent)) * 1000, 1) if len(sent) > 1 else 0.0,
            "wake": woke or None,
            "stop": None,
        }
        self._log_session("start")
        self.events.publish({"type": "session", "action": "start", "ts": t_req, "session": self.session})
        return self.session

    async def stop_recording(self, ids: list[str] | None = None, sleep: bool | None = None) -> dict:
        """Stop recording; then put the cameras to sleep if `sleep` (None = config.sleep_after_record)."""
        cams = self._select(ids)
        if sleep is None:
            sleep = self.config.sleep_after_record
        async with self._record_lock:
            t_req = time.time()
            # Collect the camera-side start times before they are cleared by the stop.
            started = {c.id: c.record_started_at for c in cams}
            results = await asyncio.gather(*(self._stop_one(c) for c in cams))
            res = {c.id: r.as_dict() for c, r in zip(cams, results)}
            slept = None
            if sleep:
                ok = [c for c in cams if res[c.id]["ok"] and c.is_ready]
                slept_res = await asyncio.gather(*(self._sleep_after_stop(c) for c in ok))
                slept = {c.id: r.as_dict() for c, r in zip(ok, slept_res)}
            return self._finish_stop(cams, t_req, res, started, slept)

    @staticmethod
    async def _sleep_after_stop(cam: OsmoCamera, timeout: float = 8.0, settle: float = 1.0) -> CommandResult:
        # Wait until the camera reports it stopped (file closed), then sleep.
        t0 = time.monotonic()
        while cam.is_recording and time.monotonic() - t0 < timeout:
            await asyncio.sleep(0.1)
        if cam.is_recording:
            return CommandResult(False, error="still recording; not put to sleep")
        await asyncio.sleep(settle)
        return await cam.sleep()

    def _finish_stop(self, cams, t_req, res, started, slept) -> dict:
        stop = {"requested_at": t_req, "result": res, "camera_record_started_at": started,
                "sleep": slept}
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
            "gps": self.gps.snapshot() if self.gps else None,
        }

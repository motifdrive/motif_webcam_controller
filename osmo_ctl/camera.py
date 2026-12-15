"""One Osmo Action camera: connection handshake, commands, status tracking."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

from .protocol import Frame, FrameAssembler, encode_frame
from .protocol.messages import (DEVICE_IDS, describe_ret_code, KEY_RECORD, POWER_NORMAL, POWER_SLEEP, CameraStatus, Cmd,
                                CmdType, ConnectionRequest, ConnectionResponse, NewCameraStatus,
                                VersionInfo, key_report, mode_switch, power_mode, record_control,
                                ret_code, status_subscribe)
from .transport import Transport, TransportError

log = logging.getLogger(__name__)


class LinkState(str, Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"        # BLE link being set up
    PAIRING = "pairing"              # waiting for the camera (maybe a confirm popup on its screen)
    CONNECTED = "connected"          # protocol connected; commands allowed
    SLEEPING = "sleeping"            # camera asleep: link kept, no commands
    ERROR = "error"


class CameraError(RuntimeError):
    pass


@dataclass
class ControllerIdentity:
    """How this controller presents itself to the cameras.

    Keep it stable: the camera remembers paired remotes by it, and a changed
    identity brings back the confirm popup on the camera.
    """
    device_id: int = 0x12345678
    mac: bytes = bytes([0x38, 0x34, 0x56, 0x78, 0x9A, 0xBC])


@dataclass
class CommandResult:
    ok: bool
    ret_code: int | None = None
    latency_ms: float | None = None
    sent_at: float | None = None      # wall clock (time.time()) when the frame was written
    error: str | None = None

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


@dataclass
class _Pending:
    key: tuple[int, int]
    future: asyncio.Future = field(repr=False)


EventCallback = Callable[["OsmoCamera", str, dict], None]


class OsmoCamera:
    def __init__(self, cam_id: str, name: str, address: str, number: int, transport: Transport,
                 identity: ControllerIdentity, on_event: EventCallback | None = None,
                 approve_timeout: float = 60.0, connect_timeout: float = 20.0,
                 command_timeout: float = 2.0, wake_timeout: float = 30.0) -> None:
        self.id = cam_id
        self.name = name
        self.address = address
        self.number = number                      # camera index sent in the connection response
        self.transport = transport
        self.identity = identity
        self.on_event = on_event
        self.approve_timeout = approve_timeout
        self.connect_timeout = connect_timeout
        self.command_timeout = command_timeout
        self.wake_timeout = wake_timeout          # max time from wake request to "ready"

        self.state = LinkState.DISCONNECTED
        self.error: str | None = None
        self.model: str | None = None
        self.version: VersionInfo | None = None
        self.status: CameraStatus | None = None
        self.mode_info: NewCameraStatus | None = None
        self.last_status_at: float | None = None   # monotonic
        self.record_started_at: float | None = None  # wall clock, from first "recording" status
        self.connected_since: float | None = None
        # Sleep is tracked apart from the link state: the link may drop while asleep.
        self.asleep = False
        self.sleep_since: float | None = None      # monotonic
        self.next_rewake_at: float | None = None   # monotonic; set after a failed wake

        self.want_connected = False
        self._seq = random.randint(0, 0x7FFF)
        self._asm = FrameAssembler()
        self._pending: dict[int, _Pending] = {}
        self._cmd_waiters: dict[tuple[int, int], list[asyncio.Future]] = {}
        self._lock = asyncio.Lock()            # serialise connect/disconnect
        self._reconnect_task: asyncio.Task | None = None
        self._link_lost = asyncio.Event()           # also used to kick the reconnect loop
        self._power_lock = asyncio.Lock()           # serialise sleep / wake sequences
        self.transport.set_handlers(self._on_notify, self._on_link_lost)

    # ------------------------------------------------------------------ info
    def snapshot(self) -> dict:
        age = None if self.last_status_at is None else round(time.monotonic() - self.last_status_at, 1)
        return {
            "id": self.id, "name": self.name, "address": self.address, "number": self.number,
            "state": self.state.value, "error": self.error, "model": self.model,
            "firmware": self.version.sdk_version if self.version else None,
            "status": self.status.summary() if self.status else None,
            "mode_name": self.mode_info.mode_name if self.mode_info else None,
            "mode_param": self.mode_info.mode_param if self.mode_info else None,
            "status_age_s": age,
            "record_started_at": self.record_started_at,
            "asleep": self.asleep,
            "sleep_s": int(time.monotonic() - self.sleep_since) if self.asleep and self.sleep_since else None,
        }

    @property
    def is_ready(self) -> bool:
        return self.state == LinkState.CONNECTED and self.transport.is_connected

    @property
    def is_recording(self) -> bool:
        return bool(self.status and self.status.is_recording)

    def _emit(self, kind: str, **data) -> None:
        if self.on_event:
            try:
                self.on_event(self, kind, data)
            except Exception:
                log.exception("event callback failed")

    def _set_state(self, state: LinkState, error: str | None = None) -> None:
        if state != self.state or error != self.error:
            self.state, self.error = state, error
            log.info("[%s] state=%s%s", self.id, state.value, f" ({error})" if error else "")
            self._emit("state", state=state.value, error=error)

    # ------------------------------------------------------------ connection
    async def connect(self, connect_lock: asyncio.Lock | None = None, force_verify: bool = False) -> None:
        """BLE connect + protocol handshake + status subscription.

        connect_lock serialises the BLE link setup across cameras sharing one
        adapter (BlueZ handles one LE connection attempt at a time)."""
        self.want_connected = True
        async with self._lock:
            if self.is_ready:
                return
            try:
                self._set_state(LinkState.CONNECTING)
                self._asm.reset()
                if connect_lock:
                    async with connect_lock:
                        await self.transport.connect(self.connect_timeout)
                else:
                    await self.transport.connect(self.connect_timeout)
                self._set_state(LinkState.PAIRING)
                await self._handshake(verify_mode=1 if force_verify else 0)
                self.connected_since = time.time()
                self._mark_awake()
                self._set_state(LinkState.CONNECTED)
                await self._send(Cmd.STATUS_SUBSCRIBE, CmdType.CMD_NO_RESPONSE, status_subscribe())
                try:
                    payload = await self._request(Cmd.VERSION_QUERY, CmdType.CMD_WAIT_RESULT, b"")
                    self.version = VersionInfo.decode(payload)
                except (asyncio.TimeoutError, CameraError):
                    log.warning("[%s] version query got no answer", self.id)
            except (TransportError, CameraError, asyncio.TimeoutError) as e:
                msg = str(e) or type(e).__name__
                await self.transport.disconnect()
                self._set_state(LinkState.ERROR, msg)
                raise CameraError(msg) from e

    async def _handshake(self, verify_mode: int) -> None:
        loop = asyncio.get_running_loop()
        cam_req: asyncio.Future = loop.create_future()
        self._cmd_waiters.setdefault(Cmd.CONNECTION, []).append(cam_req)
        try:
            req = ConnectionRequest(device_id=self.identity.device_id, mac=self.identity.mac,
                                    fw_version=0, verify_mode=verify_mode,
                                    verify_data=random.randint(0, 9999))
            # Step 1-2: our request; the camera acks right away (it may skip the ack
            # and send its own 0019 command directly).
            try:
                payload = await self._request(Cmd.CONNECTION, CmdType.CMD_WAIT_RESULT, req.encode(),
                                              timeout=self.command_timeout)
                rsp = ConnectionResponse.decode(payload)
                self.model = DEVICE_IDS.get(rsp.device_id & 0xFFFF, f"0x{rsp.device_id:X}")
                if rsp.ret_code != 0:
                    raise CameraError(f"connection request refused (ret={rsp.ret_code})")
            except asyncio.TimeoutError:
                if not cam_req.done():
                    log.info("[%s] no ack for connection request, waiting for camera", self.id)
            # Step 3: camera's own connection request carries the verdict. If the camera
            # shows a confirm popup, this waits for the user to press it.
            frame: Frame = await asyncio.wait_for(cam_req, self.approve_timeout)
        except asyncio.TimeoutError:
            raise CameraError("camera did not approve the connection "
                              "(check the confirm popup on the camera screen)") from None
        finally:
            waiters = self._cmd_waiters.get(Cmd.CONNECTION, [])
            if cam_req in waiters:
                waiters.remove(cam_req)

        cam = ConnectionRequest.decode(frame.payload)
        if self.model is None:
            self.model = DEVICE_IDS.get(cam.device_id & 0xFFFF, f"0x{cam.device_id:X}")
        if cam.verify_mode != 2:
            raise CameraError(f"unexpected verify_mode {cam.verify_mode} from camera")
        if cam.verify_data != 0:
            raise CameraError("camera rejected the connection")
        # Step 4: ack with the camera number.
        ack = ConnectionResponse(self.identity.device_id, 0, self.number).encode()
        await self._send(Cmd.CONNECTION, CmdType.ACK_NO_RESPONSE, ack, seq=frame.seq)

    async def disconnect(self) -> None:
        self.want_connected = False
        if self._reconnect_task:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        async with self._lock:
            await self.transport.disconnect()
            self._fail_pending("disconnected")
            self._set_state(LinkState.DISCONNECTED)

    def _on_link_lost(self) -> None:
        if self.state == LinkState.DISCONNECTED:
            return
        log.warning("[%s] BLE link lost", self.id)
        self._fail_pending("link lost")
        self._set_state(LinkState.DISCONNECTED, "link lost" if self.want_connected else None)
        self._link_lost.set()

    def start_reconnect_loop(self, connect_lock: asyncio.Lock | None, interval: float = 5.0) -> None:
        if self._reconnect_task and not self._reconnect_task.done():
            return

        async def loop():
            delay = 1.0
            while self.want_connected:
                if not self.is_ready and self.state not in (LinkState.CONNECTING, LinkState.PAIRING,
                                                            LinkState.SLEEPING):
                    try:
                        await self.connect(connect_lock)
                        delay = 1.0
                    except CameraError as e:
                        log.info("[%s] reconnect failed: %s (retry in %.0fs)", self.id, e, delay)
                        if await self._wait_kick(delay):
                            delay = 1.0          # kicked (e.g. wake-up sent): retry now
                        else:
                            # A sleeping camera is woken explicitly; retry it slowly.
                            delay = min(delay * 2, 60.0 if self.asleep else 30.0)
                        continue
                # Wake up immediately on link loss / kick, otherwise re-check periodically.
                await self._wait_kick(interval)

        self._reconnect_task = asyncio.get_running_loop().create_task(loop())

    async def _wait_kick(self, timeout: float) -> bool:
        self._link_lost.clear()
        try:
            await asyncio.wait_for(self._link_lost.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def _kick_reconnect(self) -> None:
        self._link_lost.set()

    # -------------------------------------------------------------- frames
    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) & 0xFFFF
        return self._seq

    async def _send(self, cmd: tuple[int, int], cmd_type: int, payload: bytes, seq: int | None = None) -> int:
        seq = self._next_seq() if seq is None else seq
        raw = encode_frame(cmd[0], cmd[1], cmd_type, payload, seq)
        log.debug("[%s] TX %s", self.id, raw.hex(" "))
        # Mirror the demo: GATT write-with-response when the frame expects an answer.
        await self.transport.write(raw, response=bool(cmd_type & 0x1F))
        return seq

    async def _request(self, cmd: tuple[int, int], cmd_type: int, payload: bytes,
                       timeout: float | None = None) -> bytes:
        seq = self._next_seq()
        fut = asyncio.get_running_loop().create_future()
        self._pending[seq] = _Pending(cmd, fut)
        try:
            await self._send(cmd, cmd_type, payload, seq=seq)
            frame: Frame = await asyncio.wait_for(fut, timeout or self.command_timeout)
            return frame.payload
        finally:
            self._pending.pop(seq, None)

    def _fail_pending(self, reason: str) -> None:
        for p in list(self._pending.values()):
            if not p.future.done():
                p.future.set_exception(CameraError(reason))
        self._pending.clear()

    def _on_notify(self, data: bytes) -> None:
        for frame in self._asm.feed(data):
            log.debug("[%s] RX %s", self.id, frame)
            self._dispatch(frame)

    def _dispatch(self, f: Frame) -> None:
        p = self._pending.get(f.seq)
        if p and p.key == f.key and (f.is_response or f.key != Cmd.CONNECTION):
            if not p.future.done():
                p.future.set_result(f)
            return
        if f.key == Cmd.STATUS_PUSH:
            self._update_status(CameraStatus.decode(f.payload))
            return
        if f.key == Cmd.NEW_STATUS_PUSH:
            self.mode_info = NewCameraStatus.decode(f.payload)
            return
        waiters = self._cmd_waiters.get(f.key)
        if waiters and not f.is_response:
            fut = waiters.pop(0)
            if not fut.done():
                fut.set_result(f)
            return
        if f.is_response:
            # e.g. an answer that arrived after its request timed out
            log.info("[%s] late/unmatched response %s", self.id, f)
            return
        log.debug("[%s] unhandled frame %s", self.id, f)

    def _update_status(self, st: CameraStatus) -> None:
        # The camera may still push a few frames while going to sleep: ignore them.
        if self.asleep and self.sleep_since and time.monotonic() - self.sleep_since < 3.0:
            return
        if self.asleep and st.power_mode == POWER_NORMAL:
            self._mark_awake()
        elif not self.asleep and st.power_mode == POWER_SLEEP:
            # Put to sleep on the camera itself (button / auto power-off): track it
            # like our own sleep so the keep-alive rewake also covers it.
            log.info("[%s] camera went to sleep by itself", self.id)
            self.asleep = True
            self.sleep_since = time.monotonic()
            self.next_rewake_at = None
            self._emit("power", asleep=True)
        prev = self.status
        self.status = st
        self.last_status_at = time.monotonic()
        was_rec = bool(prev and prev.is_recording)
        if st.is_recording and not was_rec:
            # record_time counts from the start; back-date to the camera's clock
            self.record_started_at = time.time() - st.record_time
            self._emit("recording", recording=True, at=self.record_started_at)
        elif was_rec and not st.is_recording:
            self._emit("recording", recording=False, at=time.time(), duration_s=prev.record_time)
            self.record_started_at = None
        if st.power_mode == POWER_SLEEP and self.state == LinkState.CONNECTED:
            self._set_state(LinkState.SLEEPING)
        elif st.power_mode == POWER_NORMAL and self.state == LinkState.SLEEPING:
            self._set_state(LinkState.CONNECTED)
        if st.temp_over and (prev is None or prev.temp_over != st.temp_over):
            self._emit("warning", message=f"temperature level {st.temp_over}")
        self._emit("status", status=st.summary())

    # ------------------------------------------------------------ commands
    def _require_ready(self) -> None:
        if not self.is_ready:
            raise CameraError(f"camera {self.id} not connected (state={self.state.value})")

    async def _command(self, cmd: tuple[int, int], payload: bytes,
                       cmd_type: int = CmdType.CMD_RESPONSE_OR_NOT,
                       timeout: float | None = None) -> CommandResult:
        try:
            self._require_ready()
        except CameraError as e:
            return CommandResult(False, error=str(e))
        sent_at = time.time()
        t0 = time.monotonic()
        try:
            payload = await self._request(cmd, cmd_type, payload, timeout)
        except asyncio.TimeoutError:
            return CommandResult(False, sent_at=sent_at, error="no response from camera")
        except (TransportError, CameraError) as e:
            return CommandResult(False, sent_at=sent_at, error=str(e))
        code = ret_code(payload)
        return CommandResult(code == 0, code, round((time.monotonic() - t0) * 1000, 1), sent_at,
                             None if code == 0 else describe_ret_code(code))

    async def start_record(self) -> CommandResult:
        return await self._command(Cmd.RECORD_CONTROL, record_control(True))

    async def stop_record(self) -> CommandResult:
        return await self._command(Cmd.RECORD_CONTROL, record_control(False))

    async def press_record_key(self) -> CommandResult:
        return await self._command(Cmd.KEY_REPORT, key_report(KEY_RECORD))

    MODE_SWITCH_TIMEOUT = 8.0

    async def push_gps(self, payload: bytes) -> bool:
        """Send a GPS data push (0x00 0x17). Fire-and-forget like DJI's demo: no response."""
        if not self.is_ready:
            return False
        try:
            await self._send(Cmd.GPS_PUSH, CmdType.CMD_NO_RESPONSE, payload)
            return True
        except (TransportError, CameraError) as e:
            log.debug("[%s] GPS push failed: %s", self.id, e)
            return False

    async def set_mode(self, mode: int) -> CommandResult:
        """Switch the shooting mode.

        A real camera may answer late (after the switch, which takes seconds) or
        not at all, so a status push showing the new mode also counts as success.
        """
        t0 = time.monotonic()
        sent_at = time.time()
        cmd = asyncio.ensure_future(
            self._command(Cmd.MODE_SWITCH, mode_switch(mode), timeout=self.MODE_SWITCH_TIMEOUT))
        try:
            while not cmd.done():
                st = self.status
                if (st is not None and st.camera_mode == mode and self.last_status_at is not None
                        and self.last_status_at > t0):
                    log.info("[%s] mode 0x%02X confirmed by status push", self.id, mode)
                    return CommandResult(True, None, round((time.monotonic() - t0) * 1000, 1), sent_at)
                await asyncio.wait({cmd}, timeout=0.1)
            res = cmd.result()
        finally:
            if not cmd.done():
                cmd.cancel()
        if not res.ok and res.ret_code is None and self.status is not None and self.status.camera_mode == mode:
            return CommandResult(True, None, res.latency_ms, res.sent_at)   # switched, but no ack
        return res

    # ---------------------------------------------------------- sleep / wake
    def _mark_awake(self) -> None:
        if self.asleep:
            self.asleep = False
            self.sleep_since = None
            self.next_rewake_at = None
            self._emit("power", asleep=False)

    async def sleep(self) -> CommandResult:
        async with self._power_lock:
            return await self._sleep_locked()

    async def _sleep_locked(self) -> CommandResult:
        if self.asleep:
            return CommandResult(True, error="already asleep")
        if self.is_recording:
            return CommandResult(False, error="recording; stop first")
        res = await self._command(Cmd.POWER_MODE, power_mode(POWER_SLEEP))
        if res.ok:
            self.asleep = True
            self.sleep_since = time.monotonic()
            self.next_rewake_at = None
            self._set_state(LinkState.SLEEPING)
            self._emit("power", asleep=True)
        return res

    async def wake(self) -> CommandResult:
        """Wake a sleeping camera via BLE advertising and wait until it is usable again.

        The camera drops the BLE link when it wakes; the reconnect loop brings it back.
        Works only if the camera has been asleep for < 30 min (camera limitation).
        """
        async with self._power_lock:
            return await self._wake_locked()

    async def _wake_locked(self) -> CommandResult:
        if not self.asleep:
            return CommandResult(self.is_ready, error=None if self.is_ready else
                                 f"camera {self.id} not connected (state={self.state.value})")
        sent_at, t0 = time.time(), time.monotonic()
        log.info("[%s] waking up", self.id)
        self._emit("power", waking=True)
        stop = asyncio.Event()
        # Keep advertising until the camera is back (or timeout): a sleeping camera
        # listens only now and then, so a short burst can be missed.
        adv = asyncio.ensure_future(self.transport.wake(self.wake_timeout, stop))
        try:
            while time.monotonic() - t0 < self.wake_timeout:
                if self.is_ready and not self.asleep:
                    break
                if adv.done() and adv.exception() is not None:
                    return CommandResult(False, sent_at=sent_at,
                                         error=f"wake-up advertising failed: {adv.exception()}")
                if self.state == LinkState.DISCONNECTED:
                    self._kick_reconnect()   # retry the connection now, not after backoff
                await asyncio.sleep(0.2)
            else:
                return CommandResult(False, sent_at=sent_at, error=(
                    "camera did not wake up (asleep over 30 min or out of range?) "
                    "- press the camera button"))
        finally:
            stop.set()
            try:
                await adv
            except Exception:
                pass
        return CommandResult(True, latency_ms=round((time.monotonic() - t0) * 1000, 1), sent_at=sent_at)

    async def rewake(self, settle: float = 2.0, retry_after: float = 300.0) -> CommandResult:
        """Wake and put back to sleep, so the camera stays wakeable over BLE."""
        async with self._power_lock:
            if not self.asleep:
                return CommandResult(True, error="not asleep")
            res = await self._wake_locked()
            if not res.ok:
                self.next_rewake_at = time.monotonic() + retry_after
                self._emit("warning", message=f"keep-alive wake failed: {res.error}")
                return res
            await asyncio.sleep(settle)
            return await self._sleep_locked()

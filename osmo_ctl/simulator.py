"""In-process fake Osmo Action camera that speaks the DJI R SDK protocol.

Lets the whole stack (protocol, camera, manager, API, UI) run without
Bluetooth hardware. Addresses of the form "SIM:<n>" use this transport.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time

from .protocol import FrameAssembler, encode_frame
from .protocol.messages import (Cmd, CameraStatus, CmdType, ConnectionRequest, ConnectionResponse,
                                NewCameraStatus, POWER_SLEEP)
from .transport import DisconnectHandler, NotifyHandler, TransportError

log = logging.getLogger(__name__)

OA5PRO_DEVICE_ID = 0xFF44


class SimulatedTransport:
    def __init__(self, address: str, latency: float = 0.02, approve_delay: float = 0.3,
                 mode_ack: bool = True) -> None:
        self.address = address
        self.gps_pushes: list[bytes] = []   # last GPS push payloads received
        self.mode_ack = mode_ack      # False: switch modes without answering (seen on real cameras)
        self.latency = latency
        self.approve_delay = approve_delay
        self._connected = False
        self._on_notify: NotifyHandler = lambda _d: None
        self._on_disconnect: DisconnectHandler = lambda: None
        self._asm = FrameAssembler()
        self._seq = random.randint(0, 0x7FFF)
        self._push_task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._rec_started: float | None = None
        self._slept_at: float | None = None
        self.max_sleep_s = 1800.0      # like the real camera: not wakeable after 30 min asleep
        self.wake_delay = 0.3
        self.status = CameraStatus(
            camera_mode=0x01, camera_status=0x01, video_resolution=16, fps_idx=6, eis_mode=1,
            record_time=0, fov_type=0, photo_ratio=0, real_time_countdown=0, timelapse_interval=0,
            timelapse_duration=0, remain_capacity_mb=random.randint(50_000, 120_000), remain_photo_num=9999,
            remain_time_s=random.randint(10_000, 20_000), user_mode=0, power_mode=0,
            camera_mode_next_flag=0x01, temp_over=0, photo_countdown_ms=0, loop_record_s=0,
            battery=random.randint(60, 100))

    # -- Transport interface -------------------------------------------------
    @property
    def is_connected(self) -> bool:
        return self._connected

    def set_handlers(self, on_notify: NotifyHandler, on_disconnect: DisconnectHandler) -> None:
        self._on_notify = on_notify
        self._on_disconnect = on_disconnect

    async def connect(self, timeout: float) -> None:
        await asyncio.sleep(self.latency * 5)
        if self.status.power_mode == POWER_SLEEP:
            raise TransportError("device not found (camera asleep)")
        self._connected = True

    async def wake(self, duration: float, stop: asyncio.Event) -> None:
        """Wake-up advertising: the camera wakes and drops the BLE link."""
        if self.status.power_mode == POWER_SLEEP and self._slept_at is not None \
                and time.monotonic() - self._slept_at <= self.max_sleep_s:
            await asyncio.sleep(self.wake_delay)
            self.status.power_mode = 0
            self._slept_at = None
            if self._connected:
                self.drop_link()
        try:
            await asyncio.wait_for(stop.wait(), duration)
        except asyncio.TimeoutError:
            pass

    async def disconnect(self) -> None:
        self._connected = False
        self._stop()

    async def write(self, data: bytes, response: bool) -> None:
        if not self._connected:
            raise TransportError("not connected")
        await asyncio.sleep(self.latency)
        for f in self._asm.feed(data):
            self._handle(f)

    def sleep_on_camera(self) -> None:
        """Test hook: the camera is put to sleep with its own button / auto power-off.

        It reports the sleep in one last status push, then stops pushing."""
        self.status.power_mode = POWER_SLEEP
        self._slept_at = time.monotonic()
        self._send(Cmd.STATUS_PUSH, CmdType.CMD_NO_RESPONSE, self.status.encode())

    def drop_link(self) -> None:
        """Test hook: simulate the camera going out of range."""
        self._connected = False
        self._stop()
        self._on_disconnect()

    # -- camera behaviour ----------------------------------------------------
    def _stop(self) -> None:
        if self._push_task:
            self._push_task.cancel()
            self._push_task = None
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()

    def _spawn(self, coro) -> None:
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def _send(self, cmd: tuple[int, int], cmd_type: int, payload: bytes, seq: int | None = None) -> None:
        if not self._connected:
            return
        if seq is None:
            self._seq = (self._seq + 1) & 0xFFFF
            seq = self._seq
        self._on_notify(encode_frame(cmd[0], cmd[1], cmd_type, payload, seq))

    def _ack(self, f, payload: bytes) -> None:
        self._send(f.key, CmdType.ACK_NO_RESPONSE, payload, seq=f.seq)

    def _handle(self, f) -> None:
        if self.status.power_mode == POWER_SLEEP:
            return  # asleep: the camera does not process commands
        if f.key == Cmd.CONNECTION:
            if f.is_response:
                return  # controller's final ack: link established
            self._ack(f, ConnectionResponse(OA5PRO_DEVICE_ID, 0).encode())

            async def approve():
                await asyncio.sleep(self.approve_delay)
                self._send(Cmd.CONNECTION, CmdType.CMD_WAIT_RESULT,
                           ConnectionRequest(OA5PRO_DEVICE_ID, bytes(6), verify_mode=2, verify_data=0).encode())
            self._spawn(approve())
        elif f.key == Cmd.STATUS_SUBSCRIBE:
            if self._push_task is None:
                self._push_task = asyncio.get_running_loop().create_task(self._push_loop())
        elif f.key == Cmd.RECORD_CONTROL:
            start = f.payload[4] == 0
            self._set_recording(start)
            self._ack(f, b"\x00" + b"\x00" * 4)
            self._push_status()
        elif f.key == Cmd.KEY_REPORT:
            if f.payload[0] == 0x01:
                self._set_recording(not self.status.is_recording)
            self._ack(f, b"\x00")
            self._push_status()
        elif f.key == Cmd.MODE_SWITCH:
            if not self.status.is_recording:
                self.status.camera_mode = f.payload[4]
                self.status.camera_mode_next_flag = f.payload[4]
                if self.mode_ack:
                    self._ack(f, b"\x00" + b"\x00" * 4)
            else:
                self._ack(f, b"\x02" + b"\x00" * 4)
            self._push_status()
        elif f.key == Cmd.GPS_PUSH:
            self.gps_pushes.append(bytes(f.payload))   # no response, like the real camera
            del self.gps_pushes[:-50]
        elif f.key == Cmd.POWER_MODE:
            self._ack(f, b"\x00")
            self.status.power_mode = f.payload[0]
            self._slept_at = time.monotonic() if f.payload[0] == POWER_SLEEP else None
        elif f.key == Cmd.VERSION_QUERY:
            pid = b"OA5PRO".ljust(16, b"\x00")
            self._ack(f, b"\x00\x00" + pid + b"SDK-V1.0\x00OsmoAction5Pro\x0001.00.00.00")
        else:
            if f.cmd_type & 0x1F:
                self._ack(f, b"\x00")

    def _set_recording(self, start: bool) -> None:
        if start and not self.status.is_recording:
            self._rec_started = time.monotonic()
            self.status.camera_status = 0x03
        elif not start and self.status.is_recording:
            self._rec_started = None
            self.status.camera_status = 0x01
            self.status.record_time = 0

    def _push_status(self) -> None:
        if self.status.power_mode == POWER_SLEEP:
            return
        if self._rec_started is not None:
            self.status.record_time = int(time.monotonic() - self._rec_started)
        self._send(Cmd.STATUS_PUSH, CmdType.CMD_NO_RESPONSE, self.status.encode())

    async def _push_loop(self) -> None:
        n = 0
        while self._connected:
            self._push_status()
            if n % 10 == 0:
                self._send(Cmd.NEW_STATUS_PUSH, CmdType.CMD_NO_RESPONSE,
                           NewCameraStatus("Video", "4K 60fps").encode())
            if n % 120 == 119 and self.status.battery > 1:
                self.status.battery -= 1
            if self._rec_started is not None and n % 2 == 0:
                self.status.remain_capacity_mb = max(0, self.status.remain_capacity_mb - 15)
                self.status.remain_time_s = max(0, self.status.remain_time_s - 1)
            n += 1
            await asyncio.sleep(0.5)

"""DATA-segment payloads for the commands this controller uses.

Reference: Osmo-GPS-Controller-Demo docs/protocol_data_segment.md
"""

from __future__ import annotations

import struct
from dataclasses import asdict, dataclass
from enum import IntEnum


class CmdType(IntEnum):
    CMD_NO_RESPONSE = 0x00
    CMD_RESPONSE_OR_NOT = 0x01
    CMD_WAIT_RESULT = 0x02
    ACK_NO_RESPONSE = 0x20
    ACK_RESPONSE_OR_NOT = 0x21
    ACK_WAIT_RESULT = 0x22


class Cmd:
    """(CmdSet, CmdID) pairs."""
    VERSION_QUERY = (0x00, 0x00)
    KEY_REPORT = (0x00, 0x11)
    DEVICE_RESTART = (0x00, 0x16)
    GPS_PUSH = (0x00, 0x17)
    CONNECTION = (0x00, 0x19)
    POWER_MODE = (0x00, 0x1A)
    STATUS_PUSH = (0x1D, 0x02)
    RECORD_CONTROL = (0x1D, 0x03)
    MODE_SWITCH = (0x1D, 0x04)
    STATUS_SUBSCRIBE = (0x1D, 0x05)
    NEW_STATUS_PUSH = (0x1D, 0x06)


DEVICE_IDS = {0xFF33: "Osmo Action 4", 0xFF44: "Osmo Action 5 Pro",
              0xFF55: "Osmo Action 6", 0xFF66: "Osmo 360"}

# The demo sends these fixed device_id / reserved values for 1D03 / 1D04;
# kept identical to what DJI tested.
RECORD_CTRL_DEVICE_ID = 0x33FF0000
MODE_SWITCH_DEVICE_ID = 0xFF330000
MODE_SWITCH_RESERVED = bytes([0x01, 0x47, 0x39, 0x36])


class CameraMode(IntEnum):
    SLOW_MOTION = 0x00
    VIDEO = 0x01
    TIMELAPSE = 0x02
    PHOTO = 0x05
    HYPERLAPSE = 0x0A
    LIVE_STREAMING = 0x1A
    UVC_LIVE_STREAMING = 0x23
    SUPER_NIGHT = 0x28
    SUBJECT_TRACKING = 0x34


class CameraStatusCode(IntEnum):
    SCREEN_OFF = 0x00
    LIVE_VIEW = 0x01
    PLAYBACK = 0x02
    RECORDING = 0x03
    PRE_RECORDING = 0x05


RESOLUTIONS = {10: "1080P", 16: "4K 16:9", 45: "2.7K 16:9", 66: "1080P 9:16", 67: "2.7K 9:16",
               95: "2.7K 4:3", 103: "4K 4:3", 109: "4K 9:16"}
FPS = {1: 24, 2: 25, 3: 30, 4: 48, 5: 50, 6: 60, 10: 100, 7: 120, 19: 200, 8: 240}
EIS = {0: "Off", 1: "RS", 2: "HS", 3: "RS+", 4: "HB"}
TEMP = {0: "normal", 1: "warning", 2: "high (cannot record)", 3: "overheat (shutting down)"}

# Command return codes. 0/1/2/0xFF are documented; others were observed on real cameras.
RET_CODES = {
    0x00: "success",
    0x01: "command parse error",
    0x02: "command execution failed",
    0xD6: "no SD card (observed on OA5 Pro, record start without SD card)",
    0xDF: "busy (observed on OA5 Pro, stop sent ~30 ms after recording started)",
    0xFF: "undefined error",
}


def describe_ret_code(code: int) -> str:
    return f"camera returned code {code} (0x{code:02X}): {RET_CODES.get(code, 'unknown')}"

KEY_RECORD = 0x01
KEY_QS = 0x02
KEY_SNAPSHOT = 0x03

POWER_NORMAL = 0
POWER_SLEEP = 3


# --- Connection (0019) -------------------------------------------------------

_CONN_REQ = struct.Struct("<IB16sIBBH4s")  # 33 bytes
_CONN_RSP = struct.Struct("<IB4s")         # 9 bytes


@dataclass
class ConnectionRequest:
    device_id: int
    mac: bytes
    fw_version: int = 0
    verify_mode: int = 0   # 0: camera decides, 1: force confirm popup, 2: result (camera->remote)
    verify_data: int = 0
    conidx: int = 0

    def encode(self) -> bytes:
        return _CONN_REQ.pack(self.device_id, len(self.mac), self.mac.ljust(16, b"\x00"),
                              self.fw_version, self.conidx, self.verify_mode,
                              self.verify_data, b"\x00" * 4)

    @classmethod
    def decode(cls, payload: bytes) -> "ConnectionRequest":
        dev, mlen, mac, fw, conidx, vmode, vdata, _ = _CONN_REQ.unpack_from(payload.ljust(_CONN_REQ.size, b"\x00"))
        return cls(dev, mac[:mlen], fw, vmode, vdata, conidx)


@dataclass
class ConnectionResponse:
    device_id: int
    ret_code: int
    camera_number: int = 0

    def encode(self) -> bytes:
        return _CONN_RSP.pack(self.device_id, self.ret_code, struct.pack("<I", self.camera_number))

    @classmethod
    def decode(cls, payload: bytes) -> "ConnectionResponse":
        dev, ret, res = _CONN_RSP.unpack_from(payload.ljust(_CONN_RSP.size, b"\x00"))
        return cls(dev, ret, struct.unpack("<I", res)[0])


# --- Simple commands -----------------------------------------------------------

def record_control(start: bool) -> bytes:
    return struct.pack("<IB4s", RECORD_CTRL_DEVICE_ID, 0 if start else 1, b"\x00" * 4)


def mode_switch(mode: int) -> bytes:
    return struct.pack("<IB4s", MODE_SWITCH_DEVICE_ID, mode, MODE_SWITCH_RESERVED)


def status_subscribe(push_mode: int = 3, push_freq: int = 20) -> bytes:
    """push_mode 3 = periodic + push on change; push_freq is fixed to 20 (2 Hz)."""
    return struct.pack("<BB4s", push_mode, push_freq, b"\x00" * 4)


def key_report(key_code: int, mode: int = 1, key_value: int = 0) -> bytes:
    return struct.pack("<BBH", key_code, mode, key_value)


def power_mode(mode: int) -> bytes:
    return struct.pack("<B", mode)


def ret_code(payload: bytes) -> int | None:
    return payload[0] if payload else None


@dataclass
class VersionInfo:
    ack_result: int
    product_id: str
    sdk_version: str

    @classmethod
    def decode(cls, payload: bytes) -> "VersionInfo":
        p = payload.ljust(18, b"\x00")
        ack = struct.unpack_from("<H", p)[0]
        pid = p[2:18].split(b"\x00")[0].decode("ascii", "replace")
        rest = p[18:].replace(b"\x00", b" ").decode("ascii", "replace").strip()
        return cls(ack, pid, rest)


# --- Status push (1D02 / 1D06) ------------------------------------------------

_STATUS = struct.Struct("<BBBBBHBBHHHIIIBBBBIHB")  # 38 bytes


@dataclass
class CameraStatus:
    camera_mode: int
    camera_status: int
    video_resolution: int
    fps_idx: int
    eis_mode: int
    record_time: int          # seconds
    fov_type: int
    photo_ratio: int
    real_time_countdown: int
    timelapse_interval: int
    timelapse_duration: int
    remain_capacity_mb: int
    remain_photo_num: int
    remain_time_s: int
    user_mode: int
    power_mode: int
    camera_mode_next_flag: int
    temp_over: int
    photo_countdown_ms: int
    loop_record_s: int
    battery: int

    @classmethod
    def decode(cls, payload: bytes) -> "CameraStatus":
        return cls(*_STATUS.unpack_from(payload.ljust(_STATUS.size, b"\x00")))

    def encode(self) -> bytes:
        return _STATUS.pack(*asdict(self).values())

    @property
    def is_recording(self) -> bool:
        return self.camera_status in (CameraStatusCode.RECORDING, CameraStatusCode.PRE_RECORDING)

    def summary(self) -> dict:
        try:
            mode_name = CameraMode(self.camera_mode).name.lower()
        except ValueError:
            mode_name = f"0x{self.camera_mode:02X}"
        try:
            status_name = CameraStatusCode(self.camera_status).name.lower()
        except ValueError:
            status_name = f"0x{self.camera_status:02X}"
        return {
            "mode": mode_name,
            "mode_code": self.camera_mode,
            "state": status_name,
            "recording": self.is_recording,
            "record_time_s": self.record_time,
            "resolution": RESOLUTIONS.get(self.video_resolution, str(self.video_resolution)),
            "fps": FPS.get(self.fps_idx, self.fps_idx),
            "eis": EIS.get(self.eis_mode, str(self.eis_mode)),
            "fov_code": self.fov_type,   # no published name table
            "battery": self.battery,
            "sd_remain_mb": self.remain_capacity_mb,
            "sd_remain_time_s": self.remain_time_s,
            "user_mode": self.user_mode if self.user_mode <= 5 else 0,
            "sleeping": self.power_mode == POWER_SLEEP,
            "temperature": TEMP.get(self.temp_over, str(self.temp_over)),
            "temp_code": self.temp_over,
        }


@dataclass
class NewCameraStatus:
    mode_name: str
    mode_param: str

    @classmethod
    def decode(cls, payload: bytes) -> "NewCameraStatus":
        p = payload.ljust(46, b"\x00")
        name = p[2: 2 + min(p[1], 21)].split(b"\x00")[0].decode("ascii", "replace")
        param = p[25: 25 + min(p[24], 21)].split(b"\x00")[0].decode("ascii", "replace")
        return cls(name, param)

    def encode(self) -> bytes:
        n, m = self.mode_name.encode()[:20], self.mode_param.encode()[:20]
        return bytes([1, len(n)]) + n.ljust(21, b"\x00") + bytes([2, len(m)]) + m.ljust(21, b"\x00")

"""DJI R SDK frame encode/decode.

| SOF(1)=0xAA | Ver/Len(2) | CmdType(1) | ENC(1) | RES(3) | SEQ(2) | CRC16(2) | DATA(n) | CRC32(4) |
DATA = CmdSet(1) | CmdID(1) | payload. Everything little-endian.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from .crc import crc16, crc32

SOF = 0xAA
HEADER_LEN = 12
TAIL_LEN = 4
MIN_FRAME_LEN = HEADER_LEN + TAIL_LEN
MAX_FRAME_LEN = 0x3FF  # 10-bit length field


class FrameError(ValueError):
    pass


@dataclass(frozen=True)
class Frame:
    cmd_type: int
    seq: int
    cmd_set: int
    cmd_id: int
    payload: bytes
    enc: int = 0
    version: int = 0

    @property
    def is_response(self) -> bool:
        """Bit 5 of CmdType: 0 = command frame, 1 = response (ack) frame."""
        return bool(self.cmd_type & 0x20)

    @property
    def key(self) -> tuple[int, int]:
        return (self.cmd_set, self.cmd_id)

    def __str__(self) -> str:
        kind = "ACK" if self.is_response else "CMD"
        return (f"{kind} {self.cmd_set:02X}{self.cmd_id:02X} seq={self.seq} "
                f"type=0x{self.cmd_type:02X} payload={self.payload.hex(' ')}")


def encode_frame(cmd_set: int, cmd_id: int, cmd_type: int, payload: bytes, seq: int) -> bytes:
    data = bytes([cmd_set, cmd_id]) + payload
    total = HEADER_LEN + len(data) + TAIL_LEN
    if total > MAX_FRAME_LEN:
        raise FrameError(f"frame too long: {total}")
    header = struct.pack("<BHBB3sH", SOF, total & 0x3FF, cmd_type, 0, b"\x00\x00\x00", seq & 0xFFFF)
    header += struct.pack("<H", crc16(header))
    body = header + data
    return body + struct.pack("<I", crc32(body))


def decode_frame(raw: bytes) -> Frame:
    if len(raw) < MIN_FRAME_LEN:
        raise FrameError(f"frame too short: {len(raw)}")
    if raw[0] != SOF:
        raise FrameError(f"bad SOF 0x{raw[0]:02X}")
    ver_len = raw[1] | (raw[2] << 8)
    length = ver_len & 0x3FF
    if length != len(raw):
        raise FrameError(f"length mismatch: header={length} actual={len(raw)}")
    (rx16,) = struct.unpack_from("<H", raw, 10)
    if rx16 != crc16(raw[:10]):
        raise FrameError("CRC16 mismatch")
    (rx32,) = struct.unpack_from("<I", raw, length - 4)
    if rx32 != crc32(raw[: length - 4]):
        raise FrameError("CRC32 mismatch")
    data = raw[HEADER_LEN: length - TAIL_LEN]
    if len(data) < 2:
        raise FrameError("empty DATA segment")
    (seq,) = struct.unpack_from("<H", raw, 8)
    return Frame(cmd_type=raw[3], seq=seq, cmd_set=data[0], cmd_id=data[1],
                 payload=bytes(data[2:]), enc=raw[4], version=ver_len >> 10)


class FrameAssembler:
    """Turns BLE notifications into frames.

    Normally one notification carries one whole frame, but a frame may be split
    when the negotiated MTU is small. Notifications that do not start with 0xAA
    (e.g. the 0x55 frames the OA5 Pro emits) are ignored when no frame is pending.
    """

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[Frame]:
        if not self._buf:
            if not chunk or chunk[0] != SOF:
                return []
        self._buf += chunk
        frames: list[Frame] = []
        while self._buf:
            if self._buf[0] != SOF:
                # Lost sync: drop up to the next SOF candidate.
                nxt = self._buf.find(bytes([SOF]), 1)
                if nxt < 0:
                    self._buf.clear()
                    break
                del self._buf[:nxt]
                continue
            if len(self._buf) < 3:
                break
            length = (self._buf[1] | (self._buf[2] << 8)) & 0x3FF
            if length < MIN_FRAME_LEN:
                del self._buf[:1]
                continue
            if len(self._buf) < length:
                break
            raw = bytes(self._buf[:length])
            try:
                frames.append(decode_frame(raw))
                del self._buf[:length]
            except FrameError:
                del self._buf[:1]
        return frames

    def reset(self) -> None:
        self._buf.clear()

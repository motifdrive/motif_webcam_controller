"""CRC routines used by the DJI R SDK frame.

Ported from Osmo-GPS-Controller-Demo utils/crc:
  * CRC-16: reflected poly 0x8005 (table 0xA001), init 0x3AA3, no final XOR
  * CRC-32: reflected poly 0x04C11DB7 (table 0xEDB88320), init 0x3AA3, no final XOR
"""

CRC_INIT = 0x3AA3


def _make_table(poly: int) -> list[int]:
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ poly if c & 1 else c >> 1
        table.append(c)
    return table


_CRC16_TABLE = _make_table(0xA001)
_CRC32_TABLE = _make_table(0xEDB88320)


def crc16(data: bytes, init: int = CRC_INIT) -> int:
    crc = init
    for b in data:
        crc = (_CRC16_TABLE[(crc ^ b) & 0xFF] ^ (crc >> 8)) & 0xFFFF
    return crc


def crc32(data: bytes, init: int = CRC_INIT) -> int:
    crc = init
    for b in data:
        crc = (_CRC32_TABLE[(crc ^ b) & 0xFF] ^ (crc >> 8)) & 0xFFFFFFFF
    return crc

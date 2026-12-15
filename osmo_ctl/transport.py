"""Byte transport to one camera. BleakTransport talks BLE via BlueZ."""

from __future__ import annotations

import logging
from typing import Callable, Protocol

log = logging.getLogger(__name__)

SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000fff4-0000-1000-8000-00805f9b34fb"  # camera -> controller
WRITE_UUID = "0000fff5-0000-1000-8000-00805f9b34fb"   # controller -> camera

NotifyHandler = Callable[[bytes], None]
DisconnectHandler = Callable[[], None]


class TransportError(RuntimeError):
    pass


class Transport(Protocol):
    address: str

    @property
    def is_connected(self) -> bool: ...

    def set_handlers(self, on_notify: NotifyHandler, on_disconnect: DisconnectHandler) -> None: ...

    async def connect(self, timeout: float) -> None: ...

    async def disconnect(self) -> None: ...

    async def write(self, data: bytes, response: bool) -> None: ...


class BleakTransport:
    def __init__(self, address: str, adapter: str | None = None) -> None:
        self.address = address
        self.adapter = adapter
        self._client = None
        self._on_notify: NotifyHandler = lambda _d: None
        self._on_disconnect: DisconnectHandler = lambda: None

    @property
    def is_connected(self) -> bool:
        return bool(self._client and self._client.is_connected)

    def set_handlers(self, on_notify: NotifyHandler, on_disconnect: DisconnectHandler) -> None:
        self._on_notify = on_notify
        self._on_disconnect = on_disconnect

    async def connect(self, timeout: float) -> None:
        from bleak import BleakClient
        from bleak.exc import BleakError

        bluez = {"adapter": self.adapter} if self.adapter else {}
        client = BleakClient(self.address, disconnected_callback=lambda _c: self._on_disconnect(),
                             timeout=timeout, bluez=bluez)
        try:
            await client.connect()
            log.info("[%s] BLE connected, MTU=%s", self.address, client.mtu_size)
            await client.start_notify(NOTIFY_UUID, lambda _ch, data: self._on_notify(bytes(data)))
        except (BleakError, TimeoutError, OSError) as e:
            try:
                await client.disconnect()
            except Exception:
                pass
            raise TransportError(f"BLE connect failed: {e}") from e
        self._client = client

    async def disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.disconnect()
            except Exception as e:  # already gone
                log.debug("[%s] disconnect: %s", self.address, e)

    async def write(self, data: bytes, response: bool) -> None:
        if not self.is_connected:
            raise TransportError("not connected")
        from bleak.exc import BleakError
        try:
            await self._client.write_gatt_char(WRITE_UUID, data, response=response)
        except (BleakError, OSError) as e:
            raise TransportError(f"write failed: {e}") from e


def is_dji_camera_adv(manufacturer_data: dict[int, bytes]) -> bool:
    """Same check as ble.c bsp_link_is_dji_camera_adv: raw manufacturer bytes
    [0]=0xAA, [1]=0x08, [4]=0xFA. bleak splits the first two bytes off as the
    company id (0x08AA)."""
    data = manufacturer_data.get(0x08AA)
    return data is not None and len(data) >= 3 and data[2] == 0xFA


async def scan(timeout: float = 5.0, adapter: str | None = None) -> list[dict]:
    from bleak import BleakScanner

    bluez = {"adapter": adapter} if adapter else {}
    found = await BleakScanner.discover(timeout=timeout, return_adv=True, bluez=bluez)
    result = []
    for dev, adv in found.values():
        if is_dji_camera_adv(adv.manufacturer_data):
            result.append({"address": dev.address, "name": adv.local_name or dev.name or "",
                           "rssi": adv.rssi})
    result.sort(key=lambda d: d["rssi"], reverse=True)
    return result

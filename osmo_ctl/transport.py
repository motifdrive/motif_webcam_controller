"""Byte transport to one camera. BleakTransport talks BLE via BlueZ."""

from __future__ import annotations

import asyncio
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

    async def wake(self, duration: float, stop: "asyncio.Event") -> None:
        """Send the wake-up signal for a sleeping camera (until `stop` or `duration`)."""


_wakers: dict = {}


def _waker(adapter: str | None):
    from .wakeup import BlueZWaker
    key = adapter or "hci0"
    if key not in _wakers:
        _wakers[key] = BlueZWaker(key)
    return _wakers[key]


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

    async def connect(self, timeout: float, retries: int = 3) -> None:
        from bleak.exc import BleakError

        if self._client is None:
            await release_stale_connection(self.address, self.adapter)
        for attempt in range(retries + 1):
            try:
                await self._connect_once(timeout)
                return
            except (BleakError, TimeoutError, OSError) as e:
                # BlueZ refuses a scan/connect while the previous one is still being torn
                # down ("org.bluez.Error.InProgress"): give it a moment and retry.
                if "InProgress" in str(e) and attempt < retries:
                    log.info("[%s] BlueZ busy (%s), retrying", self.address, e)
                    await asyncio.sleep(1.0 + attempt)
                    continue
                raise TransportError(self._describe(e)) from e

    def _describe(self, e: Exception) -> str:
        from bleak.exc import BleakDeviceNotFoundError
        if isinstance(e, BleakDeviceNotFoundError):
            return ("camera not found by BLE scan (powered off, asleep over 30 min, "
                    "connected to another device such as the Mimo app, or out of range?)")
        if "InProgress" in str(e):
            return f"BlueZ busy: {e} (another program using Bluetooth? try: sudo systemctl restart bluetooth)"
        return f"BLE connect failed: {e}"

    async def _connect_once(self, timeout: float) -> None:
        from bleak import BleakClient

        bluez = {"adapter": self.adapter} if self.adapter else {}
        client = BleakClient(self.address, disconnected_callback=lambda _c: self._on_disconnect(),
                             timeout=timeout, bluez=bluez)
        try:
            await client.connect()
            log.info("[%s] BLE connected, MTU=%s", self.address, client.mtu_size)
            await client.start_notify(NOTIFY_UUID, lambda _ch, data: self._on_notify(bytes(data)))
        except BaseException:
            try:
                await client.disconnect()
            except Exception:
                pass
            raise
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

    async def wake(self, duration: float, stop: asyncio.Event) -> None:
        await _waker(self.adapter).wake(self.address, duration, stop)


def _device_path(address: str, adapter: str | None) -> str:
    return f"/org/bluez/{adapter or 'hci0'}/dev_{address.upper().replace(':', '_')}"


async def release_stale_connection(address: str, adapter: str | None = None) -> bool:
    """Disconnect a camera that BlueZ still reports as connected although we hold no
    client for it (e.g. the app was killed mid-connect, or BlueZ reconnected by itself).
    A connected camera stops advertising, so the scan before connect would never find it.
    Returns True if a stale connection was released. Never raises."""
    try:
        from dbus_fast import BusType, Message, MessageType
        from dbus_fast.aio import MessageBus
    except ImportError:
        return False
    path = _device_path(address, adapter)
    bus = None
    try:
        bus = await asyncio.wait_for(MessageBus(bus_type=BusType.SYSTEM).connect(), 3.0)
        reply = await asyncio.wait_for(bus.call(Message(
            destination="org.bluez", path=path, interface="org.freedesktop.DBus.Properties",
            member="Get", signature="ss", body=["org.bluez.Device1", "Connected"])), 3.0)
        if reply.message_type != MessageType.METHOD_RETURN or not reply.body[0].value:
            return False  # unknown to BlueZ, or not connected
        log.warning("[%s] BlueZ still holds a connection to this camera; releasing it", address)
        reply = await asyncio.wait_for(bus.call(Message(
            destination="org.bluez", path=path, interface="org.bluez.Device1",
            member="Disconnect")), 10.0)
        if reply.message_type != MessageType.METHOD_RETURN:
            log.warning("[%s] releasing stale connection failed: %s", address, reply.body)
            return False
        await asyncio.sleep(1.0)  # let the camera start advertising again
        return True
    except Exception as e:
        log.debug("[%s] stale connection check skipped: %s", address, e)
        return False
    finally:
        if bus is not None:
            bus.disconnect()


async def connected_cameras(adapter: str | None = None) -> list[dict]:
    """DJI cameras BlueZ currently reports as connected (they do not show up in a scan)."""
    try:
        from dbus_fast import BusType, Message, MessageType
        from dbus_fast.aio import MessageBus
    except ImportError:
        return []
    prefix = f"/org/bluez/{adapter or 'hci0'}/"
    bus = None
    try:
        bus = await asyncio.wait_for(MessageBus(bus_type=BusType.SYSTEM).connect(), 3.0)
        reply = await asyncio.wait_for(bus.call(Message(
            destination="org.bluez", path="/", interface="org.freedesktop.DBus.ObjectManager",
            member="GetManagedObjects")), 3.0)
        if reply.message_type != MessageType.METHOD_RETURN:
            return []
        result = []
        for path, ifaces in reply.body[0].items():
            dev = ifaces.get("org.bluez.Device1")
            if not path.startswith(prefix) or not dev:
                continue
            get = lambda k, d=None: dev[k].value if k in dev else d  # noqa: E731
            mfr = {k: bytes(getattr(v, "value", v)) for k, v in get("ManufacturerData", {}).items()}
            name = get("Name") or get("Alias") or ""
            if get("Connected") and (is_dji_camera_adv(mfr) or name.startswith("Osmo")):
                result.append({"address": get("Address"), "name": name})
        return result
    except Exception as e:
        log.debug("connected camera query failed: %s", e)
        return []
    finally:
        if bus is not None:
            bus.disconnect()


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

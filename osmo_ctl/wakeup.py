"""Wake sleeping cameras with the DJI wake-up BLE advertisement (BlueZ over D-Bus).

Advertisement payload (from the DJI demo, ble.c ble_start_advertising):
    len=10, type=0xFF, 'W','K','P', mac[5], mac[4], ..., mac[0]
i.e. manufacturer-specific data whose first two bytes ("WK") are read as the
company id 0x4B57 (little endian), followed by 'P' and the camera MAC reversed.

Note: no `from __future__ import annotations` here; dbus-fast reads the
D-Bus signatures from the annotations at runtime.
"""

import asyncio
import itertools
import logging

log = logging.getLogger(__name__)

WAKE_COMPANY_ID = 0x4B57  # b"WK" little endian


def wake_payload(camera_mac: str) -> bytes:
    """Manufacturer data after the company id: b'P' + reversed MAC bytes."""
    mac = bytes(int(x, 16) for x in camera_mac.split(":"))
    if len(mac) != 6:
        raise ValueError(f"bad MAC {camera_mac!r}")
    return b"P" + mac[::-1]


def wake_adv_bytes(camera_mac: str) -> bytes:
    """The full AD structure as sent on air (for logs/tests)."""
    data = WAKE_COMPANY_ID.to_bytes(2, "little") + wake_payload(camera_mac)
    return bytes([len(data) + 1, 0xFF]) + data


class BlueZWaker:
    """Registers short-lived LE advertisements through org.bluez.LEAdvertisingManager1.

    Several cameras can be woken at the same time; each gets its own advertising
    instance (the Intel AX211 supports 12).
    """

    _counter = itertools.count(1)

    def __init__(self, adapter: str | None = None) -> None:
        self.adapter = adapter or "hci0"
        self._bus = None
        self._bus_lock = asyncio.Lock()

    async def _manager(self):
        from dbus_fast import BusType
        from dbus_fast.aio import MessageBus

        async with self._bus_lock:
            if self._bus is None or not self._bus.connected:
                self._bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        path = f"/org/bluez/{self.adapter}"
        intro = await self._bus.introspect("org.bluez", path)
        obj = self._bus.get_proxy_object("org.bluez", path, intro)
        return obj.get_interface("org.bluez.LEAdvertisingManager1")

    async def wake(self, camera_mac: str, duration: float, stop: asyncio.Event | None = None) -> None:
        """Advertise the wake-up packet for `duration` seconds or until `stop` is set."""
        from dbus_fast.service import PropertyAccess, ServiceInterface, dbus_property, method
        from dbus_fast import Variant

        payload = wake_payload(camera_mac)

        class Advertisement(ServiceInterface):
            def __init__(self):
                super().__init__("org.bluez.LEAdvertisement1")

            @method()
            def Release(self):  # noqa: N802 (D-Bus API)
                pass

            @dbus_property(access=PropertyAccess.READ)
            def Type(self) -> "s":  # noqa: N802,F821
                return "peripheral"  # connectable undirected (ADV_IND), as in the DJI demo

            @dbus_property(access=PropertyAccess.READ)
            def ManufacturerData(self) -> "a{qv}":  # noqa: N802,F722
                return {WAKE_COMPANY_ID: Variant("ay", payload)}

            # 20-40 ms like the demo. bluetoothd honours these only with
            # "Experimental = true" in /etc/bluetooth/main.conf; otherwise the
            # kernel default (~1.28 s) is used and sleeping cameras may miss it
            # (scripts/bt_enable_experimental.sh, checked by `osmo-ctl doctor`).
            @dbus_property(access=PropertyAccess.READ)
            def MinInterval(self) -> "u":  # noqa: N802,F821
                return 20

            @dbus_property(access=PropertyAccess.READ)
            def MaxInterval(self) -> "u":  # noqa: N802,F821
                return 40

        mgr = await self._manager()
        path = f"/org/osmo_ctl/wake{next(self._counter)}"
        adv = Advertisement()
        self._bus.export(path, adv)
        try:
            await mgr.call_register_advertisement(path, {})
            log.info("wake-up advertising for %s: %s", camera_mac, wake_adv_bytes(camera_mac).hex(" "))
            try:
                if stop is None:
                    await asyncio.sleep(duration)
                else:
                    await asyncio.wait_for(stop.wait(), duration)
            except asyncio.TimeoutError:
                pass
            finally:
                try:
                    await mgr.call_unregister_advertisement(path)
                except Exception as e:  # already released by bluetoothd
                    log.debug("unregister advertisement: %s", e)
        finally:
            self._bus.unexport(path, adv)

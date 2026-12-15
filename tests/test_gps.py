import asyncio
import csv
import struct
from datetime import datetime, timezone

import pytest

from osmo_ctl.config import Config, simulated_cameras
from osmo_ctl.gps import GpsConfig, GpsFix, NmeaParser, encode_gps_push
from osmo_ctl.manager import CameraManager


def nmea(body: str) -> str:
    cs = 0
    for ch in body:
        cs ^= ord(ch)
    return f"${body}*{cs:02X}"


def rmc(t: str, date: str = "300926", knots: float = 21.946, course: float = 90.0) -> str:
    return nmea(f"GPRMC,{t},A,3730.70211652,N,12704.87122077,E,{knots},{course},{date},9.0,W,R,S")


def gga(t: str, alt: float = 16.2769, quality: int = 4, sats: int = 21) -> str:
    return nmea(f"GPGGA,{t},3730.70211652,N,12704.87122077,E,{quality},{sats},1.0,{alt},M,23.0888,M,1.0,1001")


def test_parse_rmc_gga_pair():
    p = NmeaParser()
    assert p.feed(gga("042421.95")) is None           # GGA without its RMC
    assert p.feed(nmea("GNTHS,182.5337,A")) is None   # other sentences are ignored
    assert p.feed(rmc("042422.00")) is None
    fix = p.feed(gga("042422.00"))
    assert fix is not None
    assert fix.time == datetime(2026, 9, 30, 4, 24, 22, tzinfo=timezone.utc)
    assert fix.lat == pytest.approx(37 + 30.70211652 / 60)
    assert fix.lon == pytest.approx(127 + 4.87122077 / 60)
    assert fix.quality == 4 and fix.satellites == 21 and fix.alt == pytest.approx(16.2769)
    assert fix.speed_e == pytest.approx(21.946 * 0.514444)    # course 90 = east
    assert abs(fix.speed_n) < 1e-6


def test_bad_checksum_and_invalid_fix_are_dropped():
    p = NmeaParser()
    bad = rmc("042422.00")[:-2] + "00"
    assert p.feed(bad) is None and p.feed(gga("042422.00")) is None
    p.feed(rmc("042422.10"))
    assert p.feed(gga("042422.10", quality=0)) is None        # no fix


def test_south_west_and_descent():
    p = NmeaParser()
    p.feed(nmea("GNRMC,120000.00,A,3000.0,S,05000.0,W,0,0,010126,,,A"))
    fix = p.feed(nmea("GNGGA,120000.00,3000.0,S,05000.0,W,1,8,1.0,100.0,M,0,M,,"))
    assert fix.lat == -30.0 and fix.lon == -50.0
    p.feed(nmea("GNRMC,120001.00,A,3000.0,S,05000.0,W,0,0,010126,,,A"))
    fix = p.feed(nmea("GNGGA,120001.00,3000.0,S,05000.0,W,1,8,1.0,99.0,M,0,M,,"))
    assert fix.speed_down == pytest.approx(1.0)              # 1 m down in 1 s


def test_encode_matches_demo_layout():
    t = datetime(2026, 9, 30, 4, 24, 22, 500000, tzinfo=timezone.utc)
    fix = GpsFix(time=datetime(2020, 1, 1, tzinfo=timezone.utc),   # RTK time is not sent
                 lat=37.5117, lon=127.0812, alt=16.2769, speed_n=1.5, speed_e=-2.0, speed_down=0.25,
                 satellites=21, quality=4, hdop=1.0)
    data = encode_gps_push(t, fix)
    assert len(data) == 48
    v = struct.unpack("<iiiiifffIIII", data)
    assert v[0] == 20260930
    assert v[1] == 122422                       # (4 + 8) h, like the demo
    assert v[2] == int(127.0812 * 1e7) and v[3] == int(37.5117 * 1e7)
    assert v[4] == 16276                        # mm
    assert v[5:8] == pytest.approx((150.0, -200.0, 25.0))
    assert v[8:] == (1000, 1000, 10, 21)
    # Late UTC hours are not wrapped (demo behaviour): 20 h -> 28.
    assert struct.unpack_from("<ii", encode_gps_push(t.replace(hour=20), fix)) == (20260930, 282422)


def test_encode_without_position():
    t = datetime(2026, 12, 15, 5, 55, 53, tzinfo=timezone.utc)
    v = struct.unpack("<iiiiifffIIII", encode_gps_push(t, None))
    assert v[:2] == (20261215, 135553)
    assert v[2:8] == (0, 0, 0, 0.0, 0.0, 0.0)
    assert v[11] > 0        # satellites 0 makes the camera drop the time as well


def _write_log(path, n=30, valid=True):
    lines = []
    for i in range(n):                       # 20 Hz
        t = f"0424{22 + i // 20:02d}.{(i % 20) * 5:02d}"
        if valid:
            lines += [rmc(t), gga(t), nmea("GNTHS,182.5,A")]
        else:
            lines += [nmea(f"GNRMC,{t},V,,,,,,,151226,0.0,E,N,V"), nmea(f"GNGGA,{t},,,,,0,00,9999.0,,,,,,")]
    path.write_text("\n".join(lines) + "\n")


async def _run_service(tmp_path, log, seconds=1.6, **gps_kw):
    import time as _time
    cfg = Config(log_dir=tmp_path / "logs")
    cfg.cameras = simulated_cameras(2)
    cfg.gps = GpsConfig(enabled=True, source="file", path=log, rate_hz=5, **gps_kw)
    m = CameraManager(cfg)
    await m.connect()
    m.gps.start()
    await asyncio.sleep(seconds)
    snap = m.snapshot()["gps"]
    pushes = {c.id: list(c.transport.gps_pushes) for c in m.cameras.values()}
    await m.shutdown()
    rows = list(csv.DictReader(next((tmp_path / "logs").glob("gps_push_*.csv")).open()))
    return snap, pushes, rows, _time


async def test_pushes_system_time_and_position(tmp_path):
    log = tmp_path / "rtk.txt"
    _write_log(log, n=200)
    snap, pushes, rows, _time = await _run_service(tmp_path, log)
    assert snap["fix"]["quality_name"] == "RTK Fixed"
    for payloads in pushes.values():
        assert 5 <= len(payloads) <= 9, len(payloads)             # 5 Hz
        ymd, hms, lon, lat = struct.unpack_from("<iiii", payloads[-1])
        assert ymd != 20260930                                    # system time, not the RTK time
        assert lat == int((37 + 30.70211652 / 60) * 1e7)
    # Pushes go out on the 0.2 s grid of the system clock (one right after each second).
    fracs = [float(r["pc_time"]) % 0.2 for r in rows]
    assert all(f < 0.05 for f in fracs), fracs
    assert all(r["has_position"] == "1" for r in rows)


async def test_no_fix_sends_time_only(tmp_path):
    log = tmp_path / "rtk.txt"
    _write_log(log, n=200, valid=False)
    snap, pushes, rows, _ = await _run_service(tmp_path, log)
    assert snap["receiving"] and snap["fix"] is None and snap["quality"] == 0
    for payloads in pushes.values():
        assert payloads
        v = struct.unpack("<iiiiifffIIII", payloads[-1])
        assert v[2:5] == (0, 0, 0) and v[11] > 0                  # position left empty, satellites > 0
    assert all(r["has_position"] == "0" for r in rows)


async def test_stale_fix_is_not_sent(tmp_path):
    log = tmp_path / "rtk.txt"
    _write_log(log, n=4)                                          # 0.2 s of fixes, then nothing
    snap, pushes, rows, _ = await _run_service(tmp_path, log, seconds=2.0, loop=False, fix_timeout=0.5)
    assert rows[0]["has_position"] == "1" and rows[-1]["has_position"] == "0"


async def test_early_wakeup_does_not_double_push(tmp_path, monkeypatch):
    """asyncio sleeps on the monotonic clock; on WSL2 it wakes a few ms before the
    system-clock slot. That must not produce a second push for the same slot."""
    import time
    from osmo_ctl import gps as gps_mod
    from osmo_ctl.gps import GpsService

    real_sleep = asyncio.sleep

    async def early_sleep(d):
        await real_sleep(max(0.0, d - 0.006))

    monkeypatch.setattr(gps_mod.asyncio, "sleep", early_sleep)

    class M:
        record_busy = False
        cameras = {}

    svc = GpsService(GpsConfig(enabled=True, rate_hz=5, log_pushes=False), M(), tmp_path)
    times = []

    async def push():
        times.append(time.time())

    svc._push = push
    task = asyncio.ensure_future(svc._push_loop())
    await real_sleep(2.05)
    task.cancel()
    slots = [round(t * 5) for t in times]
    assert len(slots) == len(set(slots)) >= 9
    assert all(t % 0.2 < 0.05 for t in times)  # never before the slot boundary


async def test_probe_sends_one_variant_per_camera(tmp_path):
    from osmo_ctl.gps import PROBE_SATELLITES

    log = tmp_path / "rtk.txt"
    _write_log(log, n=200)          # a real fix is available but probe overrides it
    snap, pushes, rows, _ = await _run_service(tmp_path, log, probe=["sats", "pos"])
    assert snap["probe"] == {"sim1": "sats", "sim2": "pos"}
    got = {cid: struct.unpack("<iiiiifffIIII", p[-1]) for cid, p in pushes.items()}
    # fields: ymd, hms, lon, lat, alt, vn, ve, vd, vacc, hacc, sacc, sats
    assert got["sim1"][2:5] == (0, 0, 0) and got["sim1"][11] == PROBE_SATELLITES
    assert got["sim2"][2:5] == (1270000000, 370000000, 10000) and got["sim2"][11] == 0
    assert got["sim1"][:2] == got["sim2"][:2]          # same system time to both
    assert rows[0]["probe"] == "sim1=sats sim2=pos"

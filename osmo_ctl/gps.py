"""GPS/RTK input (NMEA 0183) and the camera's GPS data push (CmdSet 0x00, CmdID 0x17).

What is sent:
- Time: always the PC system time (the time base for syncing the recordings and
  for every log), not the GPS time. Pushes are aligned to whole seconds of the
  system clock, so the video frame where the stored second changes marks a
  known system time.
- Position: the latest RTK fix while it is valid and fresh; otherwise the
  position fields are left empty (0) and only the time is sent.

Encoding follows DJI's Osmo-GPS-Controller-Demo (logic/gps_logic.c
gps_push_data): hour + 8 (no wrap, date unchanged), the demo's accuracy
constants, sent without asking for a response. A fix is built from an RMC + GGA
pair with the same time.

Sources: a serial port (pyserial, `pip install pyserial`) or a recorded NMEA
log replayed at its original pace (for tests).
"""

from __future__ import annotations

import asyncio
import csv
import logging
import math
import struct
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, AsyncIterator

if TYPE_CHECKING:
    from .manager import CameraManager

log = logging.getLogger(__name__)

KNOT_MS = 0.514444
# Constants of the DJI demo (no accuracy in RMC/GGA).
VERTICAL_ACCURACY_MM = 1000
HORIZONTAL_ACCURACY_MM = 1000
SPEED_ACCURACY_CMS = 10
TIME_ONLY_SATELLITES = 10     # see encode_gps_push: must be > 0 or the camera drops the time
QUALITY_NAMES = {0: "No fix", 1: "GPS", 2: "DGPS", 3: "PPS", 4: "RTK Fixed", 5: "RTK Float",
                 6: "추측항법", 7: "Manual", 8: "Simulation"}


@dataclass
class GpsFix:
    time: datetime          # UTC
    lat: float              # degrees, south negative
    lon: float              # degrees, west negative
    alt: float              # m above mean sea level (GGA)
    speed_n: float          # m/s
    speed_e: float          # m/s
    speed_down: float       # m/s, positive = descending
    satellites: int
    quality: int            # GGA fix quality (4 = RTK fixed)
    hdop: float

    @property
    def quality_name(self) -> str:
        return QUALITY_NAMES.get(self.quality, str(self.quality))


def encode_gps_push(t: datetime, fix: GpsFix | None = None) -> bytes:
    """48-byte DATA segment of the GPS push, packed little-endian like the demo's struct.

    t: the time to send (UTC; the PC system time). fix: position to include, or
    None to leave the position fields empty."""
    year_month_day = t.year * 10000 + t.month * 100 + t.day
    hour_minute_second = (t.hour + 8) * 10000 + t.minute * 100 + t.second
    if fix is None:
        # The camera drops a push whose satellite count is 0 (time included), but
        # stores the time of one with position 0 and satellites > 0, leaving lat/lon
        # out of the video metadata (verified on Osmo Action 5 Pro, 2026-12-15).
        pos = (0, 0, 0, 0.0, 0.0, 0.0)
        sats = TIME_ONLY_SATELLITES
    else:
        pos = (int(fix.lon * 1e7), int(fix.lat * 1e7), int(fix.alt * 1000),
               fix.speed_n * 100, fix.speed_e * 100, fix.speed_down * 100)
        sats = fix.satellites
    return struct.pack("<iiiiifffIIII", year_month_day, hour_minute_second, *pos,
                       VERTICAL_ACCURACY_MM, HORIZONTAL_ACCURACY_MM, SPEED_ACCURACY_CMS, sats)


# ------------------------------------------------------------------ probe (test mode)
# Which field makes the camera drop a time-only push? Each camera gets one variant
# so a single recording answers it. Values are deliberately odd so they cannot be
# mistaken for a real position in the video metadata.
PROBE_SATELLITES = 10
PROBE_POSITION = (37.0, 127.0, 10.0)   # lat, lon, alt (m): a fixed fake point
PROBE_VARIANTS = {
    "none": "position 0, satellites 0 (dropped by the camera)",
    "sats": f"position 0, satellites {PROBE_SATELLITES} (= normal time-only push)",
    "pos": "fake position 37.0/127.0, satellites 0",
    "full": f"fake position 37.0/127.0, satellites {PROBE_SATELLITES}",
}


def encode_probe(t: datetime, variant: str) -> bytes:
    if variant not in PROBE_VARIANTS:
        raise ValueError(f"unknown probe variant {variant!r} (use {', '.join(PROBE_VARIANTS)})")
    if variant == "none":   # position 0, satellites 0 (the camera drops it)
        return struct.pack("<iiiiifffIIII", *struct.unpack("<iiiiifffIIII", encode_gps_push(t, None))[:11], 0)
    lat, lon, alt = PROBE_POSITION if variant in ("pos", "full") else (0.0, 0.0, 0.0)
    sats = PROBE_SATELLITES if variant in ("sats", "full") else 0
    fix = GpsFix(time=t, lat=lat, lon=lon, alt=alt, speed_n=0.0, speed_e=0.0,
                 speed_down=0.0, satellites=sats, quality=0, hdop=0.0)
    return encode_gps_push(t, fix)


# ------------------------------------------------------------------ NMEA
def _checksum_ok(line: str) -> bool:
    star = line.rfind("*")
    if not line.startswith("$") or star < 0:
        return False
    calc = 0
    for ch in line[1:star]:
        calc ^= ord(ch)
    try:
        return calc == int(line[star + 1:star + 3], 16)
    except ValueError:
        return False


def _degrees(value: str, hemi: str) -> float:
    v = float(value)
    deg = int(v / 100) + (v % 100) / 60.0
    return -deg if hemi in ("S", "W") else deg


def _hms(value: str) -> tuple[int, int, int, int]:
    sec = float(value[4:])
    return int(value[0:2]), int(value[2:4]), int(sec), int(round((sec % 1) * 1e6))


class NmeaParser:
    """Turns NMEA sentences into GpsFix objects (one per RMC+GGA pair with the same time)."""

    def __init__(self) -> None:
        self._rmc: dict | None = None
        self._gga: dict | None = None
        self._alt_hist: list[tuple[float, float]] = []   # (monotonic-ish seconds, alt)
        # Receiver status, also without a fix (for the UI / diagnostics)
        self.sentences = 0
        self.last_quality: int | None = None    # GGA fix quality of the last GGA
        self.last_sats: int | None = None

    def feed(self, line: str) -> GpsFix | None:
        line = line.strip()
        if not _checksum_ok(line):
            return None
        self.sentences += 1
        fields = line[1:line.rfind("*")].split(",")
        kind = fields[0][2:]
        try:
            if kind == "RMC":
                self._parse_rmc(fields)
            elif kind == "GGA":
                self._parse_gga(fields)
            else:
                return None
        except (ValueError, IndexError):
            return None
        return self._combine()

    def _parse_rmc(self, f: list[str]) -> None:
        if f[2] != "A" or not f[1] or not f[9]:
            self._rmc = None
            return
        knots = float(f[7] or 0)
        course = float(f[8] or 0)
        d = f[9]
        self._rmc = {"time": f[1], "date": (2000 + int(d[4:6]), int(d[2:4]), int(d[0:2])),
                     "speed": knots * KNOT_MS, "course": course}

    def _parse_gga(self, f: list[str]) -> None:
        quality = int(f[6] or 0)
        self.last_quality, self.last_sats = quality, int(f[7] or 0)
        if quality == 0 or not f[1]:
            self._gga = None
            return
        self._gga = {"time": f[1], "lat": _degrees(f[2], f[3]), "lon": _degrees(f[4], f[5]),
                     "quality": quality, "sats": int(f[7] or 0), "hdop": float(f[8] or 0),
                     "alt": float(f[9] or 0)}

    def _combine(self) -> GpsFix | None:
        rmc, gga = self._rmc, self._gga
        if not rmc or not gga or rmc["time"] != gga["time"]:
            return None
        self._rmc = self._gga = None
        h, m, s, us = _hms(gga["time"])
        y, mo, d = rmc["date"]
        t = datetime(y, mo, d, h, m, s, us, tzinfo=timezone.utc)
        speed, course = rmc["speed"], math.radians(rmc["course"])
        return GpsFix(time=t, lat=gga["lat"], lon=gga["lon"], alt=gga["alt"],
                      speed_n=speed * math.cos(course), speed_e=speed * math.sin(course),
                      speed_down=self._descent(t.timestamp(), gga["alt"]),
                      satellites=gga["sats"], quality=gga["quality"], hdop=gga["hdop"])

    def _descent(self, ts: float, alt: float, window: float = 1.0) -> float:
        # Over ~1 s: per-fix altitude noise would dominate at 10-20 Hz.
        hist = self._alt_hist
        if hist and not 0 < ts - hist[-1][0] < 10:
            hist.clear()                       # gap or time jump
        hist.append((ts, alt))
        while len(hist) > 2 and ts - hist[1][0] >= window:
            hist.pop(0)
        t0, a0 = hist[0]
        if ts - t0 <= 0 or abs(alt - a0) > 100:
            return 0.0
        return -(alt - a0) / (ts - t0)


# --------------------------------------------------------------- sources
def _nmea_time(line: str) -> float | None:
    """Seconds of day from an RMC/GGA time field (for pacing a replay)."""
    if not (line.startswith("$") and line[3:6] in ("RMC", "GGA")):
        return None
    try:
        t = line.split(",", 2)[1]
        return int(t[0:2]) * 3600 + int(t[2:4]) * 60 + float(t[4:])
    except (IndexError, ValueError):
        return None


async def replay_file(path: Path, loop: bool = True) -> AsyncIterator[str]:
    """NMEA lines of a recorded log, at the pace of their timestamps.

    Paced against a fixed schedule so sleep overshoot does not accumulate."""
    while True:
        prev: float | None = None
        gga_at_prev = False        # a GGA was already seen with time `prev`
        due = time.monotonic()
        with path.open("r", errors="replace") as f:
            for n, line in enumerate(f):
                t = _nmea_time(line)
                is_gga = line[3:6] == "GGA"
                # A new time, or a second GGA with the same time (receiver clock not running,
                # e.g. no fix): advance the schedule.
                if t is not None and (t != prev or (is_gga and gga_at_prev)):
                    if prev is not None:
                        due += min(max(t - prev, 0.0), 1.0) if t != prev else 0.05   # gaps capped at 1 s
                    prev, gga_at_prev = t, False
                    delay = due - time.monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    elif delay < -1.0:
                        due = time.monotonic()                 # fell far behind: resync
                if is_gga and t is not None:
                    gga_at_prev = True
                if n % 200 == 0:
                    await asyncio.sleep(0)                     # never starve the event loop
                yield line
        if not loop:
            return
        log.info("GPS replay: end of %s, starting over", path.name)


async def read_serial(port: str, baud: int) -> AsyncIterator[str]:
    try:
        import serial  # pyserial
    except ImportError:
        raise RuntimeError("시리얼 GPS를 쓰려면 pyserial이 필요합니다: pip install pyserial") from None
    ser = await asyncio.to_thread(serial.Serial, port, baud, timeout=1)
    try:
        while True:
            raw = await asyncio.to_thread(ser.readline)
            if raw:
                yield raw.decode("ascii", errors="replace")
    finally:
        ser.close()


# ---------------------------------------------------------------- service
@dataclass
class GpsConfig:
    enabled: bool = False
    source: str = "serial"        # "serial" (RTK UART) | "file" (NMEA log replay, for tests)
    port: str = "/dev/ttyUSB0"
    baud: int = 115200
    path: Path | None = None      # NMEA log for source = "file"
    loop: bool = True
    rate_hz: float = 5.0          # pushes per second, aligned to whole seconds of the system clock
    fix_timeout: float = 1.0      # s: a fix older than this is not sent (position left empty)
    log_pushes: bool = True       # CSV of every push in log_dir
    probe: list[str] = field(default_factory=list)  # test mode: variant per camera, in config order


class GpsService:
    """Reads NMEA from the source and pushes system time (+ position when valid)
    to every connected camera at rate_hz."""

    def __init__(self, cfg: GpsConfig, manager: "CameraManager", log_dir: Path) -> None:
        self.cfg = cfg
        self.manager = manager
        self.log_dir = log_dir
        self.parser = NmeaParser()
        self.last_fix: GpsFix | None = None
        self.last_fix_at: float | None = None      # monotonic
        self.last_line_at: float | None = None     # monotonic, any NMEA sentence
        self.pushes = 0
        self.pushes_with_pos = 0
        self.error: str | None = None
        self._push_times: list[float] = []
        self._tasks: list[asyncio.Task] = []
        self._csv = None
        self._writer = None

    def start(self) -> None:
        if self.cfg.probe:
            log.warning("GPS TEST MODE (probe): %s", ", ".join(
                f"{k}={v} ({PROBE_VARIANTS[v]})" for k, v in self.probe_variants().items()))
        if not self._tasks:
            loop = asyncio.get_running_loop()
            self._tasks = [loop.create_task(self._read_loop()), loop.create_task(self._push_loop())]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks = []
        if self._csv:
            self._csv.close()
            self._csv = None
            self._writer = None

    # ---------------------------------------------------------- input
    def _source(self) -> AsyncIterator[str]:
        c = self.cfg
        if c.source == "serial":
            return read_serial(c.port, c.baud)
        if c.path is None:
            raise RuntimeError("[gps] path(NMEA 로그 파일)가 지정되지 않았습니다")
        if not c.path.is_file():
            raise RuntimeError(f"GPS 로그 파일이 없습니다: {c.path}")
        return replay_file(c.path, loop=c.loop)

    async def _read_loop(self) -> None:
        while True:
            try:
                self.error = None
                log.info("GPS source: %s", self.describe())
                async for line in self._source():
                    before = self.parser.sentences
                    fix = self.parser.feed(line)
                    if self.parser.sentences != before:
                        self.last_line_at = time.monotonic()
                    if fix is not None:
                        self.last_fix, self.last_fix_at = fix, time.monotonic()
                if self.cfg.source == "file" and not self.cfg.loop:
                    self.error = "재생 끝"
                    return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.error = str(e)
                log.warning("GPS source failed: %s (retry in 5 s)", e)
            await asyncio.sleep(5)

    def current_fix(self) -> GpsFix | None:
        """The latest fix if it is fresh enough to send, else None."""
        if self.last_fix is None or self.last_fix_at is None:
            return None
        return self.last_fix if time.monotonic() - self.last_fix_at <= self.cfg.fix_timeout else None

    # ---------------------------------------------------------- output
    async def _push_loop(self) -> None:
        period = 1.0 / self.cfg.rate_hz
        slot = math.floor(time.time() / period) + 1
        while True:
            # Push once per slot, right after each multiple of the period on the system
            # clock (so one push goes out just after every whole second). asyncio sleeps
            # on the monotonic clock, which can drift from the system clock (badly on
            # WSL2): a wake-up a few ms early must not cause a second push for the slot.
            while (delay := slot * period - time.time()) > 0:
                await asyncio.sleep(delay + 0.001)
            # If we fell behind (system clock stepped, event loop stalled) skip to the
            # next slot instead of bursting.
            slot = max(slot + 1, math.floor(time.time() / period) + 1)
            try:
                await self._push()
            except Exception:
                log.exception("GPS push failed")

    async def _push(self) -> None:
        # Keep the BLE link free while recording is being started/stopped.
        if self.manager.record_busy:
            return
        cams = [c for c in self.manager.cameras.values() if c.is_ready]
        if not cams:
            return
        sent_at = time.time()
        t = datetime.fromtimestamp(sent_at, timezone.utc)
        fix = self.current_fix()
        payload = encode_gps_push(t, fix)
        if self.cfg.probe:
            variants = self.probe_variants()
            sent = await asyncio.gather(*(
                c.push_gps(encode_probe(t, variants[c.id]) if c.id in variants else payload)
                for c in cams))
        else:
            sent = await asyncio.gather(*(c.push_gps(payload) for c in cams))
        ok = [c.id for c, s in zip(cams, sent) if s]
        if not ok:
            return
        now = time.monotonic()
        self.pushes += 1
        self.pushes_with_pos += fix is not None
        self._push_times = [t for t in self._push_times if now - t < 2.0] + [now]
        if self.cfg.log_pushes:
            self._log(sent_at, fix, payload, ok)

    def probe_variants(self) -> dict[str, str]:
        """camera id -> probe variant (cameras beyond the list get the normal push)."""
        return dict(zip(self.manager.cameras.keys(), self.cfg.probe))

    def _log(self, sent_at: float, fix: GpsFix | None, payload: bytes, cams: list[str]) -> None:
        if self._writer is None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            path = self.log_dir / f"gps_push_{time.strftime('%Y%m%d_%H%M%S')}.csv"
            self._csv = path.open("w", newline="", buffering=1)   # line-buffered: readable while running
            self._writer = csv.writer(self._csv)
            self._writer.writerow([
                "pc_time", "pc_time_local", "year_month_day", "hour_minute_second", "has_position",
                "lat_e7", "lon_e7", "alt_mm", "speed_n_ms", "speed_e_ms", "speed_down_ms",
                "satellites", "quality", "fix_age_s", "rtk_time_utc", "cameras", "probe"])
            log.info("GPS push log: %s", path)
        ymd, hms, lon_e7, lat_e7, alt_mm = struct.unpack_from("<iiiii", payload)
        age = None if self.last_fix_at is None else time.monotonic() - self.last_fix_at
        f = fix
        self._writer.writerow([
            f"{sent_at:.3f}", datetime.fromtimestamp(sent_at).isoformat(timespec="milliseconds"),
            ymd, hms, int(f is not None), lat_e7, lon_e7, alt_mm,
            f"{f.speed_n:.3f}" if f else "", f"{f.speed_e:.3f}" if f else "",
            f"{f.speed_down:.3f}" if f else "", struct.unpack_from("<I", payload, 44)[0],
            f.quality if f else (self.parser.last_quality or 0),
            "" if age is None else f"{age:.2f}", f.time.isoformat() if f else "", " ".join(cams),
            " ".join(f"{k}={v}" for k, v in self.probe_variants().items()) if self.cfg.probe else ""])

    def describe(self) -> str:
        c = self.cfg
        if c.source == "serial":
            return f"serial {c.port} @ {c.baud}"
        return f"file {c.path.name if c.path else '?'}"

    def snapshot(self) -> dict:
        now = time.monotonic()
        f = self.current_fix()
        rate = len([t for t in self._push_times if now - t < 1.0])
        return {
            "source": self.describe(),
            "error": self.error,
            "receiving": self.last_line_at is not None and now - self.last_line_at < 2.0,
            "quality": f.quality if f else self.parser.last_quality,
            "satellites": f.satellites if f else self.parser.last_sats,
            "fix": None if f is None else {
                "lat": f.lat, "lon": f.lon, "alt": f.alt, "satellites": f.satellites,
                "quality": f.quality, "quality_name": f.quality_name,
                "speed_kmh": round(math.hypot(f.speed_n, f.speed_e) * 3.6, 1),
            },
            "push_rate_hz": rate,
            "pushes": self.pushes,
            "pushes_with_position": self.pushes_with_pos,
            "probe": self.probe_variants() if self.cfg.probe else None,
        }

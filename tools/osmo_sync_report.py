#!/usr/bin/env python3
"""Sync report for DJI Osmo Action recordings made with osmo-ctl (no app logs needed).

While recording, osmo-ctl pushes the PC system time to every camera, right after
each whole second; the camera stores the latest value in every video frame (the
"DJI meta" / djmd track). The frame where the stored second changes therefore
marks a known PC time, in every camera. From these marks this tool computes, per
video file, the PC time of its first frame, and from that the offsets between
cameras and how many frames to cut so all cameras start at the same moment.

Cameras are identified by the serial number stored in the video, not by folder
names or mounting positions: cameras move between mounts when batteries and SD
cards are swapped, the serial never changes.

Usage:
    python3 osmo_sync_report.py SOURCE [-o report.json] [--organize [--apply]] [--timecode] [--trim [--ffmpeg PATH]]
    python3 osmo_sync_report.py SOURCE [-o report.json] --undo
    python3 osmo_sync_report.py --scan
    python3 osmo_sync_report.py --import TARGET [CARD ...] [--trim [--ffmpeg PATH]]

SOURCE: a folder with all MP4 files (flat), or with one sub-folder per camera
(any names, any depth). LRF proxy files are ignored.

--organize prints a plan to move the files into
    S<nn>_<common start, local>/S<nn>_<serial>_<PC start of the file, local>.MP4
their LRF proxies into _unsynced/lrf/ (a session folder holds only what is shared)
and files without time marks into _unsynced/<serial>_<original name>. Add --apply to move; nothing moves if any target already exists.
The moves are kept in the report; --undo puts the files back.

Per session it writes <session folder>/Snn_sync.json (every file on the session
timeline: session frame 0 = the same moment in all cameras; file frame = session
frame - first_session_frame) and Snn_gps.csv (one row per second: the GPS/RTK
values osmo-ctl pushed, read out of the videos).

--trim also cuts, per camera, the session range (session frame 0 to the end of
the common range) into <session folder>/synced/, one video per camera file (a
split recording stays split; no re-encoding, frame exact through an MP4 edit
list; needs ffmpeg) and points Snn_sync.json at them. The trimmed videos carry
no DJI metadata: use Snn_gps.csv.

--timecode sets, in place, the timecode track and creation times of every video
to the local PC time of its first frame (the camera writes a free-running
timecode that differs per camera, and its own clock), and the file modification
time to the end of the recording. Editors that sync by timecode then line the
cameras up without cutting. Only fixed-size fields change: no re-encode, same
file size; the camera's values are kept in Snn_sync.json. Once set, later runs
keep the timecodes up to date. --import does this on its copies always; trimmed
videos always get the timecode of their first frame.

--scan lists the mounted SD cards (drives with MP4 files under DCIM) with their
camera serials. --import TARGET copies the cards' new files (never changing the
cards) and places them in TARGET/<YYYYMMDD>/Snn_<start>/ with the session files.
Cards may come in over several imports: the date folders they join are analysed
again, existing session folders keep their name and number, and a camera serial
not seen before in TARGET is reported.

Requirements: Python 3.11+ (3.12 recommended), standard library only (no pip).

Accuracy: offsets between cameras are typically within one frame (8-17 ms at
60 fps). The absolute PC time of a frame is later than the true PC time by the
BLE delivery delay of the push (tens of ms) and is only as good as the PC clock.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import os
import re
import shutil
import subprocess
import statistics
import struct
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Iterator

if sys.version_info < (3, 11):
    sys.exit("Python 3.11 이상이 필요합니다 (3.12 권장). 현재: " + sys.version.split()[0])

TOOL_VERSION = "1.1"
MIN_EVENTS = 5
# osmo-ctl pushes hour = UTC + 8 (DJI demo convention); the camera stores the
# pushed hour - 9, i.e. stored time = UTC - 1 h. Change with --stored-utc-offset.
DEFAULT_STORED_UTC_OFFSET_H = -1.0
ABS_SPREAD_WARN_MS = 50.0  # absolute fit worse than this: the recording PC clock was stepped
SESSION_GAP_S = 3.0         # files closer than this (in PC time) belong to one session
SYNCED_DIR = "synced"       # <session folder>/synced/: trimmed videos (--trim)


# ================================================================== MP4 / djmd
def _boxes(buf: bytes, off: int, end: int) -> Iterator[tuple[str, int, int]]:
    while off + 8 <= end:
        size, typ = struct.unpack(">I4s", buf[off:off + 8])
        hdr = 8
        if size == 1:
            size = struct.unpack(">Q", buf[off + 8:off + 16])[0]
            hdr = 16
        elif size == 0:
            size = end - off
        if size < hdr:
            return
        yield typ.decode("latin1"), off + hdr, off + size
        off += size


def _find(buf: bytes, off: int, end: int, path: list[str]) -> Iterator[tuple[int, int]]:
    for t, s, e in _boxes(buf, off, end):
        if t == path[0]:
            if len(path) == 1:
                yield s, e
            else:
                yield from _find(buf, s, e, path[1:])


def _moov_span(f: BinaryIO) -> tuple[int, int]:
    """File offset and size of the moov box."""
    f.seek(0, 2)
    size = f.tell()
    off = 0
    while off + 8 <= size:
        f.seek(off)
        h = f.read(16)
        sz, typ = struct.unpack(">I4s", h[:8])
        if sz == 1:
            sz = struct.unpack(">Q", h[8:16])[0]
        elif sz == 0:
            sz = size - off
        if typ == b"moov":
            return off, sz
        if sz < 8:
            break
        off += sz
    raise ValueError("MP4 moov box 없음 (MP4가 아니거나 녹화가 정상 종료되지 않음)")


def _read_moov(f: BinaryIO) -> bytes:
    off, size = _moov_span(f)
    f.seek(off)
    return f.read(size)


def read_meta_track(path: Path, max_samples: int | None = None) -> tuple[list[bytes], list[float]] | None:
    """Samples and presentation times (s) of the djmd track (the first max_samples only)."""
    with open(path, "rb") as f:
        moov = _read_moov(f)
        for ts, te in _find(moov, 8, len(moov), ["trak"]):
            mdia = next(_find(moov, ts, te, ["mdia"]), None)
            if mdia is None:
                continue
            stbl = next(_find(moov, *mdia, ["minf", "stbl"]), None)
            stsd = stbl and next(_find(moov, *stbl, ["stsd"]), None)
            if not stsd or b"djmd" not in moov[stsd[0]:stsd[1]]:
                continue
            mdhd = next(_find(moov, *mdia, ["mdhd"]))
            ver = moov[mdhd[0]]
            timescale = struct.unpack(">I", moov[mdhd[0] + (20 if ver == 1 else 12):][:4])[0]

            def box(name):
                return next(_find(moov, *stbl, [name]), None)

            s, _ = box("stsz")
            fixed, n = struct.unpack(">II", moov[s + 4:s + 12])
            sizes = [fixed] * n if fixed else list(struct.unpack(f">{n}I", moov[s + 12:s + 12 + 4 * n]))
            co, big = box("stco"), False
            if co is None:
                co, big = box("co64"), True
            s, _ = co
            m = struct.unpack(">I", moov[s + 4:s + 8])[0]
            offsets = struct.unpack(f">{m}{'Q' if big else 'I'}", moov[s + 8:s + 8 + (8 if big else 4) * m])
            s, _ = box("stsc")
            k = struct.unpack(">I", moov[s + 4:s + 8])[0]
            stsc = [struct.unpack(">III", moov[s + 8 + 12 * i:s + 20 + 12 * i]) for i in range(k)]
            s, _ = box("stts")
            k = struct.unpack(">I", moov[s + 4:s + 8])[0]
            times, t = [], 0
            for i in range(k):
                count, delta = struct.unpack(">II", moov[s + 8 + 8 * i:s + 16 + 8 * i])
                for _ in range(count):
                    times.append(t / timescale)
                    t += delta
            samples: list[bytes] = []
            idx = 0
            if max_samples is not None:
                n = min(n, max_samples)
            for chunk, base in enumerate(offsets, start=1):
                if idx >= n:
                    break
                per = [spc for first, spc, _ in stsc if first <= chunk][-1]
                o = base
                for _ in range(per):
                    if idx >= n:
                        break
                    f.seek(o)
                    samples.append(f.read(sizes[idx]))
                    o += sizes[idx]
                    idx += 1
            return samples, times[:len(samples)]
    return None


def _varint(b: bytes, i: int) -> tuple[int, int]:
    r = s = 0
    while True:
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        s += 7
        if not c & 0x80:
            return r, i


def _pb_fields(b: bytes) -> Iterator[tuple[int, object]]:
    i = 0
    while i < len(b):
        key, i = _varint(b, i)
        fn, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(b, i)
        elif wt == 1:
            v, i = b[i:i + 8], i + 8
        elif wt == 2:
            n, i = _varint(b, i)
            v, i = b[i:i + n], i + n
        elif wt == 5:
            v, i = b[i:i + 4], i + 4
        else:
            raise ValueError(f"unsupported wire type {wt}")
        yield fn, v


def _pb_get(b: bytes | None, *path: int):
    for fn, v in _pb_fields(b or b""):
        if fn == path[0]:
            return v if len(path) == 1 else _pb_get(v, *path[1:])
    return None


# Field paths in the djmd protobuf (dvtm_ac204.proto, Osmo Action 5 Pro), found by
# comparing the track with the values osmo-ctl pushed:
#   1.1.5 serial, 1.1.10 model, 3.4.2.1.2/3 lat/lon (double), 3.4.2.2 altitude (mm),
#   3.4.2.6.1 time string
@dataclass
class Video:
    path: Path
    serial: str | None = None
    model: str | None = None
    fps: float = 0.0
    duration: float = 0.0
    frames: int = 0
    frames_with_time: int = 0
    frames_with_position: int = 0
    seconds: dict[str, float] = field(default_factory=dict)   # time string -> video t of first frame showing it
    positions: dict[str, float] = field(default_factory=dict)  # "lat|lon|time" -> video t
    # Per frame: the GPS value the camera held (lat, lon, alt_mm) or None, and the index of
    # the frame where the latest push arrived (-1: none yet in this file).
    gps: list[tuple[float, float, int] | None] = field(default_factory=list)
    last_push: list[int] = field(default_factory=list)


def read_serial(path: Path) -> str | None:
    """Camera serial from the first metadata sample only (fast, also on an SD card)."""
    track = read_meta_track(path, max_samples=1)
    if not track or not track[0]:
        return None
    b = _pb_get(track[0][0], 1, 1, 5)
    return b.decode(errors="replace") if b else None


def read_video(path: Path) -> Video:
    track = read_meta_track(path)
    if track is None:
        raise ValueError("DJI 메타데이터(djmd) 트랙 없음")
    samples, times = track
    v = Video(path, frames=len(samples), duration=times[-1] if times else 0.0)
    prev_ts = prev_pos = None
    first = True
    last = -1
    for i, (t, s) in enumerate(zip(times, samples)):
        try:
            if v.serial is None:
                b = _pb_get(s, 1, 1, 5)
                v.serial = b.decode(errors="replace") if b else None
                b = _pb_get(s, 1, 1, 10)
                v.model = b.decode(errors="replace") if b else v.model
            gps = _pb_get(s, 3, 4, 2)
            b = _pb_get(_pb_get(gps, 6), 1) if gps else None
            ts = b.decode(errors="replace") if b else None
            pos = _pb_get(gps, 1) if gps else None
            lat_b, lon_b = _pb_get(pos, 2), _pb_get(pos, 3)
            p = None
            if lat_b and lon_b:
                p = (round(struct.unpack("<d", lat_b)[0] * 1e7), round(struct.unpack("<d", lon_b)[0] * 1e7))
                if p == (0, 0):
                    p = None
            alt = _pb_get(gps, 2) if p else None
            if alt is not None and alt >= 1 << 63:     # negative int64 as varint
                alt -= 1 << 64
        except (ValueError, IndexError, struct.error):
            ts = p = alt = None
        v.gps.append((p[0] / 1e7, p[1] / 1e7, alt or 0) if p else None)
        v.frames_with_time += ts is not None
        v.frames_with_position += p is not None
        # The first frame may still show the last value from before the recording
        # (the camera keeps it); only changes mark the arrival of a push.
        if not first:
            if ts and ts != prev_ts:
                v.seconds.setdefault(ts, round(t, 5))
            if p and p != prev_pos:
                v.positions.setdefault(f"{p[0]}|{p[1]}|{ts}", round(t, 5))
            if (ts and ts != prev_ts) or (p and p != prev_pos):
                last = i
        v.last_push.append(last)
        prev_ts, prev_pos, first = ts, p, False
    dts = [b - a for a, b in zip(times, times[1:]) if b > a]
    v.fps = round(1 / statistics.median(dts), 3) if dts else 0.0
    return v


# ================================================================== timecode
# The Osmo writes a timecode track (tmcd: one 4-byte sample, the frame counter of the
# first frame) holding a free-running value that differs per camera, and creation times
# from its own clock. Setting both to the PC time of the first frame lets editors that
# sync by timecode (DaVinci Resolve, Premiere) line the cameras up without cutting. Only
# fixed-size fields are overwritten in place: no re-encode, the file size stays the same.
MP4_EPOCH = 2_082_844_800      # 1904-01-01 (MP4 time 0) -> 1970-01-01, seconds


@dataclass
class Timecode:
    frame: int              # counter of the first frame
    timescale: int
    frame_duration: int     # 60000 / 1001 = 59.94 fps
    nframes: int            # frames per timecode second (60)
    drop: bool              # drop-frame counting (label hh:mm:ss;ff follows the wall clock)
    created: int            # creation time of the movie header (Unix s)
    sample_pos: int         # file offset of the counter
    headers: list[tuple[int, int]]   # (file offset, version) of mvhd / tkhd / mdhd

    @property
    def label(self) -> str:
        return tc_label(self.frame, self.nframes, self.drop)


def tc_label(n: int, nframes: int, drop: bool) -> str:
    """hh:mm:ss:ff (or ;ff drop-frame) of frame counter n."""
    if drop:                    # skip labels ;00..;03 (at 60) each minute except every 10th
        d = round(nframes / 15)
        per_min = nframes * 60 - d
        per_10 = per_min * 10 + d
        tens, rest = divmod(n, per_10)
        n += 9 * d * tens + (d * ((rest - d) // per_min) if rest > d else 0)
    s = n // nframes
    return f"{s // 3600 % 24:02d}:{s // 60 % 60:02d}:{s % 60:02d}{';' if drop else ':'}{n % nframes:02d}"


def tc_count(t: float, tc: Timecode) -> int:
    """Frame counter whose label is the local time of day of Unix time t. Drop-frame labels
    follow the wall clock at the real rate (59.94); non-drop ones count nframes per second."""
    local = datetime.fromtimestamp(t).astimezone()
    secs = local.hour * 3600 + local.minute * 60 + local.second + local.microsecond / 1e6
    rate = tc.timescale / tc.frame_duration if tc.drop else tc.nframes
    return round(secs * rate)


def read_timecode(path: Path) -> Timecode | None:
    with open(path, "rb") as f:
        base, size = _moov_span(f)
        f.seek(base)
        moov = f.read(size)
        headers = [(s, moov[s]) for s, _ in _find(moov, 8, len(moov), ["mvhd"])]
        found = None
        for ts, te in _find(moov, 8, len(moov), ["trak"]):
            headers += [(s, moov[s]) for s, _ in _find(moov, ts, te, ["tkhd"])]
            headers += [(s, moov[s]) for s, _ in _find(moov, ts, te, ["mdia", "mdhd"])]
            stbl = next(_find(moov, ts, te, ["mdia", "minf", "stbl"]), None)
            stsd = stbl and next(_find(moov, *stbl, ["stsd"]), None)
            if not stsd or moov[stsd[0] + 12:stsd[0] + 16] != b"tmcd":
                continue
            e = stsd[0] + 8                                    # the sample entry
            flags, timescale, fdur, nframes = struct.unpack(">IIIB", moov[e + 20:e + 33])
            co = next(_find(moov, *stbl, ["stco"]), None)
            if co:
                pos = struct.unpack(">I", moov[co[0] + 8:co[0] + 12])[0]
            else:
                co = next(_find(moov, *stbl, ["co64"]))
                pos = struct.unpack(">Q", moov[co[0] + 8:co[0] + 16])[0]
            found = (flags, timescale, fdur, nframes, pos)
        if found is None or not headers:
            return None
        flags, timescale, fdur, nframes, pos = found
        f.seek(pos)
        frame = struct.unpack(">I", f.read(4))[0]
    s, ver = headers[0]
    created = struct.unpack(">Q" if ver == 1 else ">I", moov[s + 4:s + (12 if ver == 1 else 8)])[0] - MP4_EPOCH
    return Timecode(frame, timescale, fdur, nframes, bool(flags & 1), created, pos,
                    [(base + s, v) for s, v in headers])


def fps_timecode(fps: float) -> Timecode:
    """Timecode parameters for a frame rate, as the Osmo (and ffmpeg) use them: 59.94 and
    29.97 count drop-frame."""
    nominal = round(fps)
    drop = nominal in (30, 60) and abs(fps - nominal) > 0.01
    return Timecode(0, nominal * 1000 if drop else nominal, 1001 if drop else 1, nominal, drop, 0, 0, [])


def trim_timecode(sd: "SessionData", session_frame: int) -> str:
    """Timecode of a session frame (the local PC time of that moment)."""
    tc = fps_timecode(sd.fps)
    return tc_label(tc_count(sd.common_start + session_frame / sd.fps, tc), tc.nframes, tc.drop)


def write_timecode(path: Path, tc: Timecode, frame0: float, end: float) -> str:
    """Timecode and creation times := PC time of the first frame (frame0, Unix s), file
    modification time := end of the recording. Returns the new timecode label."""
    n = tc_count(frame0, tc)
    t = int(frame0) + MP4_EPOCH
    with open(path, "r+b") as f:
        f.seek(tc.sample_pos)
        f.write(struct.pack(">I", n))
        for pos, ver in tc.headers:
            f.seek(pos + 4)
            f.write(struct.pack(">QQ", t, t) if ver == 1 else struct.pack(">II", t, t))
    os.utime(path, (end, end))
    return tc_label(n, tc.nframes, tc.drop)


# ================================================================== timing
def _iqr_half_ms(xs: list[float]) -> float:
    if len(xs) < 4:
        return 0.0
    q = statistics.quantiles(xs, n=4)
    return round((q[2] - q[0]) / 2 * 1000, 1)


@dataclass
class Placed:
    video: Video
    frame0: float           # PC time (epoch s) of the first frame
    spread_ms: float
    events: int
    method: str             # "seconds" (PC clock) | "paired:<file>" (shared marks) | "chained:<file>" (follows the previous part)
    clock_rate: float = 1.0  # PC seconds per video second (from the second marks)

    @property
    def end(self) -> float:
        return self.frame0 + self.video.duration


def _fit(pts: list[tuple[float, float]]) -> tuple[float, float, list[float]]:
    """Least squares y = a + b x -> (a, b, residuals)."""
    xs, ys = [x for x, _ in pts], [y for _, y in pts]
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    b = sum((x - mx) * (y - my) for x, y in pts) / sxx if sxx else 1.0
    a = my - b * mx
    return a, b, [y - (a + b * x) for x, y in pts]


def place_absolute(v: Video, stored_offset_h: float) -> Placed | None:
    """frame0 from the second marks: the frame showing second S appeared just after
    PC time S (+ BLE delivery delay)."""
    shift = timedelta(hours=-stored_offset_h)
    est = []
    for ts, t in v.seconds.items():
        try:
            pc = (datetime.strptime(ts, "%Y-%m-%d %H:%M:%S") + shift).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        est.append((t, pc))
    if len(est) < MIN_EVENTS:
        return None
    # PC time = frame0 + rate * t. rate is 1 on a good PC clock; fitting it keeps
    # frame0 right on a drifting one (WSL2). Marks delayed by a busy link or a PC
    # clock step are dropped as outliers.
    pts = est
    for _ in range(5):
        a, b, res = _fit(pts)
        sd = statistics.pstdev(res)
        keep = [p for p, r in zip(pts, res) if abs(r) <= max(3 * sd, 0.02)]
        if len(keep) == len(pts) or len(keep) < MIN_EVENTS:
            break
        pts = keep
    a, b, res = _fit(pts)
    return Placed(v, a, _iqr_half_ms(res), len(pts), "seconds", round(b, 5))


def refine_against(p: Placed, ref: Placed) -> Placed:
    """Use the marks both videos recorded: same push, so same PC moment."""
    diffs = [ref.video.seconds[k] - p.video.seconds[k] for k in p.video.seconds.keys() & ref.video.seconds.keys()]
    diffs += [ref.video.positions[k] - p.video.positions[k]
              for k in p.video.positions.keys() & ref.video.positions.keys()]
    if len(diffs) < MIN_EVENTS:
        return p
    return Placed(p.video, ref.frame0 + statistics.median(diffs), _iqr_half_ms(diffs), len(diffs),
                  f"paired:{ref.video.path.name}", p.clock_rate)


def _shared_marks(a: Video, b: Video) -> int:
    return len(a.seconds.keys() & b.seconds.keys()) + len(a.positions.keys() & b.positions.keys())


def place_session(group: list[Placed]) -> list[Placed]:
    """Place the files of one session against each other.

    Only one file keeps its place from the PC clock: the first file of the camera that
    started last. Every other file is placed from the marks it shares with a file that
    is already placed (same push = same PC moment), the pair with the most shared marks
    first. A PC clock step during a long recording (WSL2) moves the absolute fit of a
    later split part by up to a second; placed this way, it cannot move one file against
    another. Split parts go through the other cameras (their split points differ), e.g.
    part 2 of camera A from part 1 of camera B. A file that shares no marks with any
    placed file continues the previous part of its camera; a camera may drop a few
    frames at a split, so this is the fallback only."""
    firsts: dict[str, Placed] = {}
    for p in group:
        s = p.video.serial or "?"
        if s not in firsts or p.frame0 < firsts[s].frame0:
            firsts[s] = p
    anchor = max(firsts.values(), key=lambda p: p.frame0)
    done, todo = [anchor], [p for p in group if p is not anchor]
    while todo:
        n, i, q = max(((_shared_marks(p.video, q.video), i, q) for i, p in enumerate(todo) for q in done),
                      key=lambda x: x[0])
        if n < MIN_EVENTS:
            break
        done.append(refine_against(todo.pop(i), q))
    for p in sorted(todo, key=lambda p: p.frame0):
        prev = [q for q in done if q.video.serial == p.video.serial and q.frame0 < p.frame0]
        if prev:
            q = max(prev, key=lambda q: q.frame0)
            p = Placed(p.video, q.end, q.spread_ms, 0, f"chained:{q.video.path.name}", p.clock_rate)
        done.append(p)
    return done


# ================================================================== report
def _iso(t: float | None, tz=None) -> str | None:
    if t is None:
        return None
    return datetime.fromtimestamp(t, tz or timezone.utc).isoformat(timespec="milliseconds")


def find_videos(src: Path) -> list[Path]:
    """The camera's MP4 files; trimmed copies this tool made (in synced/) are not inputs."""
    if src.is_file():
        return [src]
    return sorted(p for p in src.rglob("*") if p.is_file() and p.suffix.lower() == ".mp4"
                  and not p.name.startswith("._") and SYNCED_DIR not in p.relative_to(src).parts[:-1])


def _clock_warning(group: list[Placed]) -> str | None:
    """The PC clock of the recording PC, seen through the second marks. WSL2 runs ~8 % slow
    and is stepped back every ~35 s: the marks then form a saw tooth around the fit."""
    abs_spread = max((p.spread_ms for p in group if p.method == "seconds"), default=0.0)
    problems = []
    if any(abs(p.clock_rate - 1) >= 0.01 for p in group):
        problems.append("PC 시계 진행 속도가 1에서 벗어남")
    if abs_spread > ABS_SPREAD_WARN_MS:
        problems.append(f"PC 시각 표식이 직선에서 크게 벗어남 (편차 {abs_spread:.0f} ms, 시계가 중간에 보정됨)")
    if not problems:
        return None
    return ", ".join(problems) + " (예: WSL2에서 녹화). 카메라 간 offset/trim은 영향 없음, PC 절대 시각만 부정확"


@dataclass
class SessionData:
    """What the session files need beyond the report: the files with their place on the
    session timeline (session frame 0 = common start, the same moment in every camera)."""
    info: dict                # the session entry of the report
    fps: float
    frames: int               # session length in frames (common range of all cameras)
    common_start: float       # PC time (epoch s) of session frame 0
    reference: str
    cams: dict[str, list[tuple[Placed, int, dict]]]   # serial -> (file, first_session_frame, report entry)


def session_dir_name(info: dict) -> str:
    start = datetime.fromisoformat(info["common_start_pc_local"]).strftime("%Y%m%d-%H%M%S")
    return f"S{info['session']:02d}_{start}"


def build_report(src: Path, stored_offset_h: float, progress=lambda msg: None,
                 files: list[Path] | None = None) -> tuple[dict, list[SessionData]]:
    """files: the MP4 files to read (all under src); default: every MP4 under src."""
    skipped, placed = [], []
    for path in (files if files is not None else find_videos(src)):
        rel = path.relative_to(src).as_posix() if src.is_dir() else path.name
        try:
            progress(f"읽는 중: {rel}")
            v = read_video(path)
        except Exception as e:     # unreadable, not closed, removed SD ...
            skipped.append({"file": rel, "reason": str(e)})
            continue
        p = place_absolute(v, stored_offset_h)
        if p is None:
            reason = ("시각 데이터 없음 (녹화 중 osmo-ctl 시각 송신이 없었음)" if v.frames_with_time == 0 else
                      f"시각 변화가 {len(v.seconds)}개뿐 (녹화가 너무 짧거나, 같은 값이 고정되어 있음: 송신 없음)")
            skipped.append({"file": rel, "serial": v.serial, "reason": reason})
            continue
        placed.append(p)

    # Sessions: files whose PC time spans overlap (split chunks of a long recording
    # follow each other, so they join the same session).
    placed.sort(key=lambda p: p.frame0)
    groups: list[list[Placed]] = []
    for p in placed:
        if groups and p.frame0 <= max(q.end for q in groups[-1]) + SESSION_GAP_S:
            groups[-1].append(p)
        else:
            groups.append([p])

    local_tz = datetime.now().astimezone().tzinfo
    sessions = []
    data: list[SessionData] = []
    for n, group in enumerate(groups, 1):
        clock_warning = _clock_warning(group)      # from the absolute fits of all files
        group = place_session(group)
        by_cam: dict[str, list[Placed]] = {}
        for p in group:
            by_cam.setdefault(p.video.serial or "?", []).append(p)
        # Reference: the camera that started last (all others are trimmed to it).
        firsts = {s: min(ps, key=lambda p: p.frame0) for s, ps in by_cam.items()}
        ref_serial = max(firsts, key=lambda s: firsts[s].frame0)
        common_start = max(p.frame0 for p in firsts.values())
        common_end = min(max(p.end for p in ps) for ps in by_cam.values())
        ref0 = firsts[ref_serial].frame0

        fps = firsts[ref_serial].video.fps
        cams = []
        placed_files: dict[str, list[tuple[Placed, int, dict]]] = {}
        for s in sorted(by_cam):
            ps = sorted(by_cam[s], key=lambda p: p.frame0)
            files = []
            for p in ps:
                v = p.video
                inside = p.frame0 <= common_start < p.end
                first_frame = round((p.frame0 - common_start) * fps)
                files.append({
                    "file": v.path.relative_to(src).as_posix() if src.is_dir() else v.path.name,
                    "camera_file": v.path.name if _DJI_TIME.match(v.path.name) else None,
                    "fps": v.fps,
                    "duration_s": round(v.duration, 3),
                    "frames": v.frames,
                    "frame0_pc_utc": _iso(p.frame0),
                    "frame0_pc_local": _iso(p.frame0, local_tz),
                    "end_pc_utc": _iso(p.end),
                    "offset_ms": round((p.frame0 - ref0) * 1000, 1),
                    "trim_start_frames": round((common_start - p.frame0) * v.fps) if inside else None,
                    "spread_ms": p.spread_ms,
                    "marks": p.events,
                    "method": p.method,
                    "pc_clock_rate": p.clock_rate,
                    "frames_with_position": v.frames_with_position,
                    "first_session_frame": first_frame,
                })
                placed_files.setdefault(s, []).append((p, first_frame, files[-1]))
            cams.append({
                "serial": s,
                "model": ps[0].video.model,
                "is_reference": s == ref_serial,
                "start_offset_ms": round((ps[0].frame0 - ref0) * 1000, 1),
                "files": files,
            })
        duration = max(0.0, common_end - common_start)
        sessions.append({
            "session": n,
            "start_pc_utc": _iso(min(p.frame0 for p in group)),
            "end_pc_utc": _iso(max(p.end for p in group)),
            "common_start_pc_utc": _iso(common_start),
            "common_start_pc_local": _iso(common_start, local_tz),
            "common_duration_s": round(duration, 3),
            "reference": ref_serial,
            "pc_clock_warning": clock_warning,
            "camera_count": len(cams),
            "serials": [c["serial"] for c in cams],
            "cameras": cams,
        })
        sessions[-1]["base"] = ""                     # folder the session folder is in (date folder on --import)
        sessions[-1]["folder"] = session_dir_name(sessions[-1])
        data.append(SessionData(sessions[-1], fps, int(duration * fps + 1e-6), common_start, ref_serial,
                                placed_files))

    seen = {p.video.serial for p in placed} | {s.get("serial") for s in skipped}
    return {
        "tool": "osmo_sync_report",
        "version": TOOL_VERSION,
        "generated_at": datetime.now(local_tz).isoformat(timespec="seconds"),
        "source": str(src),
        "time_base": "PC system time pushed by osmo-ctl (whole-second marks stored in the djmd track)",
        "notes": {
            "offset_ms": "first frame of this file minus first frame of the reference camera (negative = started earlier)",
            "trim_start_frames": "frames to cut from the start of this file so every camera starts at common_start",
            "first_session_frame": "session frame of this file's first frame (file frame = session frame - this)",
            "spread_ms": "half the interquartile range of the per-mark differences (precision)",
            "method": "seconds: placed from the PC clock (one file per session); paired:<file>: from the marks shared "
                      "with that file; chained:<file>: no shared marks, follows that earlier part of the same camera",
            "frame0_pc": "late by the BLE delivery delay of the push (tens of ms); as accurate as the PC clock",
        },
        "serials": sorted(s for s in seen if s),
        "sessions": sessions,
        "skipped": skipped,
    }, data


# ================================================================== organize
UNSYNCED_DIR = "_unsynced"
LRF_DIR = "lrf"             # _unsynced/lrf/: LRF proxies of the synced videos (not shared)


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in name) or "unknown"


def session_file_stem(tag: str, serial: str, entry: dict) -> str:
    """S<nn>_<serial>_<PC time of the file's first frame, local>. Unique: one camera cannot
    start two files in the same second (the parts of a split recording are ~34 min apart).
    The camera's own name is kept in Snn_sync.json (camera_file)."""
    start = datetime.fromisoformat(entry["frame0_pc_local"]).strftime("%Y%m%d-%H%M%S")
    return f"{tag}_{_safe(serial)}_{start}"


def _sidecars(mp4: Path) -> list[Path]:
    """Files next to the MP4 with the same stem (LRF proxy, ...)."""
    return sorted(p for p in mp4.parent.iterdir()
                  if p.is_file() and p != mp4 and p.stem == mp4.stem and not p.name.startswith("._"))


def plan_organize(rep: dict, src: Path) -> list[dict]:
    """Moves (paths relative to src) that put the files into
    S<nn>_<common start>/S<nn>_<serial>_<PC start of the file>.<ext>, unsynced files into
    _unsynced/<serial>_<original name>. The serial is in the name (and in the video), so
    there is no folder per camera. The LRF proxies of synced files go to _unsynced/lrf/:
    a session folder holds only what is shared (videos, Snn_sync.json, Snn_gps.csv)."""
    moves: list[dict] = []

    def add(rel: str, dest_dir: Path, new_stem: str | None, proxy_dir: Path | None = None):
        mp4 = src / rel
        for p in [mp4, *_sidecars(mp4)]:
            name = (new_stem + p.suffix) if new_stem else p.name
            d = proxy_dir if proxy_dir and p.suffix.lower() == ".lrf" else dest_dir
            moves.append({"from": p.relative_to(src).as_posix(), "to": (d / name).as_posix()})

    for s in rep["sessions"]:
        tag = f"S{s['session']:02d}"
        for c in s["cameras"]:
            for f in c["files"]:
                add(f["file"], Path(s["folder"]), session_file_stem(tag, c["serial"], f),
                    Path(s.get("base", "")) / UNSYNCED_DIR / LRF_DIR)
    for k in rep["skipped"]:
        label = _safe(k.get("serial") or "unknown")
        stem = Path(k["file"]).stem
        add(k["file"], Path(k.get("base", "")) / UNSYNCED_DIR,
            stem if stem.startswith(label + "_") else f"{label}_{stem}")
    return [m for m in moves if m["from"] != m["to"]]


def check_moves(moves: list[dict], src: Path) -> list[str]:
    errors = []
    sources = {m["from"] for m in moves}
    seen: set[str] = set()
    for m in moves:
        if not (src / m["from"]).exists():
            errors.append(f"원본 없음: {m['from']}")
        if m["to"].lower() in seen:
            errors.append(f"같은 대상으로 두 파일: {m['to']}")
        seen.add(m["to"].lower())
        if (src / m["to"]).exists() and m["to"] not in sources:
            errors.append(f"대상이 이미 있음: {m['to']}")
    return errors


def _remove_empty_dirs(dirs: set[Path], root: Path) -> None:
    for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        while d != root and root in d.parents:
            try:
                d.rmdir()          # only if empty
            except OSError:
                break
            d = d.parent


def apply_moves(moves: list[dict], src: Path) -> None:
    """Rename every file; on failure put back what was moved. Moves through a temporary
    name, so a file may take a name another file of the plan is leaving."""
    done: list[tuple[Path, Path]] = []
    try:
        staged = []
        for i, m in enumerate(moves):
            a, tmp = src / m["from"], src / f"{m['from']}.osmo_tmp{i}"
            a.rename(tmp)
            done.append((a, tmp))
            staged.append((tmp, src / m["to"]))
        for tmp, b in staged:
            b.parent.mkdir(parents=True, exist_ok=True)
            tmp.rename(b)
            done.append((tmp, b))
    except OSError:
        for a, b in reversed(done):
            try:
                b.rename(a)
            except OSError:
                pass
        raise
    _remove_empty_dirs({(src / m["from"]).parent for m in moves}, src)


def _entries(rep: dict) -> list[dict]:
    return [f for s in rep["sessions"] for c in s["cameras"] for f in c["files"]] + rep["skipped"]


def compose_moves(prev: list[dict], new: list[dict]) -> list[dict]:
    """One move per file from its first place to its latest, so a single undo returns
    files organized over several runs."""
    to_first = {m["to"]: m["from"] for m in prev}
    out = {m["from"]: m["to"] for m in prev}
    for m in new:
        first = to_first.pop(m["from"], m["from"])
        out[first] = m["to"]
    return [{"from": a, "to": b} for a, b in out.items() if a != b]


def _mark_originals(rep: dict, moves: list[dict]) -> None:
    first = {m["to"]: m["from"] for m in moves}
    for e in _entries(rep):
        if e["file"] in first:
            e["original_file"] = first[e["file"]]


def undo(report_path: Path, src: Path, quiet: bool) -> int:
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    org = rep.get("organize") or {}
    if not org.get("applied"):
        print(f"{report_path}: 적용된 정리 기록이 없습니다", file=sys.stderr)
        return 2
    back = [{"from": m["to"], "to": m["from"]} for m in org["moves"]]
    errors = check_moves(back, src)
    if errors:
        print("되돌리기 중단 (아무것도 옮기지 않음):\n  " + "\n  ".join(errors), file=sys.stderr)
        return 2
    apply_moves(back, src)
    mapping = {m["from"]: m["to"] for m in back}
    for j in rep.get("session_files", []):
        if (src / j).exists():
            _update_session_json(src / j, src, mapping)
    for e in _entries(rep):
        f = e["file"].replace("\\", "/")
        e["file"] = mapping.get(f, f)
        e.pop("original_file", None)
    org["applied"] = False
    org["undone_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    report_path.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    if not quiet:
        print(f"{len(back)}개 파일을 원래 위치로 되돌렸습니다. 리포트 갱신: {report_path}")
    return 0


# ================================================================== session files
GPS_STEP_S = 1.0           # one GPS row per second of the session
FILE_FIELDS = {
    "file": "video file, relative to this JSON",
    "first_session_frame": "session frame of the file's first frame. Negative: the camera started that many "
                           "frames before session frame 0 (e.g. -18 = 18 frames = 0.3 s earlier). 0: the "
                           "reference camera (started last). Positive: a later part of a split recording.",
    "skip_frames": "first file of each camera only: frames to skip from its start so it is aligned with the "
                   "other cameras (= -first_session_frame, 0 for the reference camera)",
    "frames": "number of frames in the file",
    "camera_file": "the file's name as the camera wrote it on the SD card (DJI_<camera clock>_<no>_D.MP4)",
    "timecode": "start timecode of the file = local PC time of its first frame (hh:mm:ss;ff, drop-frame "
                "59.94). Editors that sync by timecode line the cameras up with it",
    "camera_timecode": "the timecode the camera had written (a free-running value, different per camera); "
                       "replaced by timecode",
    "camera_created_utc": "creation time the camera had written (its own clock); replaced by the PC time",
}
GPS_COLUMNS = {
    "session_frame": "frame on the session timeline (0 = common start); file frame = session_frame - first_session_frame",
    "t_s": "seconds from session frame 0",
    "pc_time_utc": "PC time of the frame (as accurate as the recording PC clock, see pc_clock_warning)",
    "lat": "latitude (deg), empty = no position (no RTK fix, or no data)",
    "lon": "longitude (deg)",
    "alt_m": "altitude (m)",
    "age_s": "seconds since the GPS value in the video last changed: with a position it changes with "
             "every push (5 Hz), without a fix or standing still only the time does, once per second "
             "(0-1 s; up to ~1.1 s on a slow WSL2 clock). > 2 s = pushes stopped; empty = unknown "
             "(the first row, before the first push of the session reached the camera)",
}


def _rel(path: Path, base: Path) -> str:
    return Path(os.path.relpath(path, base)).as_posix()


def gps_rows(sd: SessionData) -> list[dict]:
    """The GPS value every camera held, once per second from session frame 0. All cameras
    store the same pushes; the reference camera is read first, the others fill its gaps."""
    order = [sd.reference] + [s for s in sorted(sd.cams) if s != sd.reference]
    rows = []
    k = 0
    while (n := round(k * GPS_STEP_S * sd.fps)) < sd.frames:
        k += 1
        best = None                         # (gps, age_s)
        for serial in order:
            for i, (p, first, _) in enumerate(sd.cams[serial]):
                v, local = p.video, n - first
                if not 0 <= local < len(v.gps):
                    continue
                last = v.last_push[local]
                if last >= 0:
                    best = (v.gps[local], (local - last) / v.fps)
                elif i > 0 and best is None:   # continued file: value carried over, age unknown
                    best = (v.gps[local], None)
            if best and best[1] is not None:
                break
        g, age = best if best else (None, None)
        rows.append({
            "session_frame": n,
            "t_s": f"{n / sd.fps:.3f}",
            "pc_time_utc": _iso(sd.common_start + n / sd.fps),
            "lat": f"{g[0]:.7f}" if g else "",
            "lon": f"{g[1]:.7f}" if g else "",
            "alt_m": f"{g[2] / 1000:.3f}" if g else "",
            "age_s": f"{age:.3f}" if age is not None else "",
        })
    return rows


Trimmed = dict[str, list[tuple[Path, int, int]]]    # serial -> (video, first_session_frame, frames)


def _previous_trim(json_path: Path, sd: SessionData) -> tuple[Trimmed | None, list[Path]]:
    """The cut videos of an earlier --trim, if they still fit this session: same frame 0 and
    length (a camera added later can move frame 0) and all files present. Else (None, the
    stale videos)."""
    try:
        old = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, []
    if not old.get("trimmed"):
        return None, []
    folder = json_path.parent
    try:
        prev = {c["serial"]: [(folder / f["file"], f["first_session_frame"], f["frames"]) for f in c["files"]]
                for c in old["cameras"]}
    except (KeyError, TypeError):
        return None, []
    videos = [v for parts in prev.values() for v, _, _ in parts]
    if (old.get("frame0_pc_utc") == sd.info["common_start_pc_utc"] and old.get("frames") == sd.frames
            and set(prev) == set(sd.cams) and all(v.exists() for v in videos)):
        return prev, []
    return None, [v for v in videos if v.exists()]


def _previous_files(old: dict) -> dict[tuple[str, int], dict]:
    """The camera files of the previous session JSON by (serial, frames): their names may
    have changed since (a PC start crossing a second), the frame count does not."""
    out = {}
    for c in old.get("cameras", []):
        for f in c.get("original_files") or c.get("files", []):
            out[(c["serial"], f.get("frames"))] = f
    return out


def _set_timecodes(src: Path, sd: SessionData, folder: Path, old: dict, progress) -> dict[str, dict]:
    """Writes the PC-time timecode into every camera file of the session (in place). ->
    file (relative to folder) -> the JSON fields. The camera's own values come from the
    previous JSON once the file was rewritten."""
    before = _previous_files(old)
    out = {}
    for serial, parts in sd.cams.items():
        for p, _, e in parts:
            path = src / e["file"]
            rel = _rel(path, folder)
            prev = before.get((serial, p.video.frames), {})
            try:
                tc = read_timecode(path)
            except (OSError, ValueError, struct.error) as ex:
                progress(f"타임코드 건너뜀 ({rel}): {ex}")
                continue
            if tc is None:
                progress(f"타임코드 트랙 없음: {rel}")
                continue
            if "camera_timecode" in prev:
                cam_tc, cam_created = prev["camera_timecode"], prev.get("camera_created_utc")
            else:
                cam_tc, cam_created = tc.label, _iso(tc.created)
            label = write_timecode(path, tc, p.frame0, p.end)
            if cam_tc == label and "camera_timecode" not in prev:   # already rewritten, camera value lost
                cam_tc = cam_created = None
            out[rel] = {"timecode": label, "camera_timecode": cam_tc, "camera_created_utc": cam_created}
    return out


def write_session_files(src: Path, sd: SessionData, trimmed: Trimmed | None,
                        progress=lambda m: None, timecode: bool = False) -> Path:
    """<session folder>/Snn_sync.json + Snn_gps.csv. trimmed: the cut videos made by --trim
    in this run; without it, those of an earlier --trim are kept while they still fit.
    timecode: write the PC time into the camera files' timecode (in place); done anyway
    once an earlier run did it, so the timecodes keep up with the session."""
    info = sd.info
    tag = f"S{info['session']:02d}"
    folder = src / info["folder"]
    folder.mkdir(parents=True, exist_ok=True)
    json_path, csv_path = folder / f"{tag}_sync.json", folder / f"{tag}_gps.csv"
    try:
        old = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    tcs = _set_timecodes(src, sd, folder, old, progress) if timecode or old.get("timecode_set") else {}
    before = _previous_files(old)

    if trimmed is None:
        trimmed, stale = _previous_trim(json_path, sd)
        for v in stale:                        # cut for a different frame 0: would mislead
            v.unlink()
        if stale:
            progress(f"{info['folder']}: 세션 시작이 바뀌어 이전 --trim 영상 {len(stale)}개를 지웠습니다 "
                     "(필요하면 --trim 다시 실행)")

    rows = gps_rows(sd)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(GPS_COLUMNS))
        w.writeheader()
        w.writerows(rows)

    cams = []
    for serial in sorted(sd.cams):
        originals = []
        for i, (p, first, e) in enumerate(sorted(sd.cams[serial], key=lambda x: x[1])):
            f = {"file": _rel(src / e["file"], folder), "first_session_frame": first}
            if i == 0:
                f["skip_frames"] = max(0, -first)
            f["frames"] = p.video.frames
            cam_file = e.get("camera_file") or before.get((serial, p.video.frames), {}).get("camera_file")
            if cam_file:
                f["camera_file"] = cam_file
            f.update(tcs.get(f["file"], {}))
            originals.append(f)
        cam = {"serial": serial, "model": sd.cams[serial][0][0].video.model}
        if trimmed:
            cam["files"] = []
            for i, (v, first, frames) in enumerate(trimmed[serial]):
                f = {"file": _rel(v, folder), "first_session_frame": first}
                if i == 0:
                    f["skip_frames"] = 0
                f["frames"] = frames
                if tcs:
                    f["timecode"] = trim_timecode(sd, first)
                cam["files"].append(f)
            cam["original_files"] = originals
        else:
            cam["files"] = originals
        cams.append(cam)

    doc = {
        "tool": "osmo_sync_report",
        "version": TOOL_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "session": info["session"],
        "fps": sd.fps,
        "frames": sd.frames,
        "duration_s": round(sd.frames / sd.fps, 3),
        "frame0_pc_utc": info["common_start_pc_utc"],
        "frame0_pc_local": info["common_start_pc_local"],
        "pc_clock_warning": info["pc_clock_warning"],
        "reference": sd.reference,
        "camera_count": len(cams),
        "serials": [c["serial"] for c in cams],
        "trimmed": bool(trimmed),
        "timecode_set": bool(tcs),
        "how_to_use": [
            "Session frame 0 is the same moment in every camera (the moment the last camera started).",
            "To align the videos: skip the first skip_frames frames of each camera's first file; "
            "after that, frame k of every camera shows the same moment.",
            "Frame in a video file = session frame - first_session_frame of that file "
            "(works for every file, also the later parts of a split recording).",
            "trimmed = true: files are the cut videos. The first one of each camera starts at session frame 0, "
            f"the last one ends at session frame {sd.frames}. A recording the camera split (16 GiB) stays split, "
            "one cut video per part with its own first_session_frame, so counting frames stays exact also where "
            "a camera dropped frames at the split. The camera files they were cut from are in original_files.",
            f"GPS: {csv_path.name}, one row per second from session frame 0. The cameras store in every "
            "frame the GPS/RTK values osmo-ctl sent them while recording; this file is that data, "
            "read out of the videos (the same for every camera). Trimmed videos no longer carry it.",
            "Paths are relative to this file.",
        ] + ([
            "timecode_set = true: the timecode of every video was set to the local PC time of its first frame "
            "(the camera's own value is kept in camera_timecode). Editors that sync by timecode (DaVinci "
            "Resolve, Premiere) line the cameras up without cutting; session frame 0 has timecode "
            f"{trim_timecode(sd, 0)}.",
        ] if tcs else []),
        "gps_csv": csv_path.name,
        "file_fields": FILE_FIELDS,
        "gps_columns": GPS_COLUMNS,
        "cameras": cams,
    }
    json_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return json_path


def find_ffmpeg(given: str | None) -> str:
    exe = given or shutil.which("ffmpeg")
    if not exe or not (Path(exe).exists() or shutil.which(exe)):
        raise FileNotFoundError("ffmpeg를 찾을 수 없습니다 (PATH에 추가하거나 --ffmpeg 로 지정)")
    return exe


def trim_plan(parts: list[tuple[int, int]], session_frames: int) -> list[tuple[int, int, int, int]]:
    """parts: (first_session_frame, frames) of one camera's files, in order. -> for every part
    with frames inside the session: (part index, frames to skip at its start, frames to keep,
    first_session_frame of the cut). A part that overlaps the next one ends where it starts."""
    out = []
    for i, (first, frames) in enumerate(parts):
        lo = max(first, 0)
        hi = min(first + frames, session_frames)
        if i + 1 < len(parts):
            hi = min(hi, parts[i + 1][0])
        if hi > lo:
            out.append((i, lo - first, hi - lo, lo))
    return out


def trim_session(src: Path, sd: SessionData, ffmpeg: str, progress=lambda m: None) -> Trimmed:
    """Per camera, the session range (session frame 0 to the end of the common range) cut
    out of its files without re-encoding, one video per file: a split recording stays split.
    Joining the parts would put a camera that dropped frames at a split (one lost 3) off by
    that many frames for every tool that counts frames. The cut lands between key frames
    (one per second): ffmpeg keeps the frames from the key frame before and writes an MP4
    edit list that starts playback at the exact frame (checked by frame hashes)."""
    folder = src / sd.info["folder"] / SYNCED_DIR
    folder.mkdir(parents=True, exist_ok=True)
    tag = f"S{sd.info['session']:02d}"
    out: Trimmed = {}
    for serial in sorted(sd.cams):
        files = sorted(sd.cams[serial], key=lambda x: x[1])
        plan = trim_plan([(first, p.video.frames) for p, first, _ in files], sd.frames)
        made = []
        for k, (i, skip, count, first) in enumerate(plan, 1):
            name = f"{tag}_{_safe(serial)}" + (f"_p{k}" if len(plan) > 1 else "") + ".MP4"
            dst = folder / name
            tmp = dst.with_name(dst.stem + ".part.mp4")
            # ffmpeg keeps the frames whose time is >= start and < start + dur: start just
            # before the first frame to keep, end just before the frame after the last one.
            start = max(0.0, skip / sd.fps - 0.0005)
            dur = count / sd.fps - 0.001
            cmd = [ffmpeg, "-v", "error", "-y", "-ss", f"{start:.6f}", "-i", str(src / files[i][2]["file"]),
                   "-t", f"{dur:.6f}", "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                   "-timecode", trim_timecode(sd, first), str(tmp)]
            progress(f"자르는 중: {dst.relative_to(src).as_posix()}")
            try:
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode != 0:
                    raise RuntimeError(f"ffmpeg 실패 ({dst.name}): {r.stderr.strip()[-500:]}")
                os.replace(tmp, dst)
            finally:
                tmp.unlink(missing_ok=True)
            made.append((dst, first, count))
        keep = {d for d, _, _ in made}
        for old in folder.glob(f"{tag}_{_safe(serial)}*.MP4"):   # a part layout of an earlier run
            if old not in keep:
                old.unlink()
        out[serial] = made
    return out


def _update_session_json(json_path: Path, src: Path, mapping: dict[str, str]) -> None:
    """Rewrite the file paths of a session JSON after files moved (paths in mapping are
    relative to src, those in the JSON relative to the JSON)."""
    doc = json.loads(json_path.read_text(encoding="utf-8"))
    base = json_path.parent
    for c in doc.get("cameras", []):
        for key in ("files", "original_files"):
            for f in c.get(key, []):
                old = _rel(base / f["file"], src)
                if old in mapping:
                    f["file"] = _rel(src / mapping[old], base)
    json_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


# ================================================================== SD cards: --scan / --import
INCOMING_DIR = "_incoming"        # TARGET/_incoming/<serial>/: copied from the cards, not placed yet
CAMERAS_FILE = "cameras.json"     # TARGET/cameras.json: every camera serial seen so far
IMPORT_LOG = "import_log.jsonl"   # TARGET/import_log.jsonl: one line per imported card file
_DJI_TIME = re.compile(r"DJI_(\d{8})(\d{6})_")


@dataclass
class Card:
    root: Path
    label: str = ""
    total: int = 0
    used: int = 0
    videos: list[Path] = field(default_factory=list)
    serial_of: dict[Path, str | None] = field(default_factory=dict)

    @property
    def serials(self) -> list[str]:
        return sorted({s or "?" for s in self.serial_of.values()})


def _recorded(p: Path) -> str | None:
    """Recording time from the DJI file name (camera clock): 'YYYY-MM-DD HH:MM'."""
    m = _DJI_TIME.match(p.name)
    if not m:
        return None
    d, t = m.groups()
    return f"{d[:4]}-{d[4:6]}-{d[6:]} {t[:2]}:{t[2:4]}"


def _date_folder(p: Path) -> str | None:
    m = _DJI_TIME.match(p.name)
    return m.group(1) if m else None


def lsblk_partitions(lsblk_json: str) -> list[dict]:
    """Linux: SD-card-like file systems from `lsblk -J`: on a removable / USB / MMC device,
    exFAT or FAT (what cameras format) or NTFS. -> {device, label, size, mounts}."""
    out = []

    def walk(devs, removable_parent):
        for d in devs:
            removable = bool(removable_parent or d.get("rm") or d.get("hotplug") or d.get("tran") in ("usb", "mmc")
                             or str(d.get("path") or d.get("name") or "").startswith(("/dev/mmcblk", "mmcblk")))
            mounts = d.get("mountpoints")
            if mounts is None:
                mounts = [d.get("mountpoint")]
            if removable and (d.get("fstype") or "").lower() in ("exfat", "vfat", "ntfs"):
                out.append({"device": d.get("path") or d.get("name"), "label": d.get("label") or "",
                            "size": d.get("size") or "", "mounts": [m for m in mounts if m]})
            walk(d.get("children") or [], removable)

    walk(json.loads(lsblk_json).get("blockdevices", []), False)
    return out


def _linux_partitions() -> list[dict]:
    if os.name == "nt" or not shutil.which("lsblk"):
        return []
    for cols in ("PATH,RM,HOTPLUG,FSTYPE,LABEL,MOUNTPOINTS,SIZE,TRAN",     # util-linux >= 2.37
                 "PATH,RM,HOTPLUG,FSTYPE,LABEL,MOUNTPOINT,SIZE,TRAN"):
        try:
            r = subprocess.run(["lsblk", "-J", "-o", cols], capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                return lsblk_partitions(r.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
    return []


def unmounted_cards() -> list[dict]:
    """Linux: SD cards in a reader that are not mounted (no desktop session to automount
    them, e.g. a CAR-PC used over ssh)."""
    return [p for p in _linux_partitions() if not p["mounts"]]


def mount_cards(parts: list[dict]) -> list[str]:
    """Mount read-only through udisks (no sudo in a local session; over ssh polkit may refuse)."""
    msgs = []
    for p in parts:
        cmd = ["udisksctl", "mount", "-b", p["device"], "-o", "ro", "--no-user-interaction"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            msgs.append((r.stdout or r.stderr).strip() or f"{p['device']}: udisksctl 종료 코드 {r.returncode}")
        except (OSError, subprocess.TimeoutExpired) as e:
            msgs.append(f"{p['device']}: 마운트 실패 ({e}). 수동: sudo mkdir -p /mnt/sd && "
                        f"sudo mount -o ro {p['device']} /mnt/sd")
    return msgs


def card_hint() -> str | None:
    """Why no card was found, for the cases we can tell."""
    parts = unmounted_cards()
    if parts:
        devs = ", ".join(f"{p['device']} ({p['label'] or '-'} {p['size']})" for p in parts)
        return (f"마운트되지 않은 SD 카드: {devs}\n  → --mount 를 붙여 다시 실행 (읽기 전용 마운트), "
                f"또는: udisksctl mount -b {parts[0]['device']} -o ro")
    try:
        wsl = "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        wsl = False
    if wsl:
        return ("WSL에서는 부팅 후 꽂은 SD 카드가 보이지 않습니다. Windows용 Python으로 실행하세요 "
                "(또는: sudo mkdir -p /mnt/e && sudo mount -t drvfs E: /mnt/e 후 경로 지정).")
    return None


def _card_roots() -> list[tuple[Path, str]]:
    """Mounted drives that may be a camera's SD card: (root, volume label)."""
    roots: list[tuple[Path, str]] = []
    if os.name == "nt":
        import ctypes
        import string
        k32 = ctypes.windll.kernel32
        k32.SetErrorMode(1)                    # no "insert a disk" dialog for an empty reader slot
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            if k32.GetDriveTypeW(root) not in (2, 3):   # removable, fixed (some readers report fixed)
                continue
            buf = ctypes.create_unicode_buffer(261)
            if not k32.GetVolumeInformationW(root, buf, 261, None, None, None, None, 0):
                continue                       # no card in the slot
            roots.append((Path(root), buf.value))
    else:
        # Mount points of SD-card-like partitions (any place, with the real volume label),
        # then the usual automount folders (Ubuntu: /media/<user>/<label>, macOS: /Volumes).
        seen = set()
        for p in _linux_partitions():
            for m in p["mounts"]:
                if m not in seen:
                    seen.add(m)
                    roots.append((Path(m), p["label"] or Path(m).name))
        for pattern in ("media/*/*", "media/*", "run/media/*/*", "mnt/*", "Volumes/*"):
            for r in sorted(Path("/").glob(pattern)):
                if str(r) not in seen and r.name not in ("wsl", "wslg") and r.is_dir():
                    seen.add(str(r))
                    roots.append((r, r.name))
    return roots


def load_card(root: Path, label: str = "") -> Card:
    card = Card(root, label or root.name)
    dcim = root / "DCIM"
    if dcim.is_dir():
        card.videos = sorted(p for p in dcim.rglob("*") if p.is_file() and p.suffix.lower() == ".mp4"
                             and not p.name.startswith("._"))
    try:
        u = shutil.disk_usage(root)
        card.total, card.used = u.total, u.used
    except OSError:
        pass
    for v in card.videos:
        try:
            card.serial_of[v] = read_serial(v)
        except (OSError, ValueError, struct.error):
            card.serial_of[v] = None
    return card


def cards_at(paths: list[Path]) -> list[Card]:
    """Cards given on the command line: card roots (E:\\, /media/user/SD_Card), or a folder
    whose sub-folders are cards (/media/user: every card mounted there)."""
    labels = {str(r).rstrip("\\/").lower(): l for r, l in _card_roots()}
    roots = []
    for p in (x.expanduser().resolve() for x in paths):
        if (p / "DCIM").is_dir() or not p.is_dir():
            roots.append(p)
        else:
            roots += sorted(c for c in p.iterdir() if c.is_dir() and (c / "DCIM").is_dir())
    return [load_card(p, labels.get(str(p).rstrip("\\/").lower(), "")) for p in roots]


def find_cards() -> list[Card]:
    """Mounted drives with a DCIM folder holding MP4 files (an action camera's SD card)."""
    cards = []
    for root, label in _card_roots():
        try:
            if not (root / "DCIM").is_dir():
                continue
        except OSError:
            continue
        card = load_card(root, label)
        if card.videos:
            cards.append(card)
    return cards


def _import_key(serial: str | None, p: Path) -> str:
    return f"{serial or '?'}|{p.name}|{p.stat().st_size}"


def _imported_keys(target: Path) -> set[str]:
    keys = set()
    try:
        for line in (target / IMPORT_LOG).read_text(encoding="utf-8").splitlines():
            if line.strip():
                keys.add(json.loads(line)["key"])
    except (OSError, ValueError, KeyError):
        pass
    return keys


def card_summary(cards: list[Card], target: Path | None = None) -> str:
    done = _imported_keys(target) if target else set()
    lines = []
    for c in cards:
        times = sorted(t for t in map(_recorded, c.videos) if t)
        span = f"{times[0]} ~ {times[-1]}" if times else "-"
        new = sum(_import_key(c.serial_of.get(v), v) not in done for v in c.videos)
        extra = f"  새 파일 {new}개" if target else ""
        lines.append(f"  {str(c.root):<12} {c.label:<12} {c.total / 1e9:6.0f} GB (사용 {c.used / 1e9:.1f} GB)  "
                     f"{', '.join(c.serials):<16} MP4 {len(c.videos)}개  {span}{extra}")
    return "\n".join(lines)


def _copy(a: Path, b: Path) -> None:
    """Copy through a temporary name, check the size, keep the time stamps."""
    b.parent.mkdir(parents=True, exist_ok=True)
    tmp = b.with_name(b.name + ".part")
    try:
        shutil.copyfile(a, tmp)
        shutil.copystat(a, tmp)
        if tmp.stat().st_size != a.stat().st_size:
            raise OSError(f"복사 크기가 다름: {a}")
        os.replace(tmp, b)
    finally:
        tmp.unlink(missing_ok=True)


def copy_card(card: Card, target: Path, done: set[str], progress) -> list[dict]:
    """Copy the card's new MP4 files (+ LRF) to TARGET/_incoming/<serial>/. Never changes the
    card. A file already copied (import log) is skipped; one already staged is kept."""
    out = []
    t0, nbytes = datetime.now().timestamp(), 0
    for v in card.videos:
        serial = card.serial_of.get(v)
        key = _import_key(serial, v)
        if key in done:
            continue
        dest = target / INCOMING_DIR / _safe(serial or "unknown") / v.name
        for f in [v, *_sidecars(v)]:
            if f.suffix.lower() not in (".mp4", ".lrf"):
                continue
            d = dest.with_name(f.name)
            if d.exists() and d.stat().st_size == f.stat().st_size:
                continue                       # staged by an interrupted run
            progress(f"복사 중: {f}  ->  {d.relative_to(target).as_posix()}")
            _copy(f, d)
            nbytes += f.stat().st_size
        out.append({"key": key, "card": str(v), "staged": dest.relative_to(target).as_posix()})
    dt = max(datetime.now().timestamp() - t0, 1e-3)
    if nbytes:
        progress(f"{card.root}: {nbytes / 1e9:.1f} GB, {dt:.0f}s ({nbytes / 1e6 / dt:.0f} MB/s)")
    return out


def assign_import_folders(rep: dict, target: Path) -> set[int]:
    """Date folders on --import: TARGET/<YYYYMMDD>/Snn_<start>/. A session with files already
    in a session folder keeps that folder (name and number), so importing another card later
    adds its camera to the session instead of renaming it. New sessions get the next free
    number of their date folder (the date of the session's common start, PC time).
    Returns the indexes (in rep['sessions']) of sessions that existed before."""
    def home(rel: str) -> tuple[str, str] | None:
        parts = Path(rel).parts
        if len(parts) >= 3 and re.fullmatch(r"\d{8}", parts[0]) and re.match(r"S\d+_", parts[1]):
            return parts[0], parts[1]
        return None

    taken: dict[str, set[int]] = {}
    for d in target.iterdir():
        if d.is_dir() and re.fullmatch(r"\d{8}", d.name):
            taken[d.name] = {int(m.group(1)) for x in d.iterdir() if (m := re.match(r"S(\d+)_", x.name))}
    existing, claimed = set(), set()
    for i, s in enumerate(rep["sessions"]):
        homes = [h for c in s["cameras"] for f in c["files"] if (h := home(f["file"]))]
        if homes:
            h = max(set(homes), key=homes.count)
            if h not in claimed:
                claimed.add(h)
                existing.add(i)
                s["base"], s["session"], s["folder"] = h[0], int(h[1][1:].split("_")[0]), f"{h[0]}/{h[1]}"
    for i, s in sorted(enumerate(rep["sessions"]), key=lambda x: x[1]["common_start_pc_utc"]):
        if i in existing:
            continue
        day = datetime.fromisoformat(s["common_start_pc_local"]).strftime("%Y%m%d")
        nums = taken.setdefault(day, set())
        s["session"] = max(nums, default=0) + 1
        nums.add(s["session"])
        s["base"] = day
        s["folder"] = f"{day}/{session_dir_name(s)}"
    for k in rep["skipped"]:
        parts = Path(k["file"]).parts
        k["base"] = (parts[0] if re.fullmatch(r"\d{8}", parts[0]) else
                     _date_folder(Path(k["file"])) or datetime.now().strftime("%Y%m%d"))
    return existing


def _drop_empty_sessions(target: Path, days: set[str]) -> None:
    """Session folders left without videos (their files joined another session): remove the
    stale session files, then the folder if it is empty."""
    for day in days:
        d = target / day
        if not d.is_dir():
            continue
        for f in d.iterdir():
            if f.is_dir() and re.match(r"S\d+_", f.name) and not any(f.glob("*.MP4")) and not any(f.glob("*.mp4")):
                for x in list(f.glob("S*_sync.json")) + list(f.glob("S*_gps.csv")):
                    x.unlink()
                _remove_empty_dirs({f / SYNCED_DIR, f}, target)


def update_cameras(target: Path, rep: dict, existing: set[int]) -> list[str]:
    """Record every serial in TARGET/cameras.json; report the ones not seen before and the
    sessions they are in."""
    path = target / CAMERAS_FILE
    try:
        known = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        known = {}
    notes = []
    models = {c["serial"]: c["model"] for s in rep["sessions"] for c in s["cameras"]}
    first_time = not known
    for serial in rep["serials"]:
        if serial in known:
            continue
        known[serial] = {"model": models.get(serial), "first_seen": datetime.now().astimezone().isoformat(timespec="seconds")}
        if first_time:
            continue
        where = []
        for i, s in enumerate(rep["sessions"]):
            if serial in s["serials"]:
                where.append(f"{s['folder']} ({s['camera_count'] - 1}→{s['camera_count']}대, 기존 세션)" if i in existing
                             else f"{s['folder']} ({s['camera_count']}대, 새 세션)")
        notes.append(f"새 카메라 {serial} ({models.get(serial) or '?'}): " + (", ".join(where) or "동기화된 세션 없음"))
    if first_time and known:
        notes.append(f"카메라 {len(known)}대 등록: " + ", ".join(sorted(known)))
    path.write_text(json.dumps(known, ensure_ascii=False, indent=2), encoding="utf-8")
    return notes


def run_import(args, progress) -> int:
    target = args.import_to.expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    cards = cards_at(args.source) if args.source else find_cards()
    cards = [c for c in cards if c.videos]
    done = _imported_keys(target)
    if cards:
        print("SD 카드:")
        print(card_summary(cards, target))
    else:
        print("가져올 SD 카드가 없습니다 (DCIM 폴더에 MP4가 있는 드라이브).")
        if not args.source and (hint := card_hint()):
            print(hint)
    ffmpeg = find_ffmpeg(args.ffmpeg) if args.trim else None

    # 1. copy, one thread per card (cards in different readers copy at the same time)
    copied: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(cards))) as ex:
        for r in ex.map(lambda c: copy_card(c, target, done, progress), cards):
            copied += r
    incoming = find_videos(target / INCOMING_DIR) if (target / INCOMING_DIR).is_dir() else []
    if not incoming:
        print("새로 가져올 파일이 없습니다 (이미 가져온 파일은 건너뜀: " + IMPORT_LOG + ").")
        return 0

    # 2. analyse the new files together with the date folders they may join
    days = {d for p in incoming if (d := _date_folder(p))}
    files = list(incoming)
    for day in sorted(days):
        if (target / day).is_dir():
            files += find_videos(target / day)
    rep, data = build_report(target, args.stored_utc_offset, progress, files=files)
    existing = assign_import_folders(rep, target)

    # 3. place: rename inside TARGET (same drive, no second copy)
    moves = plan_organize(rep, target)
    errors = check_moves(moves, target)
    if errors:
        print("정리 중단 (복사한 파일은 " + INCOMING_DIR + "/ 에 그대로 있음):\n  " + "\n  ".join(errors), file=sys.stderr)
        return 2
    apply_moves(moves, target)
    mapping = {m["from"]: m["to"] for m in moves}
    for e in _entries(rep):
        e["file"] = mapping.get(e["file"], e["file"])
    days = {s["base"] for s in rep["sessions"]} | {k["base"] for k in rep["skipped"]}
    _drop_empty_sessions(target, days)
    with open(target / IMPORT_LOG, "a", encoding="utf-8") as log:
        for c in copied:
            c["file"] = mapping.get(c["staged"], c["staged"])
            c["imported_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            log.write(json.dumps(c, ensure_ascii=False) + "\n")

    # 4. session files (+ cut videos), one report per date folder
    files_of: dict[str, list[str]] = {}
    for sd in data:
        trimmed = trim_session(target, sd, ffmpeg, progress) if ffmpeg else None
        j = write_session_files(target, sd, trimmed, progress, timecode=True)
        sd.info["sync_json"] = j.relative_to(target).as_posix()
        files_of.setdefault(sd.info["base"], []).append(sd.info["sync_json"])
    for day in sorted(days):
        sub = dict(rep, sessions=[s for s in rep["sessions"] if s["base"] == day],
                   skipped=[k for k in rep["skipped"] if k["base"] == day], session_files=files_of.get(day, []))
        sub["serials"] = sorted({x for s in sub["sessions"] for x in s["serials"]} |
                                {k["serial"] for k in sub["skipped"] if k.get("serial")})
        (target / day).mkdir(exist_ok=True)
        (target / day / "sync_report.json").write_text(json.dumps(sub, ensure_ascii=False, indent=2), encoding="utf-8")
    notes = update_cameras(target, rep, existing)

    if not args.quiet:
        print(summary(rep))
        print(f"\n가져옴: MP4 {len(copied)}개 -> {target}")
        for s in rep["sessions"]:
            print(f"  {s['folder']}  카메라 {s['camera_count']}대  {', '.join(s['serials'])}")
        for k in rep["skipped"]:
            print(f"  {mapping.get(k['file'], k['file'])}  (시각 데이터 없음)")
    for n in notes:
        print("※ " + n)
    print("SD 카드의 원본은 그대로 두었습니다 (복사만 함).")
    return 0


def summary(rep: dict) -> str:
    lines = []
    for s in rep["sessions"]:
        lines.append(f"\n세션 {s['folder']}: 공통 시작 {s['common_start_pc_local']}  "
                     f"공통 길이 {s['common_duration_s']:.1f}s  카메라 {s['camera_count']}대  기준 {s['reference']}")
        for c in s["cameras"]:
            f = c["files"][0]
            lines.append(f"  {c['serial']:<16} 시작 {c['start_offset_ms']:+8.1f} ms  "
                         f"자를 프레임 {f['trim_start_frames']!s:>4}  편차 {f['spread_ms']:5.1f} ms  "
                         f"파일 {len(c['files'])}개 ({f['file']}{' …' if len(c['files']) > 1 else ''})")
    if rep["serials"]:
        lines.append("\n카메라 시리얼: " + ", ".join(rep["serials"]))
    for k in rep["skipped"]:
        lines.append(f"건너뜀: {k['file']}: {k['reason']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Osmo 녹화 파일 동기화 리포트 (osmo-ctl 시각 송신 기반, 앱 로그 불필요)")
    ap.add_argument("source", type=Path, nargs="*",
                    help="MP4 폴더 (평면 또는 카메라별 하위 폴더). --import 에서는 SD 카드 경로 (생략하면 자동으로 찾음)")
    ap.add_argument("-o", "--output", type=Path, help="JSON 리포트 경로 (기본: SOURCE/sync_report.json)")
    ap.add_argument("--stored-utc-offset", type=float, default=DEFAULT_STORED_UTC_OFFSET_H, metavar="HOURS",
                    help="카메라에 저장된 시각 - UTC (기본 -1: osmo-ctl 송신 규칙)")
    ap.add_argument("-q", "--quiet", action="store_true", help="요약 출력 생략")
    ap.add_argument("--organize", action="store_true",
                    help="파일을 S<nn>_<시작시각>/S<nn>_<시리얼>_... 로 정리할 계획 출력 (옮기지 않음)")
    ap.add_argument("--apply", action="store_true", help="--organize 계획대로 실제로 옮김")
    ap.add_argument("--undo", action="store_true",
                    help="리포트(-o 또는 SOURCE/sync_report.json)에 기록된 정리를 되돌림")
    ap.add_argument("--trim", action="store_true",
                    help="세션마다 카메라별로 맞춘 영상을 <세션 폴더>/synced/ 에 만듦 (ffmpeg 필요, 재인코딩 없음)")
    ap.add_argument("--timecode", action="store_true",
                    help="영상 파일의 타임코드·생성 시각을 첫 프레임의 PC 시각으로 바꿈 (파일을 직접 수정, "
                         "재인코딩 없음). --import 는 사본에 항상 적용")
    ap.add_argument("--ffmpeg", metavar="PATH", help="ffmpeg 실행 파일 (기본: PATH에서 찾음)")
    ap.add_argument("--scan", action="store_true", help="연결된 SD 카드(DCIM 폴더에 MP4가 있는 드라이브) 목록")
    ap.add_argument("--mount", action="store_true",
                    help="Linux: 마운트되지 않은 SD 카드를 읽기 전용으로 마운트한 뒤 --scan/--import (udisksctl)")
    ap.add_argument("--import", dest="import_to", type=Path, metavar="TARGET",
                    help="SD 카드의 영상을 TARGET/<날짜>/S<nn>_<시작시각>/ 로 복사·정리 (카드는 건드리지 않음)")
    args = ap.parse_args(argv)
    if args.apply and not args.organize:
        ap.error("--apply는 --organize와 함께 사용합니다")
    progress = (lambda m: None) if args.quiet else (lambda m: print(m, file=sys.stderr))
    if args.mount:
        parts = unmounted_cards()
        for m in mount_cards(parts) if parts else ["마운트할 SD 카드가 없습니다 (모두 마운트됨 또는 카드 없음)."]:
            print(m)
    if args.import_to:
        try:
            return run_import(args, progress)
        except FileNotFoundError as e:
            print(e, file=sys.stderr)
            return 2
    if args.scan:
        cards = cards_at(args.source) if args.source else find_cards()
        print(card_summary(cards) if cards else "SD 카드가 없습니다 (DCIM 폴더에 MP4가 있는 드라이브).")
        if not args.source and (hint := card_hint()):
            print(hint)
        return 0 if cards else 1
    if len(args.source) != 1:
        ap.error("SOURCE 폴더 하나를 지정하세요 (SD 카드에서 가져오기는 --scan / --import)")

    src = args.source[0].expanduser().resolve()
    if not src.exists():
        print(f"경로가 없습니다: {src}", file=sys.stderr)
        return 2
    out = args.output or ((src if src.is_dir() else src.parent) / "sync_report.json")
    if args.undo:
        return undo(out, src, args.quiet)
    if (args.organize or args.trim) and not src.is_dir():
        print("--organize/--trim은 폴더에만 사용합니다", file=sys.stderr)
        return 2
    ffmpeg = None
    if args.trim:
        try:
            ffmpeg = find_ffmpeg(args.ffmpeg)
        except FileNotFoundError as e:
            print(e, file=sys.stderr)
            return 2
    rep, data = build_report(src, args.stored_utc_offset, progress=progress)
    if not args.quiet:
        print(summary(rep))
    code = 0 if rep["sessions"] else 1
    prev_moves: list[dict] = []
    try:
        prev = json.loads(out.read_text(encoding="utf-8")).get("organize") or {}
        if prev.get("applied"):
            # Moves whose file is still where they put it (the report may come from the
            # same folder seen from another OS: D:\\x vs /mnt/d/x).
            prev_moves = [m for m in prev["moves"] if (src / m["to"]).exists()]
    except (OSError, ValueError, KeyError):
        pass
    if prev_moves:
        rep["organize"] = {"applied": True, "source": str(src), "moves": prev_moves}
    if args.organize:
        moves = plan_organize(rep, src)
        errors = check_moves(moves, src)
        mp4s = [m for m in moves if m["from"].lower().endswith(".mp4")]
        print(f"\n정리 계획: MP4 {len(mp4s)}개 (부속 파일 포함 {len(moves)}개)")
        for m in mp4s:
            print(f"  {m['from']}  ->  {m['to']}")
        if not moves:
            print("  옮길 파일 없음 (이미 정리됨)")
        if errors:
            print("정리 중단 (아무것도 옮기지 않음):\n  " + "\n  ".join(errors), file=sys.stderr)
            code = 2
        elif moves and args.apply:
            apply_moves(moves, src)
            mapping = {m["from"]: m["to"] for m in moves}
            for e in _entries(rep):
                e["file"] = mapping.get(e["file"], e["file"])
            rep["organize"] = {"applied": True, "source": str(src),
                               "applied_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                               "moves": compose_moves(prev_moves, moves)}
            print(f"{len(moves)}개 파일을 옮겼습니다. 되돌리기: --undo")
        elif moves:
            print("옮기지 않았습니다. 실제로 옮기려면 --apply 를 추가하세요.")
    if rep.get("organize"):
        _mark_originals(rep, rep["organize"]["moves"])
    if src.is_dir() and code != 2:
        # Per session: Snn_sync.json (files on the session timeline) + Snn_gps.csv, and with
        # --trim the cut videos. After the moves, so the paths are the final ones.
        rep["session_files"] = []
        for sd in data:
            trimmed = trim_session(src, sd, ffmpeg, progress) if ffmpeg else None
            j = write_session_files(src, sd, trimmed, progress, timecode=args.timecode)
            rep["session_files"].append(j.relative_to(src).as_posix())
            sd.info["sync_json"] = rep["session_files"][-1]
        if not args.quiet and data:
            print(f"\n세션 파일 ({'맞춘 영상 포함' if ffmpeg else '영상 그대로'}):")
            for j in rep["session_files"]:
                print(f"  {j}  (+ {Path(j).name.replace('_sync.json', '_gps.csv')})")
    out.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.quiet:
        print(f"\n리포트: {out}")
    return code


if __name__ == "__main__":
    sys.exit(main())

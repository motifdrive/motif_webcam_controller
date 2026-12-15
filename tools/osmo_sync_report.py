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
    python3 osmo_sync_report.py SOURCE [-o report.json] [--organize [--apply]] [--trim [--ffmpeg PATH]]
    python3 osmo_sync_report.py SOURCE [-o report.json] --undo

SOURCE: a folder with all MP4 files (flat), or with one sub-folder per camera
(any names, any depth). LRF proxy files are ignored.

--organize prints a plan to move the files into
    S<nn>_<common start, local>/S<nn>_<serial>_<DJI time>_<no>.MP4
their LRF proxies into _unsynced/lrf/ (a session folder holds only what is shared)
and files without time marks into _unsynced/<serial>_<original name>. Add --apply to move; nothing moves if any target already exists.
The moves are kept in the report; --undo puts the files back.

Per session it writes <session folder>/Snn_sync.json (every file on the session
timeline: session frame 0 = the same moment in all cameras; file frame = session
frame - first_session_frame) and Snn_gps.csv (one row per second: the GPS/RTK
values osmo-ctl pushed, read out of the videos).

--trim also cuts, per camera, one video from session frame 0 to the end of the
common range into <session folder>/synced/ (split files joined; no re-encoding,
frame exact through an MP4 edit list; needs ffmpeg) and points Snn_sync.json at
them. The trimmed videos carry no DJI metadata: use Snn_gps.csv.

Requirements: Python 3.11+ (3.12 recommended), standard library only (no pip).

Accuracy: offsets between cameras are typically within one frame (8-17 ms at
60 fps). The absolute PC time of a frame is later than the true PC time by the
BLE delivery delay of the push (tens of ms) and is only as good as the PC clock.
"""

from __future__ import annotations

import argparse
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

TOOL_VERSION = "1.0"
MIN_EVENTS = 5
# osmo-ctl pushes hour = UTC + 8 (DJI demo convention); the camera stores the
# pushed hour - 9, i.e. stored time = UTC - 1 h. Change with --stored-utc-offset.
DEFAULT_STORED_UTC_OFFSET_H = -1.0
ABS_SPREAD_WARN_MS = 50.0  # absolute fit worse than this: the recording PC clock was stepped
SESSION_GAP_S = 3.0
SYNCED_DIR = "synced"       # <session folder>/synced/: trimmed videos (--trim)       # files closer than this (in PC time) belong to one session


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


def _read_moov(f: BinaryIO) -> bytes:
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
            f.seek(off)
            return f.read(sz)
        if sz < 8:
            break
        off += sz
    raise ValueError("MP4 moov box 없음 (MP4가 아니거나 녹화가 정상 종료되지 않음)")


def read_meta_track(path: Path) -> tuple[list[bytes], list[float]] | None:
    """Samples and presentation times (s) of the djmd track."""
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
            for chunk, base in enumerate(offsets, start=1):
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


def build_report(src: Path, stored_offset_h: float,
                 progress=lambda msg: None) -> tuple[dict, list[SessionData]]:
    skipped, placed = [], []
    for path in find_videos(src):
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
            "cameras": cams,
        })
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


def _core_name(stem: str, label: str) -> str:
    """Recording time + number from the DJI name (DJI_20261215154738_0001_D -> 20261215154738_0001);
    a name this tool already gave keeps its core, so a second run gives the same name."""
    m = re.search(r"(\d{14}_\d{4})", stem)
    if m:
        return m.group(1)
    return re.sub(rf"^S\d+_{re.escape(label)}_", "", stem)


def _sidecars(mp4: Path) -> list[Path]:
    """Files next to the MP4 with the same stem (LRF proxy, ...)."""
    return sorted(p for p in mp4.parent.iterdir()
                  if p.is_file() and p != mp4 and p.stem == mp4.stem and not p.name.startswith("._"))


def plan_organize(rep: dict, src: Path) -> list[dict]:
    """Moves (paths relative to src) that put the files into
    S<nn>_<common start>/S<nn>_<serial>_<DJI time>_<no>.<ext>, unsynced files into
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
            label = _safe(c["serial"])
            for f in c["files"]:
                core = _core_name(Path(f["file"]).stem, label)
                add(f["file"], Path(s["folder"]), f"{tag}_{label}_{core}", Path(UNSYNCED_DIR) / LRF_DIR)
    for k in rep["skipped"]:
        label = _safe(k.get("serial") or "unknown")
        stem = Path(k["file"]).stem
        add(k["file"], Path(UNSYNCED_DIR), stem if stem.startswith(label + "_") else f"{label}_{stem}")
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


def write_session_files(src: Path, sd: SessionData, trimmed: dict[str, Path] | None) -> Path:
    """<session folder>/Snn_sync.json + Snn_gps.csv. trimmed: serial -> synced video made by
    --trim in this run; without it, synced videos of an earlier --trim are kept if present."""
    info = sd.info
    tag = f"S{info['session']:02d}"
    folder = src / info["folder"]
    folder.mkdir(exist_ok=True)
    json_path, csv_path = folder / f"{tag}_sync.json", folder / f"{tag}_gps.csv"

    rows = gps_rows(sd)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(GPS_COLUMNS))
        w.writeheader()
        w.writerows(rows)

    if trimmed is None:                      # keep an earlier --trim if its videos still exist
        try:
            old = json.loads(json_path.read_text(encoding="utf-8"))
            if old.get("trimmed"):
                prev = {c["serial"]: folder / c["files"][0]["file"] for c in old["cameras"]}
                if set(prev) == set(sd.cams) and all(p.exists() for p in prev.values()):
                    trimmed = prev
        except (OSError, ValueError, KeyError, IndexError):
            pass

    cams = []
    for serial in sorted(sd.cams):
        originals = []
        for i, (p, first, e) in enumerate(sorted(sd.cams[serial], key=lambda x: x[1])):
            f = {"file": _rel(src / e["file"], folder), "first_session_frame": first}
            if i == 0:
                f["skip_frames"] = max(0, -first)
            f["frames"] = p.video.frames
            originals.append(f)
        cam = {"serial": serial, "model": sd.cams[serial][0][0].video.model}
        if trimmed:
            cam["files"] = [{"file": _rel(trimmed[serial], folder), "first_session_frame": 0, "skip_frames": 0,
                             "frames": sd.frames}]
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
        "trimmed": bool(trimmed),
        "how_to_use": [
            "Session frame 0 is the same moment in every camera (the moment the last camera started).",
            "To align the videos: skip the first skip_frames frames of each camera's first file; "
            "after that, frame k of every camera shows the same moment.",
            "Frame in a video file = session frame - first_session_frame of that file "
            "(works for every file, also the later parts of a split recording).",
            "trimmed = true: files are the cut videos (they start at session frame 0 and are all "
            f"{sd.frames} frames long); the camera files they were cut from are in original_files.",
            f"GPS: {csv_path.name}, one row per second from session frame 0. The cameras store in every "
            "frame the GPS/RTK values osmo-ctl sent them while recording; this file is that data, "
            "read out of the videos (the same for every camera). Trimmed videos no longer carry it.",
            "Paths are relative to this file.",
        ],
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


def concat_list(files: list[tuple[Placed, int, dict]], src: Path, fps: float, start: float) -> str:
    """ffmpeg concat list of one camera's split parts (sorted by first_session_frame), cut to
    start at file time `start` of the first part.

    The cut is an inpoint, not -ss: the concat demuxer seeks to the key frame after the
    target (it skipped up to a GOP in tests); with an inpoint and -copyts the frames from
    the key frame before get negative times and the MP4 edit list hides them. Every part
    but the last gets the duration up to the next part's first frame, so the next part
    starts at its own session time: a camera can drop a few frames at a split (one camera
    lost 3), and simply joining the parts would shift everything after the split by that
    much. Missing frames become a gap in the timestamps (players hold the last frame).
    A part that overlaps the next one also gets an outpoint there."""
    out = []
    for i, (_, first, e) in enumerate(files):
        out.append("file '" + str((src / e["file"]).resolve()).replace("'", r"'\''") + "'\n")
        skip = start if i == 0 else 0.0
        if skip > 0:
            out.append(f"inpoint {skip:.6f}\n")
        if i + 1 < len(files):
            end = (files[i + 1][1] - first) / fps         # file time of the next part's first frame
            out.append(f"duration {end - skip:.6f}\n")   # counted from the inpoint
            if files[i + 1][1] - first < e["frames"]:
                out.append(f"outpoint {end - 0.5 / fps:.6f}\n")  # half a frame early: exclusive
    return "".join(out)


def trim_session(src: Path, sd: SessionData, ffmpeg: str, progress=lambda m: None) -> dict[str, Path]:
    """One video per camera from session frame 0 to the end of the common range: the
    camera's files joined (split recordings) and cut without re-encoding. The cut lands
    between key frames (one per second), so ffmpeg keeps the frames from the key frame
    before and writes an MP4 edit list that starts playback at the exact frame."""
    folder = src / sd.info["folder"] / SYNCED_DIR
    folder.mkdir(parents=True, exist_ok=True)
    tag = f"S{sd.info['session']:02d}"
    out: dict[str, Path] = {}
    for serial in sorted(sd.cams):
        files = sorted(sd.cams[serial], key=lambda x: x[1])
        # ffmpeg keeps the frames whose time is >= start and < start + dur: start just
        # before the first session frame, end just before the frame after the last one.
        start = max(0.0, -files[0][1] / sd.fps - 0.0005)
        dur = sd.frames / sd.fps - 0.001
        dst = folder / f"{tag}_{_safe(serial)}.MP4"
        tmp = dst.with_name(dst.stem + ".part.mp4")
        cmd = [ffmpeg, "-v", "error", "-y"]
        lst = None
        if len(files) > 1:
            lst = folder / f".{tag}_{_safe(serial)}_concat.txt"
            lst.write_text(concat_list(files, src, sd.fps, start), encoding="utf-8")
            cmd += ["-f", "concat", "-safe", "0", "-i", str(lst), "-copyts"]
        else:
            cmd += ["-ss", f"{start:.6f}", "-i", str(src / files[0][2]["file"])]
        cmd += ["-t", f"{dur:.6f}", "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", str(tmp)]
        progress(f"자르는 중: {dst.relative_to(src).as_posix()}")
        try:
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"ffmpeg 실패 ({dst.name}): {r.stderr.strip()[-500:]}")
            os.replace(tmp, dst)
        finally:
            if lst:
                lst.unlink(missing_ok=True)
            tmp.unlink(missing_ok=True)
        out[serial] = dst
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


def summary(rep: dict) -> str:
    lines = []
    for s in rep["sessions"]:
        lines.append(f"\n세션 {s['session']}: 공통 시작 {s['common_start_pc_local']}  "
                     f"공통 길이 {s['common_duration_s']:.1f}s  기준 {s['reference']}")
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
    ap.add_argument("source", type=Path, help="MP4 폴더 (평면 또는 카메라별 하위 폴더)")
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
    ap.add_argument("--ffmpeg", metavar="PATH", help="ffmpeg 실행 파일 (기본: PATH에서 찾음)")
    args = ap.parse_args(argv)
    if args.apply and not args.organize:
        ap.error("--apply는 --organize와 함께 사용합니다")

    src = args.source.expanduser().resolve()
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
    progress = (lambda m: None) if args.quiet else (lambda m: print(m, file=sys.stderr))
    rep, data = build_report(src, args.stored_utc_offset,
                       progress=progress)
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
            j = write_session_files(src, sd, trimmed)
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

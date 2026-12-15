"""Align recordings of several cameras using the time/GPS data we pushed.

We push the PC system time (and the RTK position when there is a fix) to all
cameras at once, aligned to whole seconds of the system clock; the camera stores
the latest received value with every video frame (djmd track). The first frame
that shows a new value marks when that push arrived:

- second events: the stored time string changes (every second, also without GPS)
- position events: the stored position changes (only with a GPS fix, every push)

Between cameras the same event shows up at slightly different video times; their
difference is the offset of the recordings. This needs only the videos.
With the push log (logs/gps_push_*.csv) the events are also placed on the PC
system clock, giving the system time of each video's first frame.

Cameras are identified by the serial number stored in the video. Results are
kept in logs/align.jsonl, so SD cards can be read one after another.
"""

from __future__ import annotations

import csv
import json
import statistics
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from .djmd import VideoGps

MIN_POINTS = 5


# ------------------------------------------------------------------ events
def video_events(video: VideoGps) -> dict[str, float]:
    """Event key -> video time (s) of the first frame showing it."""
    events: dict[str, float] = {}
    prev_time = prev_pos = None
    for fr in video.frames:
        ts = fr.time_str
        pos = (round(fr.lat * 1e7), round(fr.lon * 1e7))
        if ts and prev_time is not None and ts != prev_time:
            events.setdefault(f"S|{ts}", round(fr.t, 5))
        if pos != (0, 0) and prev_pos is not None and pos != prev_pos:
            events.setdefault(f"P|{pos[0]}|{pos[1]}|{ts}", round(fr.t, 5))
        prev_time, prev_pos = ts, pos
    return events


# The camera stores the pushed hour minus 9 (pushed = UTC + 8, so stored = UTC - 1).
STORED_HOUR_SHIFT = -9


def _mmss(time_str: str) -> tuple[int, int, int] | None:
    """(hour % 24, minute, second) of a stored time string. Without the hour a
    time-only recording would match the same mm:ss of every other hour in the logs."""
    try:
        return int(time_str[11:13]) % 24, int(time_str[14:16]), int(time_str[17:19])
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ push log
@dataclass
class PushLog:
    seconds: dict[tuple[int, int, int], list[float]] = field(default_factory=dict)  # (hh, mm, ss) -> pc times
    positions: dict[tuple[int, int, int, int, int], list[float]] = field(default_factory=dict)

    def candidates(self, key: str) -> list[float]:
        kind, *rest = key.split("|")
        if kind == "S":
            mmss = _mmss(rest[0])
            return self.seconds.get(mmss, []) if mmss else []
        mmss = _mmss(rest[2])
        if not mmss:
            return []
        lat, lon = int(rest[0]), int(rest[1])
        out = []
        for dl in (-1, 0, 1):             # int() vs round() of the stored double
            for dn in (-1, 0, 1):
                out += self.positions.get((lat + dl, lon + dn, *mmss), [])
        return out


def load_pushes(csv_paths: list[Path]) -> PushLog:
    """The first push of every second and every pushed position, with the PC time sent."""
    log = PushLog()
    for p in csv_paths:
        prev = None
        with p.open(newline="") as f:
            for r in csv.DictReader(f):
                try:
                    pc = float(r["pc_time"])
                    hms = int(r["hour_minute_second"])
                    mmss = ((hms // 10000 + STORED_HOUR_SHIFT) % 24, hms // 100 % 100, hms % 100)
                    lat = int(r["lat_e7"]) if r.get("lat_e7") else int(float(r["lat"]) * 1e7)
                    lon = int(r["lon_e7"]) if r.get("lon_e7") else int(float(r["lon"]) * 1e7)
                except (KeyError, ValueError, TypeError):
                    continue
                if (r.get("year_month_day"), hms) != prev:
                    log.seconds.setdefault(mmss, []).append(pc)
                    prev = (r.get("year_month_day"), hms)
                if (lat, lon) != (0, 0):
                    log.positions.setdefault((lat, lon, *mmss), []).append(pc)
    return log


def _fit(points: list[tuple[float, float]]) -> tuple[float, float, list[float]]:
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in points) / sxx if sxx else 1.0
    icpt = my - slope * mx
    return slope, icpt, [y - (slope * x + icpt) for x, y in points]


def place_on_pc_clock(events: dict[str, float], log: PushLog) -> tuple[float, float, float, int] | None:
    """(PC time of frame 0, slope, residual s, points) or None when the log does not match.

    The same hh:mm:ss (and position) repeats every day and across replays, so the
    match is anchored by voting for the most common offset first."""
    cands = {k: log.candidates(k) for k in events}
    votes: dict[int, int] = {}
    for k, t in events.items():
        for b in {round((c - t) * 2) for c in cands[k]}:     # 0.5 s bins
            votes[b] = votes.get(b, 0) + 1
    if not votes:
        return None
    slope, icpt = 1.0, max(votes, key=votes.get) / 2
    points: list[tuple[float, float]] = []
    for tol in (1.5, 0.5):                 # pick nearest candidates, fit, pick again tighter
        points = []
        for k, t in events.items():
            pred = icpt + slope * t
            near = [c for c in cands[k] if abs(c - pred) <= tol]
            if near:
                points.append((t, min(near, key=lambda c: abs(c - pred))))
        if len(points) < MIN_POINTS:
            return None
        slope, icpt, _ = _fit(points)
    for _ in range(3):                     # drop outliers (a push delayed by a busy link) and refit
        slope, icpt, res = _fit(points)
        sd = statistics.pstdev(res)
        keep = [p for p, r in zip(points, res) if abs(r) <= max(3 * sd, 0.005)]
        if len(keep) == len(points) or len(keep) < MIN_POINTS:
            break
        points = keep
    slope, icpt, res = _fit(points)
    return icpt, slope, statistics.pstdev(res), len(points)


# ------------------------------------------------------------------ per video
@dataclass
class Alignment:
    file: str
    serial: str | None
    model: str | None
    fps: float
    duration_s: float
    frames_with_position: int
    events: dict                        # event key -> video time
    frame0_pc: float | None = None      # PC system time (epoch s) of the first frame
    slope: float | None = None          # PC seconds per video second
    residual_ms: float | None = None
    pc_points: int = 0

    @property
    def end_pc(self) -> float | None:
        return None if self.frame0_pc is None else self.frame0_pc + (self.slope or 1) * self.duration_s


def align_video(video: VideoGps, log: PushLog | None) -> Alignment:
    if not video.frames:
        raise ValueError(f"{video.path.name}: 시각/GPS 데이터가 없습니다 (녹화 중 카메라로 전송이 없었음)")
    events = video_events(video)
    if len(events) < MIN_POINTS:
        raise ValueError(f"{video.path.name}: 시각 변화가 {len(events)}개뿐이라 정렬할 수 없습니다 (녹화가 너무 짧음)")
    dts = [b.t - a.t for a, b in zip(video.frames, video.frames[1:]) if b.t > a.t]
    fps = 1 / statistics.median(dts) if dts else 0.0
    a = Alignment(str(video.path), video.serial, video.model, round(fps, 3), round(video.duration, 3),
                  sum(1 for f in video.frames if (f.lat, f.lon) != (0.0, 0.0)), events)
    placed = place_on_pc_clock(events, log) if log else None
    if placed:
        a.frame0_pc, a.slope, res, a.pc_points = placed
        a.residual_ms = round(res * 1000, 1)
    return a


# ------------------------------------------------------------------ store / report
def load_store(path: Path) -> list[Alignment]:
    if not path.is_file():
        return []
    out = {}
    for line in path.read_text().splitlines():
        try:
            a = Alignment(**json.loads(line))
        except (TypeError, ValueError):
            continue
        out[(a.serial, Path(a.file).name)] = a
    return list(out.values())


def save_store(path: Path, items: list[Alignment]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(asdict(a)) + "\n" for a in items))


@dataclass
class Offset:
    lead_s: float       # this video shows the same moment this much later (it started earlier)
    spread_ms: float    # half the interquartile range of the per-event differences
    common: int         # events seen in both


def relative_offset(a: Alignment, ref: Alignment) -> Offset | None:
    """Offset of `a` against `ref` from the events both recorded (no PC clock involved)."""
    ea, er = a.events or {}, ref.events or {}
    diffs = sorted(ea[k] - er[k] for k in ea.keys() & er.keys())
    if len(diffs) < MIN_POINTS:
        return None
    q = statistics.quantiles(diffs, n=4)
    return Offset(statistics.median(diffs), (q[2] - q[0]) / 2 * 1000, len(diffs))


def overlapping(group_of: Alignment, items: list[Alignment]) -> list[Alignment]:
    """Recordings sharing events with `group_of` (one per camera: the one sharing most)."""
    best: dict[str | None, tuple[int, Alignment]] = {}
    keys = (group_of.events or {}).keys()
    for a in items:
        n = len(keys & (a.events or {}).keys())
        if n >= MIN_POINTS and (a.serial not in best or n > best[a.serial][0]):
            best[a.serial] = (n, a)
    return [a for _, a in best.values()]


def _clock(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M:%S.%f")[:-3]


def format_single(a: Alignment) -> str:
    n_sec = sum(1 for k in a.events if k.startswith("S|"))
    head = (f"{a.serial or '?'} {Path(a.file).name}  ({a.duration_s:.2f}s, {a.fps:.2f}fps, "
            f"초 변화 {n_sec}개, 위치 기록 프레임 {a.frames_with_position}개)")
    if a.frame0_pc is None:
        return head + "\n  PC 기준 시각: 맞는 전송 로그(gps_push CSV)가 없어 계산하지 않음"
    warn = "" if abs((a.slope or 1) - 1) < 0.01 else "  ※ PC 시계와 영상 시간의 진행 속도가 다름 (PC 시계 확인)"
    return (head + f"\n  프레임 0 = PC {_clock(a.frame0_pc)}   끝 = PC {_clock(a.end_pc)}"
            f"   (변화 {a.pc_points}개, 오차 {a.residual_ms} ms, 기울기 {a.slope:.4f}){warn}")


def format_group(group: list[Alignment]) -> str:
    if len(group) < 2:
        return "같은 시간대에 녹화된 다른 카메라 결과가 아직 없습니다 (다른 카메라 SD로 다시 실행하면 비교됩니다)."
    # Lead of each camera against the first; the reference is the camera that started last.
    leads = {}
    for c in group:
        o = relative_offset(c, group[0])
        leads[id(c)] = o.lead_s if o else 0.0
    ref = min(group, key=lambda c: leads[id(c)])
    lines = [f"카메라 {len(group)}대 정렬 (기준: 가장 늦게 시작한 {ref.serial}; 같은 이벤트가 영상에 나타난 시점끼리 비교)",
             f"  {'카메라':16s} {'시작 차이':>10s} {'앞에서 자를 프레임':>16s} {'편차':>8s} {'공통':>5s}  프레임 0 (PC)"]
    for c in sorted(group, key=lambda c: -leads[id(c)]):
        o = relative_offset(c, ref) if c is not ref else Offset(0.0, 0.0, len(c.events))
        if o is None:
            lines.append(f"  {c.serial or '?':16s} 공통 이벤트가 부족해 비교 불가   {Path(c.file).name}")
            continue
        pc = _clock(c.frame0_pc) if c.frame0_pc is not None else "-"
        lines.append(f"  {c.serial or '?':16s} {o.lead_s * 1000:+9.1f}ms {round(o.lead_s * c.fps):>16d}"
                     f" {o.spread_ms:6.1f}ms {o.common:>5d}  {pc:12s}  {Path(c.file).name}")
    lines.append("  ('앞에서 자를 프레임'만큼 각 영상 앞부분을 자르면 같은 순간부터 시작합니다."
                 " 편차 = 이벤트별 차이의 사분위 범위/2)")
    return "\n".join(lines)

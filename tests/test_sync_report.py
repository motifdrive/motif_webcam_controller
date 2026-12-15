"""tools/osmo_sync_report.py: placing split recordings on one session timeline."""
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from osmo_sync_report import Placed, Video, concat_list, place_session  # noqa: E402

FPS = 59.94
T0 = 1_800_000_000.0          # PC epoch seconds


def make_part(serial: str, name: str, frame0: float, frames: int, abs_error: float = 0.0,
              delay: float = 0.03) -> Placed:
    """A file whose first frame is at true PC time frame0. Every whole PC second S inside
    it shows up (after the BLE delay) at the first frame at or after S + delay. The file's
    absolute fit is off by abs_error (a PC clock step)."""
    dur = frames / FPS
    seconds = {}
    for s in range(math.ceil(frame0), math.floor(frame0 + dur - delay)):
        k = math.ceil((s + delay - frame0) * FPS - 1e-9)
        if 0 < k < frames:
            seconds[str(s)] = round(k / FPS, 5)
    v = Video(Path(name), serial=serial, fps=FPS, duration=dur, frames=frames, frames_with_time=frames,
              seconds=seconds)
    return Placed(v, frame0 + abs_error, 0.0, len(seconds), "seconds")


def frames_off(p: Placed, true_frame0: float) -> float:
    return (p.frame0 - true_frame0) * FPS


def test_split_parts_placed_through_other_cameras_despite_pc_clock_step():
    # Like the 40 min test: cameras split at different times (different bitrates), camera A
    # drops 3 frames at its split, and the PC clock was stepped, so every part 2 has an
    # absolute fit 0.5 s early.
    truth, group = {}, []
    for serial, start, n1, n2, drop in (("A", 0.30, 6000, 2000, 3), ("B", 0.10, 5500, 2600, 0),
                                        ("C", 0.40, 6300, 1800, 0)):
        f1 = T0 + start
        f2 = f1 + (n1 + drop) / FPS
        p1 = make_part(serial, f"{serial}1.MP4", f1, n1)
        p2 = make_part(serial, f"{serial}2.MP4", f2, n2, abs_error=-0.5)
        truth.update({p1.video.path.name: f1, p2.video.path.name: f2})
        group += [p1, p2]
    placed = place_session(group)
    assert len(placed) == 6
    for p in placed:
        assert abs(frames_off(p, truth[p.video.path.name])) <= 1, p.video.path.name
    by_name = {p.video.path.name: p for p in placed}
    assert by_name["C1.MP4"].method == "seconds"          # first file of the camera that started last
    assert all(p.method.startswith("paired:") for n, p in by_name.items() if n != "C1.MP4")
    # the part 2 files sit right after part 1 (+ the dropped frames), not 30 frames early
    gap_a = (by_name["A2.MP4"].frame0 - by_name["A1.MP4"].end) * FPS
    assert abs(gap_a - 3) <= 1


def test_part_without_shared_marks_continues_previous_part():
    p1 = make_part("A", "A1.MP4", T0, 3000)
    p2 = make_part("A", "A2.MP4", T0 + 3000 / FPS, 1000, abs_error=-0.5)
    placed = {p.video.path.name: p for p in place_session([p1, p2])}
    assert placed["A1.MP4"].method == "seconds"
    assert placed["A2.MP4"].method == "chained:A1.MP4"
    assert placed["A2.MP4"].frame0 == placed["A1.MP4"].end


def test_concat_list_keeps_session_time_of_each_part(tmp_path):
    # Checked against ffmpeg 9 on clips like the camera's (HEVC-like GOP of 60, no B
    # frames): with -copyts every output frame lands on its session time.
    entry = lambda name, frames: {"file": name, "frames": frames}  # noqa: E731
    files = [(None, -20, entry("a1.MP4", 1000)), (None, 983, entry("a2.MP4", 500)),  # 3 frames dropped
             (None, 1476, entry("a3.MP4", 400))]                                      # overlaps by 7 frames
    start = 20 / FPS - 0.0005
    lines = concat_list(files, tmp_path, FPS, start).splitlines()
    assert lines[0].endswith("a1.MP4'") and lines[1] == f"inpoint {start:.6f}"
    assert lines[2] == f"duration {1003 / FPS - start:.6f}"          # from the inpoint to part 2
    assert lines[3].endswith("a2.MP4'") and lines[4] == f"duration {493 / FPS:.6f}"
    assert lines[5] == f"outpoint {492.5 / FPS:.6f}"
    assert lines[6].endswith("a3.MP4'") and len(lines) == 7

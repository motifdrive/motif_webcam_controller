"""tools/osmo_sync_report.py: placing split recordings on one session timeline."""
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from osmo_sync_report import Placed, Video, lsblk_partitions, place_session, trim_plan  # noqa: E402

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


def test_trim_plan_cuts_each_split_part_on_its_own_session_frames():
    # Camera started 20 frames early; part 2 starts 3 frames after part 1 ends (dropped at
    # the split); part 3 overlaps part 2 by 7 frames; the session ends inside part 3.
    parts = [(-20, 1000), (983, 500), (1476, 400)]
    plan = trim_plan(parts, session_frames=1800)
    assert plan == [
        (0, 20, 980, 0),        # skip 20, keep session frames 0..979
        (1, 0, 493, 983),       # whole part up to the next part's first frame (overlap dropped)
        (2, 0, 324, 1476),      # up to the end of the session
    ]
    # every kept frame keeps its session frame: no part is shifted by the dropped frames
    assert all(first == parts[i][0] + skip for i, skip, _, first in plan)


def test_trim_plan_skips_parts_outside_the_session():
    assert trim_plan([(-500, 400), (-100, 300)], session_frames=150) == [(1, 100, 150, 0)]
    assert trim_plan([(0, 100), (100, 50)], session_frames=100) == [(0, 0, 100, 0)]


def test_lsblk_finds_sd_cards_mounted_or_not():
    # Ubuntu 24.04 (util-linux 2.39): two USB readers (one card automounted, one not),
    # the laptop's own SD slot (mmcblk), the system NVMe disk and an empty reader slot.
    lsblk = """{"blockdevices": [
      {"path": "/dev/nvme0n1", "rm": false, "hotplug": false, "fstype": null, "label": null,
       "mountpoints": [null], "size": "477G", "tran": "nvme", "children": [
         {"path": "/dev/nvme0n1p1", "rm": false, "hotplug": false, "fstype": "vfat", "label": null,
          "mountpoints": ["/boot/efi"], "size": "1G", "tran": null}]},
      {"path": "/dev/sdb", "rm": true, "hotplug": true, "fstype": null, "label": null,
       "mountpoints": [null], "size": "238.3G", "tran": "usb", "children": [
         {"path": "/dev/sdb1", "rm": true, "hotplug": true, "fstype": "exfat", "label": "SD_Card",
          "mountpoints": ["/media/car/SD_Card"], "size": "238.3G", "tran": null}]},
      {"path": "/dev/sdc", "rm": true, "hotplug": true, "fstype": null, "label": null,
       "mountpoints": [null], "size": "238.3G", "tran": "usb", "children": [
         {"path": "/dev/sdc1", "rm": true, "hotplug": true, "fstype": "exfat", "label": "SD_Card",
          "mountpoints": [null], "size": "238.3G", "tran": null}]},
      {"path": "/dev/sdd", "rm": true, "hotplug": true, "fstype": null, "label": null,
       "mountpoints": [null], "size": "0B", "tran": "usb"},
      {"path": "/dev/mmcblk0", "rm": false, "hotplug": false, "fstype": null, "label": null,
       "mountpoints": [null], "size": "119.1G", "tran": null, "children": [
         {"path": "/dev/mmcblk0p1", "rm": false, "hotplug": false, "fstype": "exfat", "label": "SD_Card",
          "mountpoints": [null], "size": "119.1G", "tran": null}]}
    ]}"""
    parts = {p["device"]: p for p in lsblk_partitions(lsblk)}
    assert set(parts) == {"/dev/sdb1", "/dev/sdc1", "/dev/mmcblk0p1"}      # not the EFI partition
    assert parts["/dev/sdb1"]["mounts"] == ["/media/car/SD_Card"]
    assert parts["/dev/sdc1"]["mounts"] == [] and parts["/dev/mmcblk0p1"]["mounts"] == []
    # older lsblk (MOUNTPOINT, no PATH)
    old = """{"blockdevices": [{"name": "sdb", "rm": true, "hotplug": true, "fstype": null, "tran": "usb",
      "mountpoint": null, "children": [{"name": "sdb1", "rm": true, "hotplug": true, "fstype": "exfat",
      "label": "SD_Card", "mountpoint": "/media/car/SD_Card", "size": "238G", "tran": null}]}]}"""
    assert [p["mounts"] for p in lsblk_partitions(old)] == [["/media/car/SD_Card"]]

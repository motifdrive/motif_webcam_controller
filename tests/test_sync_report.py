"""tools/osmo_sync_report.py: placing split recordings on one session timeline."""
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import struct  # noqa: E402
from datetime import datetime  # noqa: E402

from osmo_sync_report import (MP4_EPOCH, Placed, Video, lsblk_partitions, place_session, read_timecode,  # noqa: E402
                              session_file_stem, tc_label, trim_plan, write_timecode)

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


def test_drop_frame_labels_follow_the_wall_clock():
    # 59.94 drop-frame: the first minute of every ten holds all 3600 labels, the others
    # skip ;00-;03, so 1 h = 215784 frames = 01:00:00;00.
    for n, want in [(0, "00:00:00;00"), (3599, "00:00:59;59"), (3600, "00:01:00;04"),
                    (35963, "00:09:59;59"), (35964, "00:10:00;00"), (215784, "01:00:00;00")]:
        assert tc_label(n, 60, True) == want
    assert tc_label(1800, 30, True) == "00:01:00;02"
    assert tc_label(125, 25, False) == "00:00:05:00"


def _box(typ: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + typ + payload


def _mp4_with_timecode(counter: int, created: int) -> bytes:
    """ftyp, mdat (the timecode sample), moov with a video-less tmcd track like the Osmo's."""
    ftyp = _box(b"ftyp", b"isom\0\0\0\0")
    mdat = _box(b"mdat", struct.pack(">I", counter))
    hdr = struct.pack(">BxxxII", 0, created, created)          # version 0, creation, modification
    entry = _box(b"tmcd", bytes(6) + struct.pack(">H", 1) + bytes(4) + struct.pack(">IIIBx", 3, 60000, 1001, 60))
    stsd = _box(b"stsd", struct.pack(">II", 0, 1) + entry)
    stco = _box(b"stco", struct.pack(">III", 0, 1, len(ftyp) + 8))
    stsz = _box(b"stsz", struct.pack(">III", 0, 4, 1))
    trak = _box(b"trak", _box(b"tkhd", hdr + bytes(20)) + _box(b"mdia", _box(b"mdhd", hdr + bytes(12)) + _box(
        b"minf", _box(b"stbl", stsd + stsz + stco))))
    return ftyp + mdat + _box(b"moov", _box(b"mvhd", hdr + bytes(88)) + trak)


def test_timecode_rewritten_in_place(tmp_path):
    path = tmp_path / "a.MP4"
    path.write_bytes(_mp4_with_timecode(1000, MP4_EPOCH + 100))
    size = path.stat().st_size
    tc = read_timecode(path)
    assert (tc.frame, tc.nframes, tc.drop, tc.created, len(tc.headers)) == (1000, 60, True, 100, 3)
    t0 = datetime(2026, 12, 16, 16, 21, 44).timestamp() + 0.090   # 44.090 s (the S03 session start)
    label = write_timecode(path, tc, t0, t0 + 20)
    assert label == "16:21:44;07"                      # as the real camera M of S03
    again = read_timecode(path)
    assert again.label == label and again.created == int(t0)
    assert path.stat().st_size == size and abs(path.stat().st_mtime - (t0 + 20)) < 1
    # a camera starting 610 frames (10.177 s) earlier gets a counter 610 lower
    other = tmp_path / "b.MP4"
    other.write_bytes(_mp4_with_timecode(5, MP4_EPOCH))
    write_timecode(other, read_timecode(other), t0 - 610 / (60000 / 1001), t0)
    assert again.frame - read_timecode(other).frame == 610


def test_session_file_named_by_pc_start():
    e = {"file": "_incoming/82JXM9K00B734T/DJI_20261216162113_0005_D.MP4",
         "frame0_pc_local": "2026-12-16T16:21:33.913+09:00"}
    assert session_file_stem("S03", "82JXM9K00B734T", e) == "S03_82JXM9K00B734T_20261216-162133"
    # a second run, or a file named by an earlier version, gets the same name
    for old in ("S03_82JXM9K00B734T_20261216-162133_0005.MP4", "S01_82JXM9K00B734T_20261216162113_0005.MP4"):
        assert session_file_stem("S03", "82JXM9K00B734T", dict(e, file=old)) == "S03_82JXM9K00B734T_20261216-162133"

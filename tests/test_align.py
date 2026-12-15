"""align: synthetic MP4 with a djmd track whose GPS values come from a push log."""
import csv
import struct

import pytest

from datetime import datetime, timezone

from osmo_ctl.align import align_video, format_group, load_pushes, overlapping, relative_offset
from osmo_ctl.djmd import read_video_gps


# ---------------------------------------------------------------- builders
def _varint(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def _f(fn, wt, payload):
    key = _varint(fn << 3 | wt)
    if wt == 2:
        return key + _varint(len(payload)) + payload
    if wt == 0:
        return key + _varint(payload)
    return key + payload


def djmd_sample(lat, lon, time_str, serial=None):
    pos = _f(1, 0, 1) + _f(2, 1, struct.pack("<d", lat)) + _f(3, 1, struct.pack("<d", lon))
    gps = _f(1, 2, pos) + _f(2, 0, 16273) + _f(6, 2, _f(1, 2, time_str.encode()))
    body = _f(3, 2, _f(4, 2, _f(2, 2, gps)))
    if serial:
        body = _f(1, 2, _f(1, 2, _f(5, 2, serial.encode()) + _f(10, 2, b"DJI OsmoAction5 Pro"))) + body
    return body


def box(typ, payload):
    return struct.pack(">I4s", 8 + len(payload), typ.encode()) + payload


def make_mp4(path, samples, timescale=60000, delta=1001):
    mdat_payload = b"".join(samples)
    ftyp = box("ftyp", b"isom\0\0\0\0isom")
    data_off = len(ftyp) + 8                       # mdat header
    stsd = box("stsd", b"\0\0\0\0" + struct.pack(">I", 1) + box("mett", b"\0" * 8 + b"djmd"))
    stts = box("stts", b"\0\0\0\0" + struct.pack(">III", 1, len(samples), delta))
    stsc = box("stsc", b"\0\0\0\0" + struct.pack(">IIII", 1, 1, len(samples), 1))
    stsz = box("stsz", b"\0\0\0\0" + struct.pack(">II", 0, len(samples))
               + b"".join(struct.pack(">I", len(s)) for s in samples))
    stco = box("stco", b"\0\0\0\0" + struct.pack(">II", 1, data_off))
    stbl = box("stbl", stsd + stts + stsc + stsz + stco)
    mdhd = box("mdhd", b"\0\0\0\0" + struct.pack(">IIII", 0, 0, timescale, len(samples) * delta) + b"\0" * 4)
    trak = box("trak", box("mdia", mdhd + box("minf", stbl)))
    path.write_bytes(ftyp + box("mdat", mdat_payload) + box("moov", trak))


def write_pushes(path, pushes):
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["pc_time", "year_month_day", "hour_minute_second", "has_position", "lat_e7", "lon_e7"])
        for pc, ymd, hms, lat_e7, lon_e7 in pushes:
            w.writerow([f"{pc:.3f}", ymd, hms, int(lat_e7 != 0), lat_e7, lon_e7])


T0 = datetime(2026, 12, 15, 5, 36, 50, tzinfo=timezone.utc).timestamp()


def make_pushes(t0=T0, seconds=40, rate=5, with_position=True, clock=lambda t: t):
    """Pushes on the system-clock grid; clock() maps real time to the (maybe wrong) PC clock."""
    out = []
    for k in range(int(seconds * rate)):
        real = t0 + k / rate
        sysnow = datetime.fromtimestamp(real, timezone.utc)
        ymd = sysnow.year * 10000 + sysnow.month * 100 + sysnow.day
        hms = (sysnow.hour + 8) * 10000 + sysnow.minute * 100 + sysnow.second
        lat, lon = (375115486 + k * 7, 1270849409 + k * 30) if with_position else (0, 0)
        out.append((real, clock(real), ymd, hms, lat, lon))
    return out


def scenario(tmp_path, name, serial, frame0, pushes, fps=60000 / 1001, n=1800):
    """Video whose frame i is captured at real time frame0 + i/fps; a push is shown from
    the first frame captured after it was sent. The camera stores hour - 9."""
    samples, k = [], -1
    for i in range(n):
        t = frame0 + i / fps
        while k + 1 < len(pushes) and pushes[k + 1][0] <= t:
            k += 1
        if k < 0:
            samples.append(djmd_sample(0.0, 0.0, "", serial if i == 0 else None))
            continue
        _real, _pc, ymd, hms, lat, lon = pushes[k]
        ts = f"{ymd // 10000}-{ymd // 100 % 100:02d}-{ymd % 100:02d} {hms // 10000 - 9:02d}:{hms // 100 % 100:02d}:{hms % 100:02d}"
        samples.append(djmd_sample(lat / 1e7, lon / 1e7, ts, serial if i == 0 else None))
    p = tmp_path / name
    make_mp4(p, samples)
    return p


def logged(pushes):
    return [(pc, ymd, hms, lat, lon) for _real, pc, ymd, hms, lat, lon in pushes]


def test_reads_djmd_gps(tmp_path):
    pushes = make_pushes()
    v = read_video_gps(scenario(tmp_path, "a.MP4", "SERIAL_A", T0 + 0.5, pushes, n=120))
    assert v.serial == "SERIAL_A" and v.model == "DJI OsmoAction5 Pro"
    assert len(v.frames) == 120
    assert v.frames[0].lat == pytest.approx(pushes[2][4] / 1e7)
    assert v.frames[0].time_str == "2026-12-15 04:36:50"


@pytest.mark.parametrize("with_position", [True, False])
def test_align_three_cameras(tmp_path, with_position):
    pushes = make_pushes(with_position=with_position)
    csv_path = tmp_path / "gps_push_x.csv"
    write_pushes(csv_path, logged(pushes))
    log = load_pushes([csv_path])
    starts = {"CAM1": T0 + 1.000, "CAM2": T0 + 1.237, "CAM3": T0 + 0.871}
    results = [align_video(read_video_gps(scenario(tmp_path, f"{s}.MP4", s, t0, pushes)), log)
               for s, t0 in starts.items()]
    for a in results:
        # The change shows up to one frame after the push: ~half a frame of bias.
        assert a.frame0_pc == pytest.approx(starts[a.serial] - 1 / 59.94 / 2, abs=0.02)
        assert a.slope == pytest.approx(1.0, abs=0.003)
        assert (a.frames_with_position > 0) == with_position
    group = overlapping(results[0], results)
    text = format_group(group)
    assert "기준: 가장 늦게 시작한 CAM2" in text
    # Frames to cut from the start: CAM3 started 0.366 s and CAM1 0.237 s before CAM2.
    rows = {line.split()[0]: line.split() for line in text.splitlines() if line.strip().startswith("CAM")}
    assert abs(int(rows["CAM3"][2]) - 22) <= 1 and abs(int(rows["CAM1"][2]) - 14) <= 1
    assert rows["CAM2"][2] == "0"


def test_relative_alignment_without_log_and_with_bad_pc_clock(tmp_path):
    """Logged PC times from a clock running 9 % slow with periodic jumps (seen on WSL2):
    the camera-to-camera offset must still come out right; without a log it works too."""
    bad = lambda t: T0 + (t - T0) * 0.91 + 2.8 * int((t - T0) / 30)
    pushes = make_pushes(seconds=60, clock=bad, with_position=False)
    csv_path = tmp_path / "gps_push_bad.csv"
    write_pushes(csv_path, logged(pushes))
    for log in (load_pushes([csv_path]), None):
        a = align_video(read_video_gps(scenario(tmp_path, "A.MP4", "A", T0 + 1.000, pushes, n=3000)), log)
        b = align_video(read_video_gps(scenario(tmp_path, "B.MP4", "B", T0 + 1.150, pushes, n=3000)), log)
        o = relative_offset(a, b)
        assert o.lead_s == pytest.approx(0.150, abs=1 / 59.94)
        if log is None:
            assert a.frame0_pc is None


def test_time_only_is_not_matched_to_another_hour(tmp_path):
    """Without positions only the time identifies a push: a log from an hour earlier
    has the same mm:ss and must not win the vote (it did when keys were mm:ss)."""
    pushes = make_pushes(seconds=40, with_position=False)
    earlier = make_pushes(t0=T0 - 3600 - 0.6, seconds=60, rate=10, with_position=False)
    write_pushes(tmp_path / "gps_push_now.csv", logged(pushes))
    write_pushes(tmp_path / "gps_push_earlier.csv", logged(earlier))
    log = load_pushes([tmp_path / "gps_push_earlier.csv", tmp_path / "gps_push_now.csv"])
    a = align_video(read_video_gps(scenario(tmp_path, "A.MP4", "A", T0 + 1.0, pushes)), log)
    assert a.frame0_pc == pytest.approx(T0 + 1.0, abs=0.05)


def test_reads_time_only_frames(tmp_path):
    """A push with position 0 is stored without lat/lon but with the time."""
    pushes = make_pushes(seconds=5, with_position=False)
    v = read_video_gps(scenario(tmp_path, "A.MP4", "A", T0 + 1.0, pushes, n=200))
    assert v.frames and all((f.lat, f.lon) == (0.0, 0.0) and f.time_str for f in v.frames)

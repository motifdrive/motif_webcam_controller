"""Read the per-frame DJI metadata track ("DJI meta", sample format `djmd`) of an
Osmo Action MP4 and pull out the GPS data the camera stored.

The samples are protobuf messages (`dvtm_ac204.proto` on the Osmo Action 5 Pro).
There is no published schema; the field paths below were found by comparing the
track with the GPS values we pushed (see gps.py):

    1.1.5        camera serial number (string, first sample)
    1.1.10       model name
    3.4.2.1.2/3  latitude / longitude (double, degrees)
    3.4.2.2      altitude (varint, mm)
    3.4.2.6.1    GPS time "YYYY-MM-DD HH:MM:SS" (the hour as the camera interprets it)
    3.4.3.1/2    speeds (float)
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator


# ------------------------------------------------------------------ MP4 boxes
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
    raise ValueError("no moov box (not an MP4, or the recording was not closed)")


@dataclass
class Track:
    samples: list[bytes]
    times: list[float]      # presentation time of each sample, s from the track start


def read_meta_track(path: str | Path, fmt: bytes = b"djmd") -> Track | None:
    """Samples and their times of the first track whose sample description is `fmt`."""
    with open(path, "rb") as f:
        moov = _read_moov(f)
        for ts, te in _find(moov, 8, len(moov), ["trak"]):
            mdia = next(_find(moov, ts, te, ["mdia"]), None)
            if mdia is None:
                continue
            stbl = next(_find(moov, *mdia, ["minf", "stbl"]), None)
            stsd = stbl and next(_find(moov, *stbl, ["stsd"]), None)
            if not stsd or fmt not in moov[stsd[0]:stsd[1]]:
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
            return Track(samples, times[:len(samples)])
    return None


# ------------------------------------------------------------------ protobuf
def _varint(b: bytes, i: int) -> tuple[int, int]:
    r = s = 0
    while True:
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        s += 7
        if not c & 0x80:
            return r, i


def pb_fields(b: bytes) -> Iterator[tuple[int, int, object]]:
    """(field number, wire type, value): varint -> int, 64/32-bit and length -> bytes."""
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
        yield fn, wt, v


def pb_get(b: bytes | None, *path: int):
    for fn, _wt, v in pb_fields(b or b""):
        if fn == path[0]:
            return v if len(path) == 1 else pb_get(v, *path[1:])
    return None


@dataclass
class FrameGps:
    t: float            # s from the start of the video
    lat: float
    lon: float
    alt_mm: int | None
    time_str: str | None   # "YYYY-MM-DD HH:MM:SS" as stored by the camera


@dataclass
class VideoGps:
    path: Path
    serial: str | None
    model: str | None
    frames: list[FrameGps]
    duration: float


def read_video_gps(path: str | Path) -> VideoGps:
    path = Path(path)
    track = read_meta_track(path)
    if track is None:
        raise ValueError(f"{path.name}: no DJI metadata (djmd) track")
    serial = model = None
    frames: list[FrameGps] = []
    for t, sample in zip(track.times, track.samples):
        try:
            if serial is None:
                s = pb_get(sample, 1, 1, 5)
                serial = s.decode(errors="replace") if s else None
                m = pb_get(sample, 1, 1, 10)
                model = m.decode(errors="replace") if m else model
            gps = pb_get(sample, 3, 4, 2)
            pos = pb_get(gps, 1)
            lat_b, lon_b = pb_get(pos, 2), pb_get(pos, 3)
            ts = pb_get(pb_get(gps, 6), 1)
            if not ts and (not lat_b or not lon_b):
                continue  # no GPS block in this frame (camera dropped the push)
            # A push with position 0 is stored without lat/lon (protobuf omits zeros)
            # but keeps the time: report it as (0, 0) = "no position".
            lat = struct.unpack("<d", lat_b)[0] if lat_b else 0.0
            lon = struct.unpack("<d", lon_b)[0] if lon_b else 0.0
            frames.append(FrameGps(t, lat, lon, pb_get(gps, 2) or 0,
                                   ts.decode(errors="replace") if ts else None))
        except (ValueError, IndexError, struct.error):
            continue
    duration = track.times[-1] if track.times else 0.0
    return VideoGps(path, serial, model, frames, duration)

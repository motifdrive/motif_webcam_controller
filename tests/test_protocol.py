from pathlib import Path

import pytest

from osmo_ctl.protocol import FrameAssembler, FrameError, decode_frame, encode_frame
from osmo_ctl.protocol.messages import (CameraStatus, ConnectionRequest, ConnectionResponse,
                                        NewCameraStatus, mode_switch)

# Mode switch to Hyperlapse, from docs/protocol_data_segment.md
DOC_MODE_SWITCH = bytes([0xAA, 0x1B, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x05, 0x00, 0x57, 0xEE,
                         0x1D, 0x04, 0x00, 0x00, 0x33, 0xFF, 0x0A, 0x01, 0x47, 0x39, 0x36,
                         0xF4, 0xFA, 0xE1, 0xD0])


def test_encode_matches_doc_example():
    assert encode_frame(0x1D, 0x04, 0x01, mode_switch(0x0A), seq=5) == DOC_MODE_SWITCH


def test_decode_doc_example():
    f = decode_frame(DOC_MODE_SWITCH)
    assert (f.cmd_set, f.cmd_id, f.seq, f.cmd_type) == (0x1D, 0x04, 5, 0x01)
    assert not f.is_response


def test_connect_frames_from_demo():
    lines = (Path(__file__).parent / "connect_cmd_frame.txt").read_text().split()
    assert lines
    for line in lines:
        raw = bytes.fromhex(line)
        f = decode_frame(raw)
        req = ConnectionRequest.decode(f.payload)
        assert req.device_id == 0x12345678
        assert req.mac == bytes([0x38, 0x34, 0x56, 0x78, 0x9A, 0xBC])
        # Re-encoding gives back the exact frame.
        assert encode_frame(0x00, 0x19, f.cmd_type, req.encode(), f.seq) == raw


def test_crc_errors_detected():
    bad = bytearray(DOC_MODE_SWITCH)
    bad[-1] ^= 0xFF
    with pytest.raises(FrameError):
        decode_frame(bytes(bad))
    bad = bytearray(DOC_MODE_SWITCH)
    bad[10] ^= 0xFF
    with pytest.raises(FrameError):
        decode_frame(bytes(bad))


def test_assembler_split_and_noise():
    asm = FrameAssembler()
    assert asm.feed(bytes([0x55, 0x01, 0x02])) == []      # OA5 Pro 0x55 frames are ignored
    assert asm.feed(DOC_MODE_SWITCH[:10]) == []            # fragment
    frames = asm.feed(DOC_MODE_SWITCH[10:] + DOC_MODE_SWITCH)  # rest + a second frame
    assert len(frames) == 2


def test_status_roundtrip():
    st = CameraStatus(1, 3, 16, 6, 1, 125, 0, 0, 0, 0, 0, 64000, 999, 7200, 0, 0, 1, 0, 0, 0, 87)
    raw = st.encode()
    assert len(raw) == 38
    back = CameraStatus.decode(raw)
    assert back == st
    s = back.summary()
    assert s["recording"] and s["resolution"] == "4K 16:9" and s["fps"] == 60 and s["battery"] == 87


def test_status_short_payload_tolerated():
    st = CameraStatus.decode(bytes([1, 1, 10]))
    assert st.camera_mode == 1 and st.battery == 0


def test_connection_response_camera_number():
    rsp = ConnectionResponse.decode(ConnectionResponse(0x12345678, 0, 4).encode())
    assert rsp.camera_number == 4 and rsp.ret_code == 0


def test_new_status():
    ns = NewCameraStatus.decode(NewCameraStatus("Video", "4K 60fps").encode())
    assert ns.mode_name == "Video" and ns.mode_param == "4K 60fps"

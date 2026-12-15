"""End-to-end tests over the simulated transport (real protocol code on both sides)."""

import asyncio

import httpx
import pytest

from osmo_ctl.api import create_app
from osmo_ctl.camera import LinkState
from osmo_ctl.config import Config, simulated_cameras
from osmo_ctl.manager import CameraManager
from osmo_ctl.protocol.messages import CameraMode


@pytest.fixture
def manager(tmp_path):
    cfg = Config(cameras=simulated_cameras(6), log_dir=tmp_path, auto_connect=False)
    m = CameraManager(cfg)
    for cam in m.cameras.values():
        cam.transport.approve_delay = 0.05
    yield m


async def wait_for(cond, timeout=3.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not met")
        await asyncio.sleep(0.05)


async def test_connect_record_stop_six_cameras(manager):
    errors = await manager.connect()
    assert errors == {f"sim{i}": None for i in range(1, 7)}
    assert all(c.state == LinkState.CONNECTED for c in manager.cameras.values())
    assert all(c.model == "Osmo Action 5 Pro" for c in manager.cameras.values())
    await wait_for(lambda: all(c.status for c in manager.cameras.values()))

    session = await manager.start_recording(label="test")
    assert all(r["ok"] for r in session["start"].values()), session
    await wait_for(lambda: all(c.is_recording for c in manager.cameras.values()))
    assert all(c.record_started_at for c in manager.cameras.values())

    # Pressing start again while recording keeps the original session.
    first_id = session["session_id"]
    again = await manager.start_recording()
    assert again["session_id"] == first_id

    session = await manager.stop_recording()
    assert session["session_id"] == first_id
    assert all(r["ok"] for r in session["stop"]["result"].values())
    assert all(session["stop"]["camera_record_started_at"].values())
    await wait_for(lambda: not any(c.is_recording for c in manager.cameras.values()))
    assert (manager.config.log_dir / "sessions.jsonl").read_text().count("\n") == 2
    await manager.shutdown()


async def test_subset_and_mode(manager):
    await manager.connect(["sim1", "sim2"])
    cam = manager.get("sim1")
    res = await cam.set_mode(CameraMode.TIMELAPSE)
    assert res.ok
    await wait_for(lambda: cam.status and cam.status.camera_mode == CameraMode.TIMELAPSE)
    # Not connected camera reports an error instead of raising.
    s = await manager.start_recording(["sim1", "sim3"])
    assert s["start"]["sim1"]["ok"] and not s["start"]["sim3"]["ok"]
    await manager.shutdown()


async def test_reconnect_after_link_loss(manager):
    await manager.connect(["sim1"])
    cam = manager.get("sim1")
    cam.transport.drop_link()
    assert cam.state == LinkState.DISCONNECTED
    await wait_for(lambda: cam.state == LinkState.CONNECTED, timeout=5)
    await manager.shutdown()


async def test_api(manager):
    app = create_app(manager)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        r = await client.post("/api/connect", json={"cameras": ["sim1", "sim2"]})
        assert r.status_code == 200 and r.json()["errors"] == {"sim1": None, "sim2": None}
        r = await client.post("/api/record/start", json={"cameras": ["sim1", "sim2"], "label": "run1"})
        assert r.status_code == 200 and r.json()["label"] == "run1"
        await wait_for(lambda: manager.get("sim2").is_recording)
        r = await client.get("/api/cameras")
        assert r.json()["summary"]["recording"] == 2
        r = await client.post("/api/record/stop", json={"cameras": ["sim1", "sim2"]})
        assert all(v["ok"] for v in r.json()["stop"]["result"].values())
        r = await client.post("/api/cameras/sim1/mode", json={"mode": "photo"})
        assert r.json()["ok"]
        r = await client.post("/api/cameras/nope/mode", json={"mode": "photo"})
        assert r.status_code == 404
        r = await client.post("/api/cameras/sim1/mode", json={"mode": "bogus"})
        assert r.status_code == 400
    await manager.shutdown()

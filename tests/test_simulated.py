"""End-to-end tests over the simulated transport (real protocol code on both sides)."""

import asyncio

import httpx
import pytest

from osmo_ctl.api import create_app
from osmo_ctl.camera import LinkState
from osmo_ctl.config import Config, simulated_cameras
from osmo_ctl.manager import CameraManager
from osmo_ctl.protocol.messages import CameraMode


def make_manager(tmp_path, n=6, **cfg_kw):
    cfg_kw.setdefault("sleep_after_record", False)
    cfg_kw.setdefault("rewake_minutes", 0)
    cfg = Config(cameras=simulated_cameras(n), log_dir=tmp_path, auto_connect=False, **cfg_kw)
    m = CameraManager(cfg)
    for cam in m.cameras.values():
        cam.transport.approve_delay = 0.05
    return m


@pytest.fixture
def manager(tmp_path):
    yield make_manager(tmp_path)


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


async def test_mode_switch_without_ack(manager):
    """Real cameras may switch modes without answering: the status push confirms it."""
    await manager.connect(["sim1"])
    cam = manager.get("sim1")
    cam.transport.mode_ack = False
    res = await cam.set_mode(CameraMode.TIMELAPSE)
    assert res.ok, res
    assert cam.status.camera_mode == CameraMode.TIMELAPSE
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


# ---------------------------------------------------------------- sleep / wake

async def test_stop_puts_cameras_to_sleep_and_start_wakes_them(tmp_path):
    m = make_manager(tmp_path, n=3, sleep_after_record=True)
    await m.connect()
    await wait_for(lambda: all(c.status for c in m.cameras.values()))
    await m.start_recording()
    await wait_for(lambda: all(c.is_recording for c in m.cameras.values()))

    s = await m.stop_recording()
    assert all(v["ok"] for v in s["stop"]["sleep"].values()), s["stop"]["sleep"]
    assert all(c.asleep and c.state == LinkState.SLEEPING for c in m.cameras.values())
    # Commands are refused while asleep (the camera must not be sent data).
    assert not (await m.get("sim1").set_mode(CameraMode.PHOTO)).ok

    # A record request wakes them (link drops, reconnects) and then starts all together.
    s = await m.start_recording(label="after-sleep")
    assert all(v["ok"] for v in s["wake"].values()), s["wake"]
    assert all(v["ok"] for v in s["start"].values()), s["start"]
    await wait_for(lambda: all(c.is_recording for c in m.cameras.values()))
    assert not any(c.asleep for c in m.cameras.values())
    await m.shutdown()


async def test_stop_sleep_override(tmp_path):
    """The caller (GUI checkbox / API) can override sleep_after_record per stop."""
    m = make_manager(tmp_path, n=2, sleep_after_record=True)
    await m.connect()
    await wait_for(lambda: all(c.status for c in m.cameras.values()))
    await m.start_recording()
    await wait_for(lambda: all(c.is_recording for c in m.cameras.values()))
    s = await m.stop_recording(sleep=False)
    assert s["stop"]["sleep"] is None
    assert not any(c.asleep for c in m.cameras.values())
    await m.shutdown()

    m = make_manager(tmp_path, n=1, sleep_after_record=False)
    await m.connect()
    await wait_for(lambda: m.get("sim1").status is not None)
    await m.start_recording()
    await wait_for(lambda: m.get("sim1").is_recording)
    s = await m.stop_recording(sleep=True)
    assert s["stop"]["sleep"]["sim1"]["ok"] and m.get("sim1").asleep
    await m.shutdown()


async def test_wake_fails_after_sleep_limit(tmp_path):
    m = make_manager(tmp_path, n=1, wake_timeout=2.0)
    await m.connect()
    cam = m.get("sim1")
    assert (await cam.sleep()).ok
    cam.transport.max_sleep_s = 0      # pretend it slept longer than the camera allows
    s = await m.start_recording()
    assert not s["wake"]["sim1"]["ok"] and not s["start"]["sim1"]["ok"]
    assert "press the camera button" in s["start"]["sim1"]["error"]
    await m.shutdown()


async def test_keepalive_rewake(tmp_path):
    m = make_manager(tmp_path, n=2, rewake_minutes=0.001)   # due after 0.06 s
    await m.connect()
    for c in m.cameras.values():
        assert (await c.sleep()).ok
    first = {c.id: c.sleep_since for c in m.cameras.values()}
    await asyncio.sleep(0.1)
    assert sorted(await m.rewake_due()) == ["sim1", "sim2"]
    # Woken and put back to sleep: still asleep, with a fresh sleep timer.
    assert all(c.asleep and c.sleep_since > first[c.id] for c in m.cameras.values())
    await m.shutdown()


async def test_keepalive_rewake_after_camera_side_sleep(tmp_path):
    """A camera put to sleep on its own button is tracked and kept wakeable too."""
    m = make_manager(tmp_path, n=1, rewake_minutes=0.001)
    await m.connect()
    cam = m.get("sim1")
    await wait_for(lambda: cam.status is not None)
    cam.transport.sleep_on_camera()
    await wait_for(lambda: cam.asleep)
    assert cam.state == LinkState.SLEEPING and cam.sleep_since is not None
    first = cam.sleep_since
    await asyncio.sleep(0.1)
    assert await m.rewake_due() == ["sim1"]
    assert cam.asleep and cam.sleep_since > first
    # Woken by its button (later than the 3 s grace after sleeping): tracked as awake again.
    cam.sleep_since -= 5
    cam.transport.status.power_mode = 0
    cam.transport._push_status()
    await wait_for(lambda: not cam.asleep)
    await m.shutdown()


async def test_api_sleep_wake(manager):
    app = create_app(manager)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        await client.post("/api/connect", json={"cameras": ["sim1"]})
        r = await client.post("/api/sleep", json={"cameras": ["sim1"]})
        assert r.json()["sim1"]["ok"]
        assert (await client.get("/api/cameras/sim1")).json()["asleep"]
        r = await client.post("/api/cameras/sim1/wake")
        assert r.json()["ok"]
        assert not (await client.get("/api/cameras/sim1")).json()["asleep"]
    await manager.shutdown()


async def test_cli_commands_talk_to_running_app(tmp_path, capsys):
    """osmo-ctl start/stop/status reach a running app over its local API."""
    import argparse
    import socket

    import uvicorn

    from osmo_ctl import client

    m = make_manager(tmp_path, n=2)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(m), host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    await wait_for(lambda: server.started, timeout=5)
    await m.connect()

    def args(**kw):
        return argparse.Namespace(port=port, json=False, cameras=[], label=None, no_sleep=False, **kw)

    assert await asyncio.to_thread(client.do_start, args()) == client.EXIT_OK
    await wait_for(lambda: all(c.is_recording for c in m.cameras.values()))
    assert await asyncio.to_thread(client.do_status, args()) == client.EXIT_OK
    assert "recording 2" in capsys.readouterr().out
    assert await asyncio.to_thread(client.do_stop, args()) == client.EXIT_OK
    await wait_for(lambda: not any(c.is_recording for c in m.cameras.values()))
    with pytest.raises(client.ApiError):
        await asyncio.to_thread(client.do_start, argparse.Namespace(
            port=port, json=False, cameras=["nope"], label=None))
    server.should_exit = True
    await task
    with pytest.raises(client.NotRunning):
        await asyncio.to_thread(client.do_status, args())

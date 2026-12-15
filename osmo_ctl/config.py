"""TOML configuration."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

from .camera import ControllerIdentity
from .gps import GpsConfig

if sys.version_info >= (3, 11):
    import tomllib
else:  # Ubuntu 22.04 ships Python 3.10
    import tomli as tomllib


@dataclass
class CameraConfig:
    id: str
    address: str            # BLE MAC, or "SIM:<n>" for a simulated camera
    name: str = ""
    number: int = 0         # 1..N, assigned from list order when 0


@dataclass
class Config:
    identity: ControllerIdentity = field(default_factory=ControllerIdentity)
    adapter: str | None = None
    auto_connect: bool = True
    approve_timeout: float = 60.0
    connect_timeout: float = 20.0
    command_timeout: float = 2.0
    # Power management (external cameras cannot be switched on/off by hand)
    sleep_after_record: bool = True    # put cameras to sleep after a recording stops
    rewake_minutes: float = 25.0       # wake+sleep again before the camera's 30 min limit (0 = off)
    wake_timeout: float = 30.0         # wake request -> camera usable again (advertises meanwhile)
    log_dir: Path = Path("logs")
    gps: GpsConfig = field(default_factory=GpsConfig)
    cameras: list[CameraConfig] = field(default_factory=list)


def _parse_mac(text: str) -> bytes:
    parts = text.replace("-", ":").split(":")
    if len(parts) != 6:
        raise ValueError(f"bad MAC address: {text!r}")
    return bytes(int(p, 16) for p in parts)


def load_config(path: str | Path | None) -> Config:
    cfg = Config()
    if path is None:
        return cfg
    path = Path(path)
    data = tomllib.loads(path.read_text())
    ctl = data.get("controller", {})
    ident = ControllerIdentity()
    if "device_id" in ctl:
        ident.device_id = int(ctl["device_id"])
    if "mac" in ctl:
        ident.mac = _parse_mac(ctl["mac"])
    cfg.identity = ident
    cfg.adapter = ctl.get("adapter") or None
    cfg.auto_connect = bool(ctl.get("auto_connect", True))
    for key in ("approve_timeout", "connect_timeout", "command_timeout",
                "rewake_minutes", "wake_timeout"):
        if key in ctl:
            setattr(cfg, key, float(ctl[key]))
    if "sleep_after_record" in ctl:
        cfg.sleep_after_record = bool(ctl["sleep_after_record"])
    log_dir = Path(ctl.get("log_dir", "logs"))
    cfg.log_dir = log_dir if log_dir.is_absolute() else path.parent / log_dir

    g = data.get("gps", {})
    gps = GpsConfig(enabled=bool(g.get("enabled", False)))
    gps.source = str(g.get("source", gps.source))
    if gps.source not in ("file", "serial"):
        raise ValueError(f"[gps] source must be 'file' or 'serial', not {gps.source!r}")
    if g.get("path"):
        p = Path(g["path"]).expanduser()
        gps.path = p if p.is_absolute() else path.parent / p
    gps.loop = bool(g.get("loop", gps.loop))
    gps.port = str(g.get("port", gps.port))
    gps.baud = int(g.get("baud", gps.baud))
    gps.rate_hz = float(g.get("rate_hz", gps.rate_hz))
    if not 0 < gps.rate_hz <= 20:
        raise ValueError(f"[gps] rate_hz must be in (0, 20], not {gps.rate_hz}")
    gps.fix_timeout = float(g.get("fix_timeout", gps.fix_timeout))
    gps.log_pushes = bool(g.get("log_pushes", gps.log_pushes))
    cfg.gps = gps

    seen: set[str] = set()
    for i, c in enumerate(data.get("camera", []), start=1):
        cam = CameraConfig(id=str(c["id"]), address=str(c["address"]).upper(),
                           name=str(c.get("name", c["id"])), number=int(c.get("number", 0)) or i)
        if cam.id in seen:
            raise ValueError(f"duplicate camera id {cam.id!r}")
        seen.add(cam.id)
        cfg.cameras.append(cam)
    return cfg


def simulated_cameras(n: int) -> list[CameraConfig]:
    return [CameraConfig(id=f"sim{i}", address=f"SIM:{i}", name=f"Sim Camera {i}", number=i)
            for i in range(1, n + 1)]

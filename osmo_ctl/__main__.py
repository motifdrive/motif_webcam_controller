"""CLI: osmo-ctl [app|serve|scan|doctor]  (no command = app)"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

CONFIG_NAME = "config.toml"


def is_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/sys/kernel/osrelease").read_text().lower()
    except OSError:
        return False


def app_dir() -> Path:
    """Folder of the executable (packaged build) or the project root (source)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def config_candidates() -> list[Path]:
    paths = []
    if os.environ.get("OSMO_CTL_CONFIG"):
        paths.append(Path(os.environ["OSMO_CTL_CONFIG"]))
    paths += [Path.cwd() / CONFIG_NAME, app_dir() / CONFIG_NAME,
              Path.home() / ".config" / "osmo-ctl" / CONFIG_NAME]
    return paths


def find_config(explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise SystemExit(f"config file not found: {p}")
        return p
    for p in config_candidates():
        if p.is_file():
            return p
    return None


def _no_config_message() -> str:
    where = "\n".join(f"  - {p}" for p in config_candidates())
    return ("설정 파일(config.toml)을 찾지 못했습니다. 아래 위치 중 하나에 두세요:\n"
            f"{where}\n\n카메라 주소는 'osmo-ctl scan'으로 확인할 수 있습니다.")


def _load(args):
    from .config import Config, load_config, simulated_cameras

    if args.simulate:
        cfg = load_config(find_config(args.config)) if args.config else Config()
        cfg.cameras = simulated_cameras(args.simulate)
        return cfg, None
    path = find_config(args.config)
    if path is None:
        return None, _no_config_message()
    cfg = load_config(path)
    if not cfg.cameras:
        return None, f"{path} 에 [[camera]] 항목이 없습니다. 'osmo-ctl scan' 결과를 추가하세요."
    logging.getLogger(__name__).info("config: %s", path)
    return cfg, None


def cmd_app(args) -> None:
    cfg, error = _load(args)
    if error:
        # Started from a desktop icon there is no terminal: show the message in a dialog.
        print(error, file=sys.stderr)
        if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            from .gui import show_error
            show_error(error)
        raise SystemExit(1)
    from .gui import run_app
    run_app(cfg, api_host=args.api_host, api_port=None if args.no_api else args.api_port)


def cmd_serve(args) -> None:
    import uvicorn

    from .api import create_app
    from .manager import CameraManager

    cfg, error = _load(args)
    if error:
        raise SystemExit(error)

    async def main():
        manager = CameraManager(cfg)
        app = create_app(manager)
        server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning"))
        logging.getLogger(__name__).info("dashboard: http://localhost:%d/  API docs: /docs", args.port)
        await server.serve()

    asyncio.run(main())


def cmd_scan(args) -> None:
    from .transport import scan

    devices = asyncio.run(scan(args.timeout, args.adapter))
    if not devices:
        print("No DJI cameras found. Is wireless connection enabled on the camera?")
        return
    print(f"# Found cameras (add to {CONFIG_NAME})")
    for i, d in enumerate(devices, 1):
        print(f'\n[[camera]]\nid = "cam{i}"\nname = "{d["name"] or f"Camera {i}"}"\n'
              f'address = "{d["address"]}"   # RSSI {d["rssi"]}')


def _run(cmd: list[str]) -> str:
    if not shutil.which(cmd[0]):
        return f"({cmd[0]} not installed)"
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception as e:
        return f"({e})"


def cmd_doctor(_args) -> None:
    """Check whether this machine can talk BLE."""
    ok = True
    wsl = is_wsl()

    def check(name: str, passed: bool, hint: str = "") -> None:
        nonlocal ok
        ok &= passed
        print(f"[{'OK' if passed else 'NG'}] {name}" + ("" if passed or not hint else f"\n      -> {hint}"))

    release = Path("/proc/sys/kernel/osrelease").read_text().strip()
    print(f"kernel: {release} ({'WSL' if wsl else 'Linux'})")
    modules = Path("/proc/modules").read_text() if Path("/proc/modules").exists() else ""
    adapters = sorted(p.name for p in Path("/sys/class/bluetooth").glob("hci*") if ":" not in p.name) \
        if Path("/sys/class/bluetooth").exists() else []
    check("btusb kernel module loaded", "btusb" in modules or bool(adapters), "sudo modprobe btusb")
    check("Bluetooth adapter present (hciX)", bool(adapters),
          "Windows: usbipd attach --wsl --busid <BUSID>, then ./scripts/wsl_bt_setup.sh (README_WSL.md)"
          if wsl else "Check the adapter is enabled in BIOS / not blocked: rfkill list")
    if adapters:
        print("      adapters:", ", ".join(adapters))
    state = _run(["systemctl", "is-active", "bluetooth"])
    check("bluetooth service active", state == "active", "sudo systemctl enable --now bluetooth")
    if adapters:
        info = _run(["bluetoothctl", "show"])
        check("adapter powered", "Powered: yes" in info,
              "./scripts/wsl_bt_setup.sh" if wsl and "Controller" not in info else "bluetoothctl power on")
    cfg = find_config(None)
    print(f"[{'OK' if cfg else '--'}] config: {cfg or 'not found (' + ', '.join(map(str, config_candidates())) + ')'}")
    print("\nReady for BLE." if ok else "\nNot ready for BLE. You can still try: osmo-ctl app --simulate 3")


def main() -> None:
    prog = "osmo-ctl" if getattr(sys, "frozen", False) else "python -m osmo_ctl"
    p = argparse.ArgumentParser(prog=prog, description="DJI Osmo Action multi-camera controller. "
                                "Without a command the desktop app starts.")
    p.add_argument("-v", "--verbose", action="store_true", help="debug log (shows TX/RX frames)")
    sub = p.add_subparsers(dest="cmd")

    def add_common(s):
        s.add_argument("-c", "--config", default=None,
                       help=f"config file (default: search {CONFIG_NAME} in cwd, app folder, ~/.config/osmo-ctl)")
        s.add_argument("--simulate", type=int, default=0, metavar="N", help="use N simulated cameras")

    s = sub.add_parser("app", help="desktop app with embedded API (default)")
    add_common(s)
    s.add_argument("--api-host", default="0.0.0.0")
    s.add_argument("--api-port", type=int, default=8000)
    s.add_argument("--no-api", action="store_true", help="do not serve the HTTP API")
    s.set_defaults(func=cmd_app)

    s = sub.add_parser("serve", help="headless API server + web dashboard")
    add_common(s)
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8000)
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("scan", help="find nearby DJI cameras")
    s.add_argument("-t", "--timeout", type=float, default=8.0)
    s.add_argument("--adapter", default=None)
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("doctor", help="check Bluetooth environment")
    s.set_defaults(func=cmd_doctor)

    # No command given -> desktop app (so the executable can simply be double-clicked).
    argv = sys.argv[1:]
    if not any(a in sub.choices for a in argv) and not {"-h", "--help"} & set(argv):
        verbose = [a for a in argv if a in ("-v", "--verbose")]
        argv = [*verbose, "app", *[a for a in argv if a not in verbose]]
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname).1s %(name)s: %(message)s")
    if not args.verbose:
        for noisy in ("bleak", "dbus_fast"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
    args.func(args)


if __name__ == "__main__":
    main()

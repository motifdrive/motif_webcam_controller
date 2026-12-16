"""CLI: osmo-ctl [app|serve|scan|doctor|status|start|stop|sleep|wake|mode]  (no command = app)"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .client import DEFAULT_PORT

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


def _apply_gps_args(cfg, args) -> None:
    from .gps import GpsConfig

    g = cfg.gps
    if getattr(args, "gps_file", None):
        g.enabled, g.source, g.path = True, "file", Path(args.gps_file).expanduser()
    elif getattr(args, "gps_serial", None):
        g.enabled, g.source, g.port = True, "serial", args.gps_serial
    if getattr(args, "gps_baud", None):
        g.baud = args.gps_baud
    if getattr(args, "gps_rate", None):
        g.rate_hz = args.gps_rate
    if getattr(args, "no_gps", False):
        g.enabled = False


def _load(args):
    from .config import Config, load_config, simulated_cameras

    if args.simulate:
        cfg = load_config(find_config(args.config)) if args.config else Config()
        cfg.cameras = simulated_cameras(args.simulate)
        _apply_gps_args(cfg, args)
        return cfg, None
    path = find_config(args.config)
    if path is None:
        return None, _no_config_message()
    cfg = load_config(path)
    if not cfg.cameras:
        return None, f"{path} 에 [[camera]] 항목이 없습니다. 'osmo-ctl scan' 결과를 추가하세요."
    logging.getLogger(__name__).info("config: %s", path)
    _apply_gps_args(cfg, args)
    return cfg, None


def _single_instance(args) -> str | None:
    """Take the one-per-machine lock (not for --simulate). Returns an error message."""
    if args.simulate:
        return None
    from .instance import AlreadyRunning, acquire
    try:
        acquire()
    except AlreadyRunning as e:
        return str(e)
    return None


def cmd_app(args) -> None:
    cfg, error = _load(args)
    if not error:
        error = _single_instance(args)
    if error:
        # Started from a desktop icon there is no terminal: show the message in a dialog.
        # From a terminal the printed message is enough (a dialog there may open behind
        # other windows and leave the shell waiting for it).
        print(error, file=sys.stderr)
        if not sys.stderr.isatty() and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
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
    error = _single_instance(args)
    if error:
        raise SystemExit(error)

    async def main():
        manager = CameraManager(cfg)
        app = create_app(manager)
        server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning"))
        logging.getLogger(__name__).info("dashboard: http://localhost:%d/  API docs: /docs", args.port)
        await server.serve()

    asyncio.run(main())


def cmd_align(args) -> None:
    from .align import (align_video, format_group, format_single, load_pushes, load_store,
                        overlapping, save_store)
    from .djmd import read_video_gps

    log_dir = Path(args.logs)
    csvs = [Path(p) for p in args.csv] if args.csv else sorted(log_dir.glob("gps_push_*.csv"))
    if not csvs:
        print(f"참고: 전송 로그(gps_push_*.csv)가 {log_dir}에 없어 PC 기준 시각은 계산하지 않습니다 "
              "(카메라 간 정렬은 가능).")
    index = load_pushes(csvs) if csvs else None
    files: list[Path] = []
    for p in map(Path, args.files):
        try:
            files += sorted(q for q in p.iterdir() if q.suffix.upper() == ".MP4") if p.is_dir() else [p]
        except OSError as e:
            print(f"- {p}: 읽을 수 없습니다 ({e.strerror}). SD 카드가 빠졌다면 다시 마운트하세요.")
    store_path = log_dir / "align.jsonl"
    store = load_store(store_path)
    done = []
    for f in files:
        try:
            a = align_video(read_video_gps(f), index)
        except (OSError, ValueError) as e:
            if not args.quiet:
                print(f"- {e}")
            continue
        store = [s for s in store if (s.serial, Path(s.file).name) != (a.serial, f.name)] + [a]
        done.append(a)
        print(format_single(a))
    save_store(store_path, store)
    if not done:
        raise SystemExit("정렬할 수 있는 영상이 없습니다.")
    print(f"\n결과 누적: {store_path}")
    shown = set()
    for a in done:
        group = overlapping(a, store)
        key = tuple(sorted((g.serial, g.file) for g in group))
        if key in shown:
            continue
        shown.add(key)
        print()
        print(format_group(group))


def cmd_gps_check(args) -> None:
    """Read the RTK port for a few seconds and report what arrives (no camera needed)."""
    import time as _time

    from .config import load_config
    from .gps import QUALITY_NAMES, NmeaParser

    port, baud = args.port, args.baud
    if port is None or baud is None:
        path = find_config(args.config)
        g = load_config(path).gps if path else None
        port = port or (g.port if g else None)
        baud = baud or (g.baud if g else 115200)
    if not port:
        raise SystemExit("포트를 지정하세요: osmo-ctl gps-check /dev/ttyUSB0_mirror (또는 config [gps] port)")
    try:
        import serial
    except ImportError:
        raise SystemExit("pyserial이 필요합니다: pip install pyserial") from None
    print(f"{port} @ {baud} 에서 {args.seconds:.0f}초 동안 읽습니다...")
    try:
        ser = serial.Serial(port, baud, timeout=0.5)
    except serial.SerialException as e:
        raise SystemExit(f"포트를 열 수 없습니다: {e}\n(권한: 'groups'에 dialout 확인, 경로: ls -l /dev/serial/by-id/)")
    parser, kinds, fixes, bad = NmeaParser(), {}, [], 0
    first_lines: list[str] = []
    end = _time.monotonic() + args.seconds
    with ser:
        while _time.monotonic() < end:
            raw = ser.readline()
            if not raw:
                continue
            line = raw.decode("ascii", errors="replace").strip()
            if len(first_lines) < args.show:
                first_lines.append(line)
            before = parser.sentences
            fix = parser.feed(line)
            if parser.sentences == before:
                bad += 1
                continue
            kind = line[1:line.find(",")] if "," in line else line[1:6]
            kinds[kind] = kinds.get(kind, 0) + 1
            if fix:
                fixes.append(fix)
    for line in first_lines:
        print(f"  {line}")
    if not kinds:
        raise SystemExit(f"NMEA 문장을 받지 못했습니다 (읽은 줄 중 체크섬 불일치 {bad}개). "
                         "보드레이트(--baud)와 포트를 확인하세요.")
    print("\n받은 문장 (초당):", ", ".join(f"{k} {n / args.seconds:.1f}" for k, n in sorted(kinds.items())))
    if bad:
        print(f"체크섬 불일치/깨진 줄: {bad}개 (많으면 보드레이트 확인)")
    q = parser.last_quality
    print(f"마지막 GGA: 품질 {q} ({QUALITY_NAMES.get(q, '?')}), 위성 {parser.last_sats}")
    if fixes:
        f = fixes[-1]
        print(f"유효 위치 {len(fixes)}개 ({len(fixes) / args.seconds:.1f}Hz): {f.lat:.7f}, {f.lon:.7f}, "
              f"고도 {f.alt:.2f} m → 카메라에 시각+위치를 보냅니다.")
    else:
        print("유효 위치 없음 → 카메라에는 시각만 보냅니다 (위치 칸은 비움).")


def cmd_scan(args) -> None:
    from .transport import connected_cameras, scan

    async def run():
        return await scan(args.timeout, args.adapter), await connected_cameras(args.adapter)

    devices, held = asyncio.run(run())
    seen = {d["address"] for d in devices}
    held = [d for d in held if d["address"] not in seen]
    if held:
        print("# Connected in BlueZ, so not advertising: held by a running osmo-ctl app, "
              "or a stale connection (osmo-ctl app releases those automatically when it "
              "connects; or: bluetoothctl disconnect <address>)")
        for d in held:
            print(f'#   {d["name"]}  {d["address"]}')
        print()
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
    conf = Path("/etc/bluetooth/main.conf")
    import re
    experimental = conf.exists() and re.search(r"^\s*Experimental\s*=\s*true", conf.read_text(), re.M)
    check("BlueZ Experimental = true (fast wake-up advertising)", bool(experimental),
          "scripts/bt_enable_experimental.sh  (without it sleeping cameras may not wake up)")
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
        g = s.add_argument_group("GPS push (overrides [gps] in the config)")
        g.add_argument("--gps-serial", metavar="PORT", help="RTK NMEA serial port, e.g. /dev/ttyUSB0_mirror")
        g.add_argument("--gps-baud", type=int, default=None, help="serial baud rate (default: [gps] baud)")
        g.add_argument("--gps-file", metavar="NMEA_LOG", help="replay a recorded NMEA log instead (tests)")
        g.add_argument("--gps-rate", type=float, default=None, metavar="HZ",
                       help="pushes per second (default: [gps] rate_hz)")
        g.add_argument("--no-gps", action="store_true", help="do not push GPS/time to the cameras")

    s = sub.add_parser("app", help="desktop app with embedded API (default)")
    add_common(s)
    s.add_argument("--api-host", default="127.0.0.1")
    s.add_argument("--api-port", type=int, default=DEFAULT_PORT)
    s.add_argument("--no-api", action="store_true", help="do not serve the HTTP API")
    s.set_defaults(func=cmd_app)

    s = sub.add_parser("serve", help="headless API server + web dashboard")
    add_common(s)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("scan", help="find nearby DJI cameras")
    s.add_argument("-t", "--timeout", type=float, default=8.0)
    s.add_argument("--adapter", default=None)
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("align", help="align recordings of several cameras using the pushed GPS data")
    s.add_argument("files", nargs="+", help="MP4 files or folders (e.g. /mnt/e/DCIM/DJI_001)")
    s.add_argument("--logs", default="logs", help="folder with gps_push_*.csv; results go to align.jsonl there")
    s.add_argument("--csv", nargs="*", help="GPS push logs to use (default: all in --logs)")
    s.add_argument("-q", "--quiet", action="store_true", help="do not list files that cannot be aligned")
    s.set_defaults(func=cmd_align)

    s = sub.add_parser("gps-check", help="read the RTK NMEA port for a few seconds and report it")
    s.add_argument("port", nargs="?", help="serial port (default: [gps] port in the config)")
    s.add_argument("--baud", type=int, default=None, help="baud rate (default: [gps] baud)")
    s.add_argument("-c", "--config", default=None)
    s.add_argument("-t", "--seconds", type=float, default=3.0)
    s.add_argument("--show", type=int, default=8, help="print the first N raw lines")
    s.set_defaults(func=cmd_gps_check)

    s = sub.add_parser("doctor", help="check Bluetooth environment")
    s.set_defaults(func=cmd_doctor)

    # Control commands for the running app (status/start/stop/sleep/wake/mode).
    from .client import add_parsers
    add_parsers(sub)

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

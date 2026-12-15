"""Control commands (osmo-ctl start/stop/status/...) for an already running osmo-ctl.

The Bluetooth links belong to the running app (osmo-ctl app / serve): connecting takes
seconds and a camera accepts one controller at a time, so a short-lived command cannot
open its own links. These commands hand the request to the running app over its local
API (127.0.0.1) and print the result.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

# 8000 is taken on the CAR-PC (motif-athena's driving viewer listens on 0.0.0.0:8000).
DEFAULT_PORT = 8100
EXIT_OK, EXIT_FAIL, EXIT_NOT_RUNNING = 0, 1, 2


class NotRunning(Exception):
    pass


class ApiError(Exception):
    pass


def _port(args) -> int:
    return args.port or int(os.environ.get("OSMO_CTL_PORT", DEFAULT_PORT))


def call(args, method: str, path: str, body: dict | None = None, timeout: float = 120.0):
    url = f"http://127.0.0.1:{_port(args)}{path}"
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("detail", e.reason)
        except Exception:
            detail = e.reason
        raise ApiError(str(detail).strip('"')) from None
    except (urllib.error.URLError, ConnectionError) as e:
        raise NotRunning(str(getattr(e, "reason", e))) from None


# ------------------------------------------------------------------ output
def _fmt_time(s) -> str:
    if s is None:
        return "-"
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


def _cam_line(c: dict) -> str:
    st = c.get("status") or {}
    if c.get("asleep"):
        state = "SLEEP"
    elif st.get("recording"):
        state = "REC"
    else:
        state = c["state"].upper() if c["state"] != "connected" else "READY"
    rec = _fmt_time(st.get("record_time_s")) if st.get("recording") else ""
    batt = f"{st['battery']}%" if st.get("battery") is not None else "-"
    sd = "-"
    if st.get("sd_remain_mb") is not None:
        sd = "NO SD" if st["sd_remain_mb"] == 0 else f"{st['sd_remain_mb'] / 1024:.1f}GB"
    video = f"{st.get('resolution', '')} {st.get('fps', '')}fps".strip() if st else ""
    err = f"  ! {c['error']}" if c.get("error") else ""
    return f"{c['id']:<10} {state:<12} {rec:>8}  batt {batt:>4}  sd {sd:>6}  {video}{err}"


def _print_status(snap: dict) -> None:
    s = snap["summary"]
    print(f"cameras {s['total']}  connected {s['connected']}  recording {s['recording']}")
    for c in snap["cameras"]:
        print("  " + _cam_line(c))


def _print_results(title: str, results: dict | None) -> bool:
    """Print {cam_id: CommandResult}; returns True if all ok."""
    if not results:
        return True
    ok = True
    print(title)
    for cid, r in results.items():
        ok &= bool(r.get("ok"))
        note = r.get("error") or ""
        lat = f" ({r['latency_ms']:.0f} ms)" if r.get("latency_ms") is not None else ""
        print(f"  {cid:<10} {'OK' if r.get('ok') else 'FAIL'}{lat}  {note}".rstrip())
    return ok


# ------------------------------------------------------------------ commands
def _selection(args) -> dict:
    return {"cameras": args.cameras or None}


def do_status(args) -> int:
    snap = call(args, "GET", "/api/cameras", timeout=10)
    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        return EXIT_OK
    _print_status(snap)
    return EXIT_OK


def do_start(args) -> int:
    session = call(args, "POST", "/api/record/start", {**_selection(args), "label": args.label})
    if args.json:
        print(json.dumps(session, ensure_ascii=False, indent=2))
        return EXIT_OK if all(r.get("ok") for r in (session.get("start") or {}).values()) else EXIT_FAIL
    print(f"session {session.get('session_id')}" + (f"  label {session['label']}" if session.get("label") else ""))
    _print_results("wake:", session.get("wake"))
    ok = _print_results("start:", session.get("start"))
    if session.get("start") and len(session["start"]) > 1:
        print(f"send skew {session.get('send_skew_ms')} ms")
    return EXIT_OK if ok else EXIT_FAIL


def do_stop(args) -> int:
    body = _selection(args)
    if args.no_sleep:
        body["sleep"] = False
    session = call(args, "POST", "/api/record/stop", body)
    stop = session.get("stop") or {}
    if args.json:
        print(json.dumps(session, ensure_ascii=False, indent=2))
        return EXIT_OK if all(r.get("ok") for r in (stop.get("result") or {}).values()) else EXIT_FAIL
    print(f"session {session.get('session_id')}")
    ok = _print_results("stop:", stop.get("result"))
    _print_results("sleep:", stop.get("sleep"))
    return EXIT_OK if ok else EXIT_FAIL


def _do_power(action: str):
    def run(args) -> int:
        res = call(args, "POST", f"/api/{action}", _selection(args))
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return EXIT_OK if all(r.get("ok") for r in res.values()) else EXIT_FAIL
        return EXIT_OK if _print_results(f"{action}:", res) else EXIT_FAIL
    return run


def do_mode(args) -> int:
    mode = int(args.mode, 0) if args.mode[0].isdigit() else args.mode
    results = {}
    for cid in args.cameras:
        results[cid] = call(args, "POST", f"/api/cameras/{cid}/mode", {"mode": mode})
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return EXIT_OK if all(r.get("ok") for r in results.values()) else EXIT_FAIL
    return EXIT_OK if _print_results("mode:", results) else EXIT_FAIL


def run(func, args) -> None:
    try:
        code = func(args)
    except NotRunning as e:
        print(f"osmo-ctl 앱이 실행 중이 아닙니다 (127.0.0.1:{_port(args)}: {e}).\n"
              "먼저 'osmo-ctl' (또는 'osmo-ctl serve')를 실행해 두세요. "
              "API 포트를 바꿨다면 --port 또는 OSMO_CTL_PORT 로 지정하세요.", file=sys.stderr)
        code = EXIT_NOT_RUNNING
    except ApiError as e:
        print(f"error: {e}", file=sys.stderr)
        code = EXIT_FAIL
    raise SystemExit(code)


def add_parsers(sub) -> None:
    def common(s, cameras: str | None = "*"):
        s.add_argument("--port", type=int, default=None,
                       help=f"API port of the running app (default {DEFAULT_PORT} or $OSMO_CTL_PORT)")
        s.add_argument("--json", action="store_true", help="print the raw JSON result")
        if cameras:
            s.add_argument("cameras", nargs=cameras, metavar="CAM",
                           help="camera ids from config.toml (default: all)")

    s = sub.add_parser("status", help="show camera status (running app)")
    common(s, cameras=None)
    s.set_defaults(func=lambda a: run(do_status, a))

    s = sub.add_parser("start", help="start recording (running app)")
    common(s)
    s.add_argument("-l", "--label", default=None, help="name stored in the session log")
    s.set_defaults(func=lambda a: run(do_start, a))

    s = sub.add_parser("stop", help="stop recording (running app)")
    common(s)
    s.add_argument("--no-sleep", action="store_true", help="do not put cameras to sleep after stopping")
    s.set_defaults(func=lambda a: run(do_stop, a))

    for action in ("sleep", "wake"):
        s = sub.add_parser(action, help=f"{action} cameras (running app)")
        common(s)
        s.set_defaults(func=lambda a, f=_do_power(action): run(f, a))

    s = sub.add_parser("mode", help="switch camera mode, e.g. 'mode video cam1 cam2' (running app)")
    s.add_argument("mode", help="video, photo, timelapse, slow_motion, hyperlapse, ... or a number")
    common(s, cameras="+")
    s.set_defaults(func=lambda a: run(do_mode, a))

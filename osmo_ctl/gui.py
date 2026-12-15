"""Desktop app (Qt) for the camera controller.

The camera manager runs on the same asyncio loop as the Qt UI (qasync).
Optionally the HTTP/WebSocket API is served from the same process so other
software can still start/stop recording.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import socket
import sys
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QApplication, QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel,
                               QMainWindow, QPlainTextEdit, QPushButton, QScrollArea, QSplitter,
                               QVBoxLayout, QWidget)

from .config import Config
from .manager import CameraManager

log = logging.getLogger(__name__)

MODES = ["video", "slow_motion", "timelapse", "hyperlapse", "photo", "super_night"]
STATE_COLORS = {"connected": "#3fb950", "pairing": "#d29922", "connecting": "#d29922",
                "error": "#f85149", "sleeping": "#4c8dff", "disconnected": "#8a94a0"}

STYLE = """
QWidget { background: #111418; color: #e6e9ed; font-size: 14px; }
QFrame#card { background: #1b2027; border: 1px solid #2a313a; border-radius: 10px; }
QFrame#card[recording="true"] { border: 2px solid #ff3b30; }
QLabel { background: transparent; }
QLabel.dim { color: #8a94a0; font-size: 12px; }
QPushButton { background: #252b33; border: 1px solid #2a313a; border-radius: 6px; padding: 6px 12px; }
QPushButton:hover { border-color: #4c8dff; }
QPushButton:disabled { color: #5a626c; }
QPushButton#start { background: #5a1512; border-color: #ff3b30; font-weight: bold; font-size: 15px; padding: 10px 18px; }
QPushButton#stop { font-weight: bold; font-size: 15px; padding: 10px 18px; }
QComboBox { background: #252b33; border: 1px solid #2a313a; border-radius: 6px; padding: 4px; }
QPlainTextEdit { background: #1b2027; border: 1px solid #2a313a; border-radius: 8px;
                 font-family: monospace; font-size: 12px; color: #aab3bd; }
QScrollArea { border: none; }
"""


def fmt_time(s: int | None) -> str:
    if s is None:
        return "-"
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def _dim(text: str = "") -> QLabel:
    lbl = QLabel(text)
    lbl.setProperty("class", "dim")
    return lbl


class CameraCard(QFrame):
    ROWS = [("mode", "모드"), ("video", "해상도"), ("battery", "배터리"),
            ("sd", "SD 잔량"), ("temp", "온도"), ("age", "상태 수신")]

    def __init__(self, win: "MainWindow", cam_id: str) -> None:
        super().__init__()
        self.win = win
        self.cam_id = cam_id
        self.setObjectName("card")
        self.setMinimumWidth(300)
        lay = QVBoxLayout(self)

        top = QHBoxLayout()
        self.dot = QLabel("●")
        self.name = QLabel()
        self.name.setStyleSheet("font-weight: bold; font-size: 16px;")
        self.rec = QLabel()
        self.rec.setStyleSheet("color: #ff3b30; font-weight: bold;")
        top.addWidget(self.dot)
        top.addWidget(self.name)
        top.addStretch()
        top.addWidget(self.rec)
        lay.addLayout(top)

        self.meta = _dim()
        self.meta.setWordWrap(True)
        lay.addWidget(self.meta)

        grid = QGridLayout()
        self.values: dict[str, QLabel] = {}
        for r, (key, title) in enumerate(self.ROWS):
            grid.addWidget(_dim(title), r, 0)
            self.values[key] = QLabel("-")
            grid.addWidget(self.values[key], r, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)

        row = QHBoxLayout()
        self.btn_conn = QPushButton("연결")
        self.btn_conn.clicked.connect(self._toggle_connect)
        self.btn_rec = QPushButton("● 녹화")
        self.btn_rec.clicked.connect(self._toggle_record)
        self.mode = QComboBox()
        self.mode.addItem("모드 변경…")
        self.mode.addItems(MODES)
        self.mode.activated.connect(self._set_mode)
        self.btn_sleep = QPushButton("슬립")
        self.btn_sleep.clicked.connect(
            lambda: self.win.run(self.win.manager.get(self.cam_id).sleep(), f"{self.cam_id} 슬립"))
        for w in (self.btn_conn, self.btn_rec, self.mode, self.btn_sleep):
            row.addWidget(w)
        lay.addLayout(row)
        self._snap: dict = {}

    def update_view(self, c: dict) -> None:
        self._snap = c
        s = c.get("status") or {}
        rec = bool(s.get("recording"))
        ready = c["state"] == "connected"
        linked = c["state"] in ("connected", "sleeping")

        self.dot.setStyleSheet(f"color: {STATE_COLORS.get(c['state'], '#8a94a0')}; font-size: 14px;")
        self.name.setText(c["name"])
        self.rec.setText(f"● REC {fmt_time(s.get('record_time_s'))}" if rec else "")
        err = f" — <span style='color:#f85149'>{c['error']}</span>" if c.get("error") else ""
        self.meta.setText(f"{c['id']} · {c['address']} · #{c['number']} · {c.get('model') or ''}"
                          f"<br>{c['state']}{err}")

        v = self.values
        if s:
            v["mode"].setText(f"{c.get('mode_name') or s['mode']} {c.get('mode_param') or ''}")
            v["video"].setText(f"{s['resolution']} / {s['fps']}fps / EIS {s['eis']}")
            bat = s["battery"]
            v["battery"].setText(f"<span style='color:#f85149'>{bat}%</span>" if bat <= 15 else f"{bat}%")
            if s["sd_remain_mb"] == 0:
                v["sd"].setText("<span style='color:#f85149'>SD 카드 없음/가득 참</span>")
            else:
                v["sd"].setText(f"{s['sd_remain_mb'] / 1024:.1f} GB ({fmt_time(s['sd_remain_time_s'])})")
            color = "#f85149" if s["temp_code"] >= 2 else "#d29922" if s["temp_code"] == 1 else "#e6e9ed"
            v["temp"].setText(f"<span style='color:{color}'>{s['temperature']}</span>")
        else:
            for key in ("mode", "video", "battery", "sd", "temp"):
                v[key].setText("-")
        age = c.get("status_age_s")
        v["age"].setText("-" if age is None else f"{age}s 전")

        self.btn_conn.setText("연결 해제" if linked else "연결")
        self.btn_conn.setEnabled(c["state"] not in ("connecting", "pairing"))
        self.btn_rec.setText("■ 종료" if rec else "● 녹화")
        self.btn_rec.setEnabled(ready)
        self.mode.setEnabled(ready and not rec)
        self.btn_sleep.setEnabled(ready and not rec)

        if self.property("recording") != rec:
            self.setProperty("recording", rec)
            self.style().unpolish(self)
            self.style().polish(self)

    def _toggle_connect(self) -> None:
        if self._snap.get("state") in ("connected", "sleeping"):
            self.win.run(self.win.manager.disconnect([self.cam_id]), f"{self.cam_id} 연결 해제")
        else:
            self.win.connect([self.cam_id])

    def _toggle_record(self) -> None:
        rec = bool((self._snap.get("status") or {}).get("recording"))
        self.win.record(not rec, [self.cam_id])

    def _set_mode(self, index: int) -> None:
        if index <= 0:
            return
        mode = MODES[index - 1]
        self.mode.setCurrentIndex(0)
        from .protocol.messages import CameraMode
        self.win.run(self.win.manager.get(self.cam_id).set_mode(CameraMode[mode.upper()]),
                     f"{self.cam_id} 모드 → {mode}")


class MainWindow(QMainWindow):
    def __init__(self, manager: CameraManager, api_url: str | None) -> None:
        super().__init__()
        self.manager = manager
        self.closed = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self.setWindowTitle("Osmo Action Controller")
        self.resize(1100, 760)

        root = QWidget()
        outer = QVBoxLayout(root)

        bar = QHBoxLayout()
        title = QLabel("Osmo Action Controller")
        title.setStyleSheet("font-size: 18px; font-weight: bold;")
        self.summary = _dim()
        self.summary.setStyleSheet("font-size: 14px;")
        api = _dim(f"API: {api_url}" if api_url else "API: 꺼짐")
        b_conn = QPushButton("전체 연결")
        b_conn.clicked.connect(lambda: self.connect(None))
        b_start = QPushButton("● 전체 녹화 시작")
        b_start.setObjectName("start")
        b_start.clicked.connect(lambda: self.record(True, None))
        b_stop = QPushButton("■ 전체 녹화 종료")
        b_stop.setObjectName("stop")
        b_stop.clicked.connect(lambda: self.record(False, None))
        for w in (title, self.summary):
            bar.addWidget(w)
        bar.addStretch()
        for w in (api, b_conn, b_start, b_stop):
            bar.addWidget(w)
        outer.addLayout(bar)

        cards_host = QWidget()
        grid = QGridLayout(cards_host)
        grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.cards: dict[str, CameraCard] = {}
        cols = 3 if len(manager.cameras) > 4 else 2
        for i, cam_id in enumerate(manager.cameras):
            card = CameraCard(self, cam_id)
            self.cards[cam_id] = card
            grid.addWidget(card, i // cols, i % cols)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(cards_host)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)

        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(scroll)
        split.addWidget(self.log_view)
        split.setSizes([560, 180])
        outer.addWidget(split)
        self.setCentralWidget(root)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(500)
        self.refresh()
        self._spawn(self._event_pump())

    # ------------------------------------------------------------ helpers
    def log(self, msg: str) -> None:
        self.log_view.appendPlainText(f"{time.strftime('%H:%M:%S')}  {msg}")

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    def run(self, coro, desc: str) -> None:
        async def wrapper():
            try:
                res = await coro
                if hasattr(res, "ok") and not res.ok:
                    self.log(f"{desc} 실패: {res.error}")
                elif hasattr(res, "ok"):
                    self.log(f"{desc} OK")
            except Exception as e:
                self.log(f"{desc} 오류: {e}")
        self._spawn(wrapper())

    def connect(self, ids: list[str] | None) -> None:
        async def go():
            errors = await self.manager.connect(ids)
            bad = {k: e for k, e in errors.items() if e}
            self.log("연결 오류: " + " / ".join(f"{k}: {e}" for k, e in bad.items()) if bad else "연결 완료")
        self.log("연결 시도… (처음 연결하는 카메라는 화면의 승인 팝업을 눌러 주세요)")
        self._spawn(go())

    def record(self, start: bool, ids: list[str] | None) -> None:
        async def go():
            if start:
                s = await self.manager.start_recording(ids)
                res, extra = s.get("start") or {}, f" | 전송 편차 {s.get('send_skew_ms')}ms"
            else:
                s = await self.manager.stop_recording(ids)
                res, extra = (s.get("stop") or {}).get("result", {}), ""
            parts = []
            for k, v in res.items():
                p = f"{k}={'OK' if v['ok'] else 'FAIL'}"
                if v.get("latency_ms"):
                    p += f"({v['latency_ms']}ms)"
                if v.get("error"):
                    p += f" {v['error']}"
                parts.append(p)
            self.log(f"{'녹화 시작' if start else '녹화 종료'}: " + ", ".join(parts) + extra)
        self._spawn(go())

    def refresh(self) -> None:
        snap = self.manager.snapshot()
        s = snap["summary"]
        self.summary.setText(f"카메라 {s['total']}대 · 연결 {s['connected']} · 녹화 중 {s['recording']}")
        for c in snap["cameras"]:
            self.cards[c["id"]].update_view(c)

    async def _event_pump(self) -> None:
        q = self.manager.events.subscribe()
        try:
            while True:
                e = await q.get()
                kind = e.get("type")
                if kind == "state":
                    self.log(f"{e['camera']}: {e['state']}" + (f" ({e['error']})" if e.get("error") else ""))
                elif kind == "recording":
                    self.log(f"{e['camera']}: 녹화 {'시작됨' if e['recording'] else '종료됨'}")
                elif kind == "warning":
                    self.log(f"{e['camera']}: 경고 {e['message']}")
        finally:
            self.manager.events.unsubscribe(q)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self.closed.set()
        event.accept()

    async def aclose(self) -> None:
        for t in list(self._tasks):
            t.cancel()


# ---------------------------------------------------------------------- run
def _port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


async def _amain(cfg: Config, api_host: str, api_port: int | None) -> None:
    manager = CameraManager(cfg)

    server = None
    api_url = None
    if api_port:
        if _port_free(api_host, api_port):
            import uvicorn

            from .api import create_app

            class EmbeddedServer(uvicorn.Server):
                @contextlib.contextmanager
                def capture_signals(self):  # the Qt app owns signal handling
                    yield

            app = create_app(manager, manage_lifecycle=False)
            server = EmbeddedServer(uvicorn.Config(app, host=api_host, port=api_port, log_level="warning"))
            api_url = f"http://{'localhost' if api_host in ('0.0.0.0', '127.0.0.1') else api_host}:{api_port}"
        else:
            log.warning("API port %d is busy; API disabled", api_port)

    win = MainWindow(manager, api_url)
    win.show()
    if api_port and not server:
        win.log(f"API 포트 {api_port}가 사용 중이라 API를 끕니다 (--api-port로 변경)")

    server_task = asyncio.ensure_future(server.serve()) if server else None
    if api_url:
        win.log(f"API 실행 중: {api_url}/docs")
    await manager.start()
    if cfg.auto_connect:
        win.log("자동 연결 시작… (처음 연결하는 카메라는 화면의 승인 팝업을 눌러 주세요)")

    await win.closed.wait()

    win.log("종료 중…")
    if server:
        server.should_exit = True
    await win.aclose()
    try:
        await asyncio.wait_for(manager.shutdown(), 10)
    except asyncio.TimeoutError:
        log.warning("camera disconnect timed out")
    if server_task:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(server_task, 5)


def _select_qt_platform() -> None:
    """Prefer Wayland when the session has it, fall back to X11 (xcb).

    WSLg has no libxcb-cursor by default, so xcb fails there; Wayland works.
    On a desktop Ubuntu session either works.
    """
    import os
    if "QT_QPA_PLATFORM" not in os.environ and os.environ.get("WAYLAND_DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "wayland;xcb"


def show_error(message: str) -> None:
    from PySide6.QtWidgets import QMessageBox
    _select_qt_platform()
    app = QApplication.instance() or QApplication(sys.argv)  # noqa: F841 (keep alive)
    QMessageBox.critical(None, "Osmo Action Controller", message)


def run_app(cfg: Config, api_host: str = "0.0.0.0", api_port: int | None = 8000) -> None:
    import qasync

    _select_qt_platform()
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Osmo Action Controller")
    # Closing the window must not stop the loop before cameras are disconnected;
    # _amain returns after cleanup and that ends the app.
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(STYLE)
    font = QFont()
    font.setFamilies(["Noto Sans CJK KR", "NanumGothic", "Malgun Gothic", "sans-serif"])
    app.setFont(font)

    # Ctrl+C in the terminal closes the window.
    signal.signal(signal.SIGINT, lambda *_: [w.close() for w in app.topLevelWidgets()])
    keepalive = QTimer()
    keepalive.timeout.connect(lambda: None)  # let Python handle signals
    keepalive.start(250)

    qasync.run(_amain(cfg, api_host, api_port))

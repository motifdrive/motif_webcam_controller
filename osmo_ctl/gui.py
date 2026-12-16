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
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QHBoxLayout, QHeaderView,
                               QLabel, QMainWindow, QPlainTextEdit, QPushButton, QSplitter,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from .client import DEFAULT_PORT
from .config import Config
from .manager import CameraManager

log = logging.getLogger(__name__)

MODES = ["video", "slow_motion", "timelapse", "hyperlapse", "photo", "super_night"]
STATE_COLORS = {"connected": "#3fb950", "pairing": "#d29922", "connecting": "#d29922",
                "error": "#f85149", "sleeping": "#4c8dff", "disconnected": "#8a94a0"}

STYLE = """
QWidget { background: #111418; color: #e6e9ed; font-size: 14px; }
QTableWidget { background: #1b2027; border: 1px solid #2a313a; border-radius: 8px;
               gridline-color: #2a313a; }
QTableWidget::item { padding: 0 6px; }
QHeaderView::section { background: #161a20; color: #8a94a0; border: none;
                       border-bottom: 1px solid #2a313a; border-right: 1px solid #2a313a;
                       padding: 6px 8px; font-size: 12px; }
QWidget#cell { background: transparent; }
QLabel { background: transparent; }
QLabel.dim { color: #8a94a0; font-size: 12px; }
QPushButton { background: #252b33; border: 1px solid #2a313a; border-radius: 6px; padding: 6px 12px; }
QPushButton:hover { border-color: #4c8dff; }
QPushButton:disabled { color: #5a626c; }
QPushButton#start { background: #5a1512; border-color: #ff3b30; font-weight: bold; }
QPushButton#stop { font-weight: bold; }
QPushButton#rec { font-weight: bold; }
QCheckBox#sleepopt { background: #1b2027; border: 1px solid #2a313a; border-radius: 6px;
                     padding: 5px 10px; spacing: 8px; font-weight: bold; }
QCheckBox#sleepopt:hover { border-color: #4c8dff; }
QCheckBox#sleepopt:checked { border-color: #4c8dff; }
QCheckBox::indicator { width: 18px; height: 18px; border: 2px solid #8a94a0; border-radius: 4px;
                       background: #111418; }
QCheckBox::indicator:hover { border-color: #4c8dff; }
QCheckBox::indicator:checked { background: #4c8dff; border-color: #4c8dff; image: url(@CHECK@); }
QComboBox { background: #252b33; border: 1px solid #2a313a; border-radius: 6px; padding: 4px; }
QPlainTextEdit { background: #1b2027; border: 1px solid #2a313a; border-radius: 8px;
                 font-family: monospace; font-size: 12px; color: #aab3bd; }
"""


def stylesheet() -> str:
    check = (Path(__file__).parent / "web" / "check.svg").as_posix()
    return STYLE.replace("@CHECK@", check)


def fmt_time(s: int | None) -> str:
    if s is None:
        return "-"
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def _dim(text: str = "") -> QLabel:
    lbl = QLabel(text)
    lbl.setProperty("class", "dim")
    return lbl


# Table columns: (key, header). Keys starting with "c_" hold controls.
COLUMNS = [("name", "카메라"), ("state", "연결 상태"), ("rec", "녹화"), ("c_rec", "녹화 제어"),
           ("c_sleep", "슬립"), ("c_mode", "모드 변경"), ("mode", "모드"),
           ("video", "해상도 / FPS / EIS"), ("battery", "배터리"), ("sd", "SD 잔량"),
           ("temp", "온도"), ("age", "수신"), ("c_conn", "연결")]
COL = {key: i for i, (key, _) in enumerate(COLUMNS)}
STATUS_KEYS = [k for k, _ in COLUMNS if not k.startswith("c_")]

C_FG, C_DIM, C_RED, C_YEL, C_BLUE = "#e6e9ed", "#8a94a0", "#f85149", "#d29922", "#4c8dff"
ROW_BG, ALL_BG, REC_BG = QColor("#1b2027"), QColor("#202a36"), QColor("#3a1714")


def _cell_host(*widgets: QWidget) -> QWidget:
    """Wrap control widgets so they sit centred in a table cell."""
    host = QWidget()
    host.setObjectName("cell")
    lay = QHBoxLayout(host)
    lay.setContentsMargins(4, 2, 4, 2)
    lay.setSpacing(4)
    for w in widgets:
        lay.addWidget(w)
    return host


def _mode_combo(placeholder: str) -> QComboBox:
    box = QComboBox()
    box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    box.setMinimumContentsLength(9)
    box.view().setMinimumWidth(160)
    box.addItem(placeholder)
    box.addItems(MODES)
    return box


def mode_text(c: dict, s: dict) -> str:
    return f"{c.get('mode_name') or s['mode']} {c.get('mode_param') or ''}".strip()


def video_text(s: dict) -> str:
    return f"{s['resolution']} / {s['fps']}fps / EIS {s['eis']}"


def video_key(s: dict) -> str:
    """What is compared between cameras: the shown text plus the FOV code."""
    return f"{video_text(s)} / FOV {s.get('fov_code', '?')}"


def setting_mismatch(cams: list[dict]) -> dict[str, dict[str, str]]:
    """camera id -> {"mode"/"video": what the other cameras mostly use} for every camera
    whose setting differs from the majority (all of them when there is no majority).
    Only shown in red: different settings may be intended, nothing is blocked."""
    out: dict[str, dict[str, str]] = {}
    have = [(c, c["status"]) for c in cams if c.get("status")]
    for key, value in (("mode", lambda c, s: mode_text(c, s)), ("video", lambda c, s: video_key(s))):
        vals = {c["id"]: value(c, s) for c, s in have}
        if len(set(vals.values())) < 2:
            continue
        counts: dict[str, int] = {}
        for v in vals.values():
            counts[v] = counts.get(v, 0) + 1
        top = max(counts.values())
        majority = [v for v, n in counts.items() if n == top]
        common = majority[0] if len(majority) == 1 else None
        for cid, v in vals.items():
            if v != common:
                others = sorted({o for i, o in vals.items() if i != cid and o != v})
                out.setdefault(cid, {})[key] = common or ", ".join(others)
    return out


class _Row:
    """One table row: status cells as QTableWidgetItems, controls as cell widgets."""

    def __init__(self, win: "MainWindow", row: int) -> None:
        self.win = win
        self.row = row
        self.items: dict[str, QTableWidgetItem] = {}
        for key in STATUS_KEYS:
            it = QTableWidgetItem("-")
            it.setFlags(Qt.ItemFlag.ItemIsEnabled)
            it.setTextAlignment(Qt.AlignmentFlag.AlignVCenter
                                | (Qt.AlignmentFlag.AlignLeft if key == "name" else Qt.AlignmentFlag.AlignHCenter))
            win.table.setItem(row, COL[key], it)
            self.items[key] = it
        self._bg: QColor | None = None

    def put(self, key: str, text: str, color: str = C_FG, tip: str | None = None) -> None:
        it = self.items[key]
        if it.text() != text:
            it.setText(text)
        it.setForeground(QBrush(QColor(color)))
        if tip is not None and it.toolTip() != tip:
            it.setToolTip(tip)

    def set_bg(self, color: QColor) -> None:
        if self._bg == color:
            return
        self._bg = color
        for it in self.items.values():
            it.setBackground(QBrush(color))

    def set_cell(self, key: str, *widgets: QWidget) -> None:
        self.win.table.setCellWidget(self.row, COL[key], _cell_host(*widgets))


class CameraRow(_Row):
    def __init__(self, win: "MainWindow", row: int, cam_id: str) -> None:
        super().__init__(win, row)
        self.cam_id = cam_id
        bold = QFont()
        bold.setBold(True)
        self.items["name"].setFont(bold)

        self.btn_conn = QPushButton("연결")
        self.btn_conn.setMinimumWidth(90)
        self.btn_conn.clicked.connect(self._toggle_connect)
        self.btn_rec = QPushButton("● 녹화")
        self.btn_rec.setMinimumWidth(90)
        self.btn_rec.setObjectName("rec")
        self.btn_rec.clicked.connect(self._toggle_record)
        self.mode = _mode_combo("모드…")
        self.mode.activated.connect(self._set_mode)
        self.btn_sleep = QPushButton("슬립")
        self.btn_sleep.setMinimumWidth(70)
        self.btn_sleep.clicked.connect(self._toggle_sleep)
        self.set_cell("c_conn", self.btn_conn)
        self.set_cell("c_rec", self.btn_rec)
        self.set_cell("c_mode", self.mode)
        self.set_cell("c_sleep", self.btn_sleep)
        self._snap: dict = {}

    def update_view(self, c: dict, mismatch: dict[str, str] | None = None) -> None:
        mismatch = mismatch or {}
        self._snap = c
        s = c.get("status") or {}
        rec = bool(s.get("recording"))
        ready = c["state"] == "connected"
        asleep = bool(c.get("asleep"))
        linked = c["state"] in ("connected", "sleeping")

        meta = f"{c['id']} · {c['address']} · #{c['number']} · {c.get('model') or ''}"
        self.put("name", c["name"], tip=meta)
        err = c.get("error")
        self.put("state", f"● {c['state']}" + (" ⚠" if err else ""),
                 STATE_COLORS.get(c["state"], C_DIM), tip=err or c["state"])
        if rec:
            self.put("rec", f"● REC {fmt_time(s.get('record_time_s'))}", "#ff3b30")
        elif asleep:
            self.put("rec", f"☾ 슬립 {fmt_time(c.get('sleep_s'))}", C_BLUE)
        else:
            self.put("rec", "-", C_DIM)

        if s:
            m = mismatch.get("mode")
            self.put("mode", mode_text(c, s), C_RED if m else C_FG,
                     tip=f"다른 카메라와 다름 (다른 카메라: {m})" if m else "")
            m = mismatch.get("video")
            self.put("video", video_text(s) + (" ⚠" if m else ""), C_RED if m else C_FG,
                     tip=(f"{video_key(s)}\n다른 카메라와 다름 (다른 카메라: {m})" if m else video_key(s)))
            bat = s["battery"]
            self.put("battery", f"{bat}%", C_RED if bat <= 15 else C_FG)
            if s["sd_remain_mb"] == 0:
                self.put("sd", "없음/가득 참", C_RED)
            else:
                self.put("sd", f"{s['sd_remain_mb'] / 1024:.1f} GB",
                         tip=f"녹화 가능 {fmt_time(s['sd_remain_time_s'])}")
            tc = s["temp_code"]
            self.put("temp", str(s["temperature"]), C_RED if tc >= 2 else C_YEL if tc == 1 else C_FG)
        else:
            for key in ("mode", "video", "battery", "sd", "temp"):
                self.put(key, "-", C_DIM)
        age = c.get("status_age_s")
        self.put("age", "-" if age is None else f"{age}s 전", C_DIM)
        self.set_bg(REC_BG if rec else ROW_BG)

        self.btn_conn.setText("연결 해제" if linked else "연결")
        self.btn_conn.setEnabled(c["state"] not in ("connecting", "pairing"))
        self.btn_rec.setText("■ 종료" if rec else "● 녹화")
        self.btn_rec.setEnabled((ready or asleep) and not self.win.busy)  # asleep: wakes, then records
        self.mode.setEnabled(ready and not rec)
        self.btn_sleep.setText("깨우기" if asleep else "슬립")
        self.btn_sleep.setEnabled(asleep or (ready and not rec))

    def _toggle_connect(self) -> None:
        if self._snap.get("state") in ("connected", "sleeping"):
            self.win.run(self.win.manager.disconnect([self.cam_id]), f"{self.cam_id} 연결 해제")
        else:
            self.win.connect([self.cam_id])

    def _toggle_sleep(self) -> None:
        cam = self.win.manager.get(self.cam_id)
        if self._snap.get("asleep"):
            self.win.run(cam.wake(), f"{self.cam_id} 깨우기")
        else:
            self.win.run(cam.sleep(), f"{self.cam_id} 슬립")

    def _toggle_record(self) -> None:
        rec = bool((self._snap.get("status") or {}).get("recording"))
        self.win.record(not rec, [self.cam_id])

    def _set_mode(self, index: int) -> None:
        if index <= 0:
            return
        mode = MODES[index - 1]
        self.mode.setCurrentIndex(0)
        self.win.set_mode(mode, [self.cam_id])


class AllRow(_Row):
    """Top row: aggregate status and controls that act on every camera."""

    def __init__(self, win: "MainWindow", row: int) -> None:
        super().__init__(win, row)
        bold = QFont()
        bold.setBold(True)
        for it in self.items.values():
            it.setFont(bold)
        self.set_bg(ALL_BG)

        self.btn_conn = QPushButton("전체 연결")
        self.btn_conn.setMinimumWidth(90)
        self.btn_conn.clicked.connect(self._toggle_connect)
        self.btn_start = QPushButton("● 전체 시작")
        self.btn_start.setObjectName("start")
        self.btn_start.clicked.connect(lambda: self.win.record(True, None))
        self.btn_stop = QPushButton("■ 전체 종료")
        self.btn_stop.setObjectName("stop")
        self.btn_stop.clicked.connect(lambda: self.win.record(False, None))
        self.mode = _mode_combo("전체 모드…")
        self.mode.activated.connect(self._set_mode)
        self.btn_sleep = QPushButton("슬립")
        self.btn_sleep.clicked.connect(lambda: self._power(sleep=True))
        self.btn_wake = QPushButton("깨우기")
        self.btn_wake.clicked.connect(lambda: self._power(sleep=False))
        self.set_cell("c_conn", self.btn_conn)
        self.set_cell("c_rec", self.btn_start, self.btn_stop)
        self.set_cell("c_mode", self.mode)
        self.set_cell("c_sleep", self.btn_sleep, self.btn_wake)
        self._cams: list[dict] = []

    def _ids(self, pred) -> list[str]:
        return [c["id"] for c in self._cams if pred(c)]

    def update_view(self, cams: list[dict]) -> None:
        self._cams = cams
        n = len(cams)
        stat = [c.get("status") or {} for c in cams]
        linked = sum(c["state"] in ("connected", "sleeping") for c in cams)
        rec = sum(bool(s.get("recording")) for s in stat)
        asleep = sum(bool(c.get("asleep")) for c in cams)
        ready_idle = [c for c, s in zip(cams, stat) if c["state"] == "connected" and not s.get("recording")]

        self.put("name", f"전체 ({n}대)")
        self.put("state", f"연결 {linked}/{n}", C_FG if linked == n else C_YEL if linked else C_DIM)
        self.put("rec", f"녹화 {rec}/{n}" + (f" · 슬립 {asleep}" if asleep else ""),
                 "#ff3b30" if rec else C_DIM)
        modes = {mode_text(c, s) for c, s in zip(cams, stat) if s}
        self.put("mode", "-" if not modes else next(iter(modes)) if len(modes) == 1 else "카메라별 다름 ⚠",
                 C_RED if len(modes) > 1 else C_FG,
                 tip="\n".join(sorted(modes)) if len(modes) > 1 else "")
        videos = {video_key(s) for s in stat if s}
        self.put("video", "-" if not videos else video_text(next(s for s in stat if s)) if len(videos) == 1
                 else "카메라별 다름 ⚠", C_RED if len(videos) > 1 else C_FG,
                 tip="\n".join(sorted(videos)) if len(videos) > 1 else "")
        bats = [s["battery"] for s in stat if s]
        self.put("battery", f"최저 {min(bats)}%" if bats else "-",
                 C_RED if bats and min(bats) <= 15 else C_FG)
        sds = [s for s in stat if s]
        if sds:
            low = min(sds, key=lambda s: s["sd_remain_mb"])
            self.put("sd", "없음/가득 참" if low["sd_remain_mb"] == 0
                     else f"최저 {low['sd_remain_mb'] / 1024:.1f} GB",
                     C_RED if low["sd_remain_mb"] == 0 else C_FG)
            hot = max(sds, key=lambda s: s["temp_code"])
            self.put("temp", "정상" if hot["temp_code"] == 0 else str(hot["temperature"]),
                     C_RED if hot["temp_code"] >= 2 else C_YEL if hot["temp_code"] == 1 else C_FG)
        else:
            for key in ("sd", "temp"):
                self.put(key, "-", C_DIM)
        ages = [c["status_age_s"] for c in cams if c.get("status_age_s") is not None]
        self.put("age", f"최대 {max(ages)}s" if ages else "-", C_DIM)

        all_linked = n > 0 and linked == n
        self.btn_conn.setText("전체 해제" if all_linked else "전체 연결")
        self.btn_start.setEnabled(not self.win.busy and n > 0)
        self.btn_stop.setEnabled(not self.win.busy and n > 0)
        self.mode.setEnabled(bool(ready_idle))
        self.btn_sleep.setEnabled(bool(ready_idle))
        self.btn_wake.setEnabled(asleep > 0)

    def _toggle_connect(self) -> None:
        if self._cams and all(c["state"] in ("connected", "sleeping") for c in self._cams):
            self.win.run(self.win.manager.disconnect(None), "전체 연결 해제")
        else:
            ids = self._ids(lambda c: c["state"] not in ("connected", "sleeping", "connecting", "pairing"))
            if ids:
                self.win.connect(ids)

    def _power(self, sleep: bool) -> None:
        m = self.win.manager
        if sleep:
            ids = self._ids(lambda c: c["state"] == "connected" and not (c.get("status") or {}).get("recording"))
            self.win.run_many(m.sleep(ids), "슬립")
        else:
            ids = self._ids(lambda c: c.get("asleep"))
            self.win.log("슬립 중인 카메라 깨우는 중… (몇 초 걸립니다)")
            self.win.run_many(m.wake(ids), "깨우기")

    def _set_mode(self, index: int) -> None:
        if index <= 0:
            return
        mode = MODES[index - 1]
        self.mode.setCurrentIndex(0)
        ids = self._ids(lambda c: c["state"] == "connected" and not (c.get("status") or {}).get("recording"))
        self.win.set_mode(mode, ids)


class MainWindow(QMainWindow):
    def __init__(self, manager: CameraManager, api_url: str | None) -> None:
        super().__init__()
        self.manager = manager
        self.closed = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self.setWindowTitle("Osmo Action Controller")
        self.resize(1600, 760)

        root = QWidget()
        outer = QVBoxLayout(root)

        bar = QHBoxLayout()
        title = QLabel("Osmo Action Controller")
        title.setStyleSheet("font-size: 18px; font-weight: bold;")
        self.summary = _dim()
        self.summary.setStyleSheet("font-size: 14px;")
        api = _dim(f"API: {api_url}" if api_url else "API: 꺼짐")
        self.busy = False        # a record start/stop (incl. wake-up) is in progress
        self.gps_label = _dim()
        self.gps_label.setStyleSheet("font-size: 13px; margin-left: 16px;")
        for w in (title, self.summary, self.gps_label):
            bar.addWidget(w)
        bar.addStretch()
        # Applies to every stop (all-cameras row and per-camera rows); default from config.
        self.sleep_after_stop = QCheckBox("녹화 종료 후 슬립")
        self.sleep_after_stop.setObjectName("sleepopt")
        self.sleep_after_stop.setChecked(manager.config.sleep_after_record)
        self.sleep_after_stop.setToolTip("체크: 녹화를 종료하면 카메라를 슬립으로 전환 (다음 녹화 시 자동으로 깨움)\n"
                                         "해제: 녹화만 종료하고 카메라는 켜 둠")
        bar.addWidget(self.sleep_after_stop)
        bar.addSpacing(16)
        bar.addWidget(api)
        outer.addLayout(bar)

        # Row 0 controls every camera; one row per camera below it.
        self.table = QTableWidget(len(manager.cameras) + 1, len(COLUMNS))
        self.table.setHorizontalHeaderLabels([h for _, h in COLUMNS])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.table.verticalHeader().setDefaultSectionSize(46)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setWordWrap(False)
        self.all_row = AllRow(self, 0)
        self.rows: dict[str, CameraRow] = {}
        for i, cam_id in enumerate(manager.cameras, start=1):
            self.rows[cam_id] = CameraRow(self, i, cam_id)
        hdr = self.table.horizontalHeader()
        hdr.setHighlightSections(False)
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        # ResizeToContents ignores cell widgets: give control columns a fixed width
        # that fits the widest widget (and its longest label).
        for key, _ in COLUMNS:
            if key.startswith("c_"):
                col = COL[key]
                width = max(self.table.cellWidget(r, col).sizeHint().width()
                            for r in range(self.table.rowCount()))
                hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
                self.table.setColumnWidth(col, width + 8)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)

        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.table)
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

    def run_many(self, coro, desc: str) -> None:
        """Run a manager call returning {cam_id: CommandResult dict} and log one line."""
        async def wrapper():
            try:
                res = await coro
                self.log(f"{desc}: " + (", ".join(
                    f"{k}={'OK' if v['ok'] else 'FAIL ' + str(v.get('error'))}" for k, v in res.items())
                    or "대상 없음"))
            except Exception as e:
                self.log(f"{desc} 오류: {e}")
        self._spawn(wrapper())

    def set_mode(self, mode: str, ids: list[str]) -> None:
        from .protocol.messages import CameraMode
        if not ids:
            self.log("모드 변경: 대상 카메라 없음 (연결되어 있고 녹화 중이 아닌 카메라만 변경)")
            return
        for cam_id in ids:
            self.run(self.manager.get(cam_id).set_mode(CameraMode[mode.upper()]), f"{cam_id} 모드 → {mode}")

    def connect(self, ids: list[str] | None) -> None:
        async def go():
            errors = await self.manager.connect(ids)
            bad = {k: e for k, e in errors.items() if e}
            self.log("연결 오류: " + " / ".join(f"{k}: {e}" for k, e in bad.items()) if bad else "연결 완료")
        self.log("연결 시도… (처음 연결하는 카메라는 화면의 승인 팝업을 눌러 주세요)")
        self._spawn(go())

    def record(self, start: bool, ids: list[str] | None) -> None:
        if self.busy:
            self.log("이전 녹화 명령을 처리 중입니다. 끝난 뒤 다시 눌러 주세요.")
            return
        self.busy = True
        self.refresh()

        async def go():
            try:
                await run()
            finally:
                self.busy = False
                self.refresh()

        async def run():
            if start:
                if any(self.manager.get(i).asleep for i in (ids or self.manager.cameras)):
                    self.log("슬립 중인 카메라 깨우는 중… (몇 초 걸립니다)")
                s = await self.manager.start_recording(ids)
                res, extra = s.get("start") or {}, f" | 전송 편차 {s.get('send_skew_ms')}ms"
                for k, w in (s.get("wake") or {}).items():
                    self.log(f"{k} 깨우기 {'OK' if w['ok'] else '실패'}"
                             + (f" ({w['latency_ms'] / 1000:.1f}s)" if w.get("latency_ms") else "")
                             + (f": {w['error']}" if not w["ok"] else ""))
            else:
                s = await self.manager.stop_recording(ids, sleep=self.sleep_after_stop.isChecked())
                res, extra = (s.get("stop") or {}).get("result", {}), ""
                slept = (s.get("stop") or {}).get("sleep")
                if slept:
                    extra = " | 슬립: " + ", ".join(f"{k}={'OK' if v['ok'] else 'FAIL ' + str(v['error'])}"
                                                    for k, v in slept.items())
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
        self.summary.setText(f"카메라 {s['total']}대 · 연결 {s['connected']} · 녹화 중 {s['recording']}"
                             + (" · 처리 중…" if self.busy else ""))
        self._update_gps(snap.get("gps"))
        self.all_row.update_view(snap["cameras"])
        mismatch = setting_mismatch(snap["cameras"])
        for c in snap["cameras"]:
            self.rows[c["id"]].update_view(c, mismatch.get(c["id"]))

    def _update_gps(self, g: dict | None) -> None:
        if g is None:
            text, color = "GPS: 꺼짐", C_DIM
        elif g["error"]:
            text, color = f"GPS: {g['error']} · 시각만 송신 {g['push_rate_hz']}Hz", C_RED
        elif not g["receiving"]:
            text, color = f"GPS: NMEA 수신 없음 ({g['source']}) · 시각만 송신 {g['push_rate_hz']}Hz", C_RED
        elif not g["fix"]:
            text = (f"GPS: 위치 없음 (품질 {g['quality'] or 0}, {g['satellites'] or 0}위성)"
                    f" · 시각만 송신 {g['push_rate_hz']}Hz")
            color = C_YEL
        else:
            f = g["fix"]
            text = (f"GPS: {f['quality_name']} · {f['satellites']}위성 · {f['lat']:.6f}, {f['lon']:.6f}"
                    f" · 시각+위치 송신 {g['push_rate_hz']}Hz")
            color = STATE_COLORS["connected"] if f["quality"] in (4, 5) else C_YEL
        self.gps_label.setText(text)
        self.gps_label.setStyleSheet(f"font-size: 13px; margin-left: 16px; color: {color};")
        if g:
            self.gps_label.setToolTip(f"소스: {g['source']}\n시각 기준: PC 시스템 시각\n"
                                      f"보낸 횟수: {g['pushes']} (위치 포함 {g['pushes_with_position']})")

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
                elif kind == "session" and e.get("action") == "resume":
                    self.log(f"이전 녹화 세션 {e['session']['session_id']} 이어받음 "
                             "(앱 재시작 전부터 녹화 중)")
                elif kind == "session" and e.get("action") == "stop" \
                        and (e["session"].get("stop") or {}).get("stopped_while_app_down"):
                    self.log(f"이전 녹화 세션 {e['session']['session_id']}: "
                             "앱이 꺼져 있는 동안 녹화가 종료됨 (로그에 기록)")
                elif kind == "power":
                    if e.get("waking"):
                        self.log(f"{e['camera']}: 깨우는 중")
                    elif "asleep" in e:
                        self.log(f"{e['camera']}: {'슬립 진입' if e['asleep'] else '깨어남'}")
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
    # Qt's modal loop never returns to Python, so Python's Ctrl+C handler would not run.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    _select_qt_platform()
    app = QApplication.instance() or QApplication(sys.argv)  # noqa: F841 (keep alive)
    QMessageBox.critical(None, "Osmo Action Controller", message)


def run_app(cfg: Config, api_host: str = "127.0.0.1", api_port: int | None = DEFAULT_PORT) -> None:
    import qasync

    _select_qt_platform()
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Osmo Action Controller")
    # Closing the window must not stop the loop before cameras are disconnected;
    # _amain returns after cleanup and that ends the app.
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(stylesheet())
    font = QFont()
    font.setFamilies(["Noto Sans CJK KR", "NanumGothic", "Malgun Gothic", "sans-serif"])
    app.setFont(font)

    # Ctrl+C in the terminal closes the window.
    signal.signal(signal.SIGINT, lambda *_: [w.close() for w in app.topLevelWidgets()])
    keepalive = QTimer()
    keepalive.timeout.connect(lambda: None)  # let Python handle signals
    keepalive.start(250)

    qasync.run(_amain(cfg, api_host, api_port))

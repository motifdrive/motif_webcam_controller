"""Allow only one osmo-ctl app/server per machine.

Two instances would both connect to the same cameras (BlueZ shares one BLE link
between processes) and both push GPS and send commands. The lock is an flock on a
file in /tmp: the OS releases it when the process ends, also after a crash or
kill -9, so a stale lock file never blocks the next start.
"""

from __future__ import annotations

import fcntl
import os
import tempfile
from pathlib import Path

LOCK_PATH = Path(tempfile.gettempdir()) / "osmo-ctl.lock"

_held: int | None = None   # fd kept open for the life of the process


class AlreadyRunning(RuntimeError):
    def __init__(self, pid: int | None, path: Path) -> None:
        self.pid = pid
        self.path = path
        who = f" (PID {pid})" if pid else ""
        super().__init__(
            f"osmo-ctl이 이미 실행 중입니다{who}. 같은 카메라에 두 개가 동시에 연결되면 "
            "명령과 GPS 송신이 겹치므로 하나만 실행할 수 있습니다.\n"
            "실행 중인 창을 사용하거나, 그 프로그램을 종료한 뒤 다시 실행하세요.\n"
            f"(잠금 파일: {path})")


def _read_pid(fd: int) -> int | None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        return int(os.read(fd, 32).decode().strip() or 0) or None
    except (OSError, ValueError):
        return None


def acquire(path: Path = LOCK_PATH) -> None:
    """Take the machine-wide lock or raise AlreadyRunning. Idempotent in one process."""
    global _held
    if _held is not None:
        return
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
        writable = True
    except PermissionError:          # created by another user: a read-only fd can still lock
        fd = os.open(path, os.O_RDONLY)
        writable = False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pid = _read_pid(fd)
        os.close(fd)
        raise AlreadyRunning(pid, path) from None
    if writable:
        try:
            os.fchmod(fd, 0o666)     # let other users take it after us
        except OSError:
            pass
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
    _held = fd


def release() -> None:
    global _held
    if _held is not None:
        os.close(_held)
        _held = None

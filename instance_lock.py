"""Single-instance lock for one bot data directory.

Two bot processes writing the same journal/ledger is how data corruption and
duplicate orders happen. Every instance holds ``data/bot.lock`` with its PID;
a second instance in the same directory refuses to start.

Isolated instances (a test copy with its own data folder) are unaffected
because each directory has its own lock file.
"""

import os
from pathlib import Path

LOCK_NAME = "bot.lock"


def pid_alive(pid: int) -> bool:
    """True if `pid` is a running process. Never signals the process."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)  # never reached on Windows
        return True
    except OSError:
        return False


def acquire(lock_path: Path | str) -> Path | None:
    """Takes the lock. Returns the path, or None if another live instance holds it."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.exists():
        try:
            pid = int(lock_path.read_text(encoding="utf-8").strip().split()[0])
        except Exception:
            pid = 0
        if pid and pid != os.getpid() and pid_alive(pid):
            return None
    lock_path.write_text(str(os.getpid()), encoding="utf-8")
    return lock_path


def release(lock_path: Path | str | None) -> None:
    """Removes the lock only if this process still owns it."""
    if not lock_path:
        return
    try:
        p = Path(lock_path)
        if p.exists() and p.read_text(encoding="utf-8").strip() == str(os.getpid()):
            p.unlink()
    except Exception:
        pass

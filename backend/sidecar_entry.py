#!/usr/bin/env python3
"""Standalone PyInstaller sidecar entrypoint for OmniDown Desktop (macOS / Windows / Linux)."""
from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from app.binaries import ensure_runtime_path, prepend_hot_plugin_path

ensure_runtime_path()
prepend_hot_plugin_path()

import uvicorn
from app.main import app


def _configure_kernel32(kernel32) -> None:
    """Declare explicit Win32 API signatures so 64-bit HANDLEs are never truncated."""
    from ctypes import wintypes

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, wintypes.LPDWORD]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _configure_kernel32(kernel32)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _graceful_shutdown(*, grace_seconds: float = 2.5) -> None:
    """Send SIGTERM so uvicorn closes sockets & child processes before forcing exit."""
    try:
        sig = getattr(signal, "SIGTERM", None)
        if sig is not None:
            if os.name == "nt":
                signal.raise_signal(sig)
            else:
                os.kill(os.getpid(), sig)
    except OSError:
        pass
    time.sleep(grace_seconds)
    os._exit(0)


def _start_parent_watchdog(
    parent_pid: int,
    *,
    poll_interval: float = 2.0,
    grace_seconds: float = 2.5,
) -> threading.Thread | None:
    if parent_pid <= 0:
        return None
    initial_ppid = os.getppid() if os.name != "nt" else 0

    def _watch() -> None:
        while True:
            time.sleep(poll_interval)
            reparented = (
                os.name != "nt"
                and initial_ppid > 1
                and initial_ppid == parent_pid
                and os.getppid() != initial_ppid
            )
            if reparented or not _is_pid_alive(parent_pid):
                _graceful_shutdown(grace_seconds=grace_seconds)
                return

    thread = threading.Thread(target=_watch, name="omnidown-parent-watchdog", daemon=True)
    thread.start()
    return thread


def main() -> None:
    parser = argparse.ArgumentParser(description="OmniDown Embedded Sidecar Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--parent-pid", type=int, default=0)
    args = parser.parse_args()

    # Local desktop sidecars commonly run behind Surge/Clash/Mihomo TUN Fake-IP (198.18.0.0/15).
    os.environ.setdefault("OMNIDOWN_ALLOW_FAKE_IP", "1")
    if sys.platform.startswith("linux") and os.path.isdir("/opt/ms-playwright"):
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/ms-playwright")
    _start_parent_watchdog(args.parent_pid)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()

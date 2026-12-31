#!/usr/bin/env python3
"""Standalone PyInstaller sidecar entrypoint for OmniDown Desktop (macOS / Windows / Linux)."""
from __future__ import annotations

import argparse
import os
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


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _start_parent_watchdog(parent_pid: int) -> None:
    if parent_pid <= 0:
        return

    def _watch() -> None:
        while True:
            time.sleep(2.0)
            if not _is_pid_alive(parent_pid):
                os._exit(0)

    threading.Thread(target=_watch, name="omnidown-parent-watchdog", daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser(description="OmniDown Embedded Sidecar Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--parent-pid", type=int, default=0)
    args = parser.parse_args()

    # Local desktop sidecars commonly run behind Surge/Clash/Mihomo TUN Fake-IP (198.18.0.0/15).
    os.environ.setdefault("OMNIDOWN_ALLOW_FAKE_IP", "1")
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/ms-playwright")
    _start_parent_watchdog(args.parent_pid)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Standalone PyInstaller sidecar entrypoint for OmniDown Desktop (macOS / Windows / Linux)."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from app.binaries import prepend_hot_plugin_path

prepend_hot_plugin_path()

import uvicorn
from app.main import app


def main() -> None:
    parser = argparse.ArgumentParser(description="OmniDown Embedded Sidecar Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/ms-playwright")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()

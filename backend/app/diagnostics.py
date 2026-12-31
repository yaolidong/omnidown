"""Small opt-in diagnostics. No user URLs, credentials or host paths are returned."""
import asyncio
import ipaddress
import os
import re
import shutil
import socket
import subprocess
from pathlib import Path

from app.binaries import resolve_aria2c, resolve_ffmpeg, resolve_ffprobe
from app.sanitizer import get_outbound_proxy, is_fake_ip_allowed


def _dns_status() -> str:
    try:
        answers = socket.getaddrinfo("www.youtube.com", 443, type=socket.SOCK_STREAM)
        if any(not ipaddress.ip_address(row[4][0]).is_global for row in answers):
            return "reserved"
        return "ok" if answers else "unavailable"
    except (ValueError, OSError):
        return "unavailable"


def js_runtime_available() -> bool:
    """True when Deno is on PATH, or Node reports a major version of at least 22."""
    if shutil.which("deno"):
        return True
    node = shutil.which("node")
    if not node:
        return False
    try:
        result = subprocess.run(
            [node, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    match = re.search(r"(?:^|\n)\s*v(\d+)", result.stdout or "")
    return bool(match and int(match.group(1)) >= 22)


async def _has_chromium() -> bool:
    try:
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            executable = Path(p.chromium.executable_path)
            return executable.is_file() and os.access(executable, os.X_OK)
    except Exception:
        return False


async def diagnostics() -> dict:
    dns, chromium, runtime = await asyncio.gather(
        asyncio.wait_for(asyncio.to_thread(_dns_status), timeout=4),
        asyncio.wait_for(_has_chromium(), timeout=4),
        asyncio.wait_for(asyncio.to_thread(js_runtime_available), timeout=4),
        return_exceptions=True,
    )
    return {
        "dns": dns if isinstance(dns, str) else "unavailable",
        "chromium_available": chromium is True,
        "ffmpeg_available": bool(resolve_ffmpeg()),
        "ffprobe_available": bool(resolve_ffprobe()),
        "aria2_available": bool(resolve_aria2c()),
        "js_runtime_available": runtime is True,
        "proxy_configured": bool(get_outbound_proxy()),
        "fake_ip_allowed": is_fake_ip_allowed(),
    }

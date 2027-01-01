"""Small opt-in diagnostics. No user URLs, credentials or host paths are returned."""
import asyncio
import importlib.util
import ipaddress
import re
import shutil
import socket
import subprocess

from app.binaries import resolve_aria2c, resolve_deno, resolve_ffmpeg, resolve_ffprobe
from app.hwaccel import detect_best_h264_encoder
from app.sanitizer import _FAKE_IP_NET, get_outbound_proxy, is_fake_ip_allowed
from app.uge_browser import uge_browser


def _dns_status() -> str:
    try:
        answers = socket.getaddrinfo("www.youtube.com", 443, type=socket.SOCK_STREAM)
        if not answers:
            return "unavailable"
        has_fake_ip = False
        for row in answers:
            ip = ipaddress.ip_address(row[4][0])
            if isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_NET:
                has_fake_ip = True
            elif not ip.is_global:
                return "reserved"
        if has_fake_ip:
            if is_fake_ip_allowed() or get_outbound_proxy():
                return "fake_ip"
            return "reserved"
        return "ok"
    except (ValueError, OSError):
        return "unavailable"


def _probe_deno(deno_bin: str) -> bool:
    """Return True when Deno runs cleanly and meets yt-dlp's minimum version (>= 2.3.0)."""
    try:
        result = subprocess.run(
            [deno_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if result.returncode != 0:
            return False
        m = re.search(r"\bdeno\s+(\d+)\.(\d+)(?:\.(\d+))?", result.stdout or "", re.IGNORECASE)
        if not m:
            return False
        ver = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
        return ver >= (2, 3, 0)
    except (OSError, subprocess.TimeoutExpired):
        return False


def js_solver_available() -> bool:
    """True when yt-dlp's EJS JavaScript solver package (yt_dlp_ejs) is installed."""
    if importlib.util.find_spec("yt_dlp_ejs") is not None:
        return True
    try:
        from yt_dlp import dependencies as ytdlp_deps

        return getattr(ytdlp_deps, "yt_dlp_ejs", None) is not None
    except Exception:
        return False


def js_runtime_available() -> bool:
    """True when Deno executes cleanly (>= 2.3.0), or Node reports major version >= 22."""
    candidates: list[str] = []
    resolved = resolve_deno()
    if resolved:
        candidates.append(resolved)
    which_deno = shutil.which("deno")
    if which_deno and which_deno not in candidates:
        candidates.append(which_deno)
    for deno in candidates:
        if _probe_deno(deno):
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
    if result.returncode != 0:
        return False
    match = re.search(r"(?:^|\n)\s*v(\d+)", result.stdout or "")
    return bool(match and int(match.group(1)) >= 22)


async def _has_chromium() -> bool:
    try:
        async with uge_browser():
            return True
    except Exception:
        return False


async def diagnostics() -> dict:
    dns, chromium, runtime, hw = await asyncio.gather(
        asyncio.wait_for(asyncio.to_thread(_dns_status), timeout=4),
        asyncio.wait_for(_has_chromium(), timeout=4),
        asyncio.wait_for(asyncio.to_thread(js_runtime_available), timeout=4),
        asyncio.wait_for(asyncio.to_thread(detect_best_h264_encoder), timeout=6),
        return_exceptions=True,
    )
    hw_info = hw if isinstance(hw, dict) else {"encoder": "libx264", "hardware": False}
    return {
        "dns": dns if isinstance(dns, str) else "unavailable",
        "chromium_available": chromium is True,
        "ffmpeg_available": bool(resolve_ffmpeg()),
        "ffprobe_available": bool(resolve_ffprobe()),
        "aria2_available": bool(resolve_aria2c()),
        "hwaccel_encoder": hw_info.get("encoder", "libx264"),
        "hwaccel_available": bool(hw_info.get("hardware", False)),
        "js_runtime_available": runtime is True,
        "js_solver_available": js_solver_available(),
        "proxy_configured": bool(get_outbound_proxy()),
        "fake_ip_allowed": is_fake_ip_allowed(),
    }

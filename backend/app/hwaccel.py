"""Automatic H.264 hardware encoder probing with verified runtime fallback to libx264."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from app.binaries import resolve_ffmpeg

_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], dict[str, Any]] = {}

_ALL_HW_ENCODERS = (
    "h264_videotoolbox",
    "h264_nvenc",
    "h264_qsv",
    "h264_vaapi",
    "h264_amf",
)


def reset_hwaccel_cache_for_tests() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _platform_candidates() -> list[str]:
    if sys.platform == "darwin":
        return ["h264_videotoolbox"]
    if os.name == "nt":
        return ["h264_nvenc", "h264_qsv", "h264_amf"]
    return ["h264_nvenc", "h264_qsv", "h264_vaapi"]


def h264_pre_input_args(encoder: str) -> list[str]:
    if encoder == "h264_vaapi":
        device = os.environ.get("OMNIDOWN_VAAPI_DEVICE", "/dev/dri/renderD128")
        return ["-vaapi_device", device]
    return []


def h264_encode_args(encoder: str, *, crf: int = 22, stream_spec: str = "v") -> list[str]:
    q = max(14, min(32, int(crf)))
    cs = f"-c:{stream_spec}"
    pf = f"-pix_fmt:{stream_spec}" if ":" in stream_spec else "-pix_fmt"
    if encoder == "h264_videotoolbox":
        # VideoToolbox quality scale is 1..100 (higher = better); 65 matches ~CRF 22 visually.
        vt_q = max(35, min(85, 100 - int((q - 14) * 2.2)))
        return [
            cs,
            "h264_videotoolbox",
            f"-q:{stream_spec}" if ":" in stream_spec else "-q:v",
            str(vt_q),
            pf,
            "yuv420p",
        ]
    if encoder == "h264_nvenc":
        return [
            cs,
            "h264_nvenc",
            "-preset",
            "p4",
            "-rc",
            "vbr",
            "-cq",
            str(q),
            "-b:v:0" if ":" in stream_spec else "-b:v",
            "0",
            pf,
            "yuv420p",
        ]
    if encoder == "h264_qsv":
        return [
            cs,
            "h264_qsv",
            "-preset",
            "medium",
            "-global_quality",
            str(q),
            pf,
            "nv12",
        ]
    if encoder == "h264_vaapi":
        return [
            f"-filter:{stream_spec}" if ":" in stream_spec else "-vf",
            "format=nv12,hwupload",
            cs,
            "h264_vaapi",
            "-qp",
            str(q),
        ]
    if encoder == "h264_amf":
        return [
            cs,
            "h264_amf",
            "-quality",
            "balanced",
            "-rc",
            "cqp",
            "-qp_i",
            str(q),
            "-qp_p",
            str(q),
            pf,
            "yuv420p",
        ]
    return [
        cs,
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        str(q),
        pf,
        "yuv420p",
    ]


def _list_ffmpeg_encoders(ffmpeg_bin: str) -> set[str]:
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return set()
        found: set[str] = set()
        for line in (proc.stdout or "").splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1].startswith("h264_") or (len(parts) >= 2 and parts[1] == "libx264"):
                found.add(parts[1])
        return found
    except (OSError, subprocess.TimeoutExpired):
        return set()


def _probe_single_frame(ffmpeg_bin: str, encoder: str) -> bool:
    if encoder == "h264_vaapi":
        device = os.environ.get("OMNIDOWN_VAAPI_DEVICE", "/dev/dri/renderD128")
        if not Path(device).exists():
            return False
    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        *h264_pre_input_args(encoder),
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=128x128:rate=24:duration=0.1",
        "-frames:v",
        "1",
        *h264_encode_args(encoder),
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=6,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def detect_best_h264_encoder(
    ffmpeg_bin: str | None = None,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Probe and return the best working H.264 encoder on this host."""
    override = (os.environ.get("OMNIDOWN_HWACCEL", "auto") or "auto").strip().lower()
    if override in ("off", "0", "false", "no", "none", "cpu", "libx264"):
        return {
            "encoder": "libx264",
            "hardware": False,
            "probed": False,
            "override": override,
        }

    resolved_bin = ffmpeg_bin or resolve_ffmpeg()
    if not resolved_bin:
        return {
            "encoder": "libx264",
            "hardware": False,
            "probed": False,
            "override": override,
        }

    cache_key = (resolved_bin, override)
    if not force_refresh:
        with _CACHE_LOCK:
            cached = _CACHE.get(cache_key)
            if cached is not None:
                return dict(cached)

    available = _list_ffmpeg_encoders(resolved_bin)
    if override in _ALL_HW_ENCODERS:
        candidates = [override]
    else:
        candidates = [enc for enc in _platform_candidates() if enc in available]

    selected = "libx264"
    hardware = False
    for enc in candidates:
        if enc in available and _probe_single_frame(resolved_bin, enc):
            selected = enc
            hardware = True
            break

    result = {
        "encoder": selected,
        "hardware": hardware,
        "probed": True,
        "override": override,
    }
    with _CACHE_LOCK:
        _CACHE[cache_key] = result
    return dict(result)

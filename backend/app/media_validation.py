"""Run and validate locally produced media without returning raw FFmpeg diagnostics."""
from __future__ import annotations

import asyncio
import io
import json
import math
import re
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

from app.binaries import resolve_ffmpeg, resolve_ffprobe
from app.sanitizer import subprocess_proxy_env


_IMAGE_FORMATS = {'.jpg': 'JPEG', '.png': 'PNG', '.gif': 'GIF', '.webp': 'WEBP', '.avif': 'AVIF'}
_MAX_PIXELS = 40_000_000
_MAX_FRAMES = 512
_MAX_TOTAL_PIXELS = 120_000_000


def _decode_frames(image: Image.Image) -> bool:
    # GIF.n_frames scans the entire stream. Seek sequentially instead, treating
    # EOF only at the next GIF frame boundary as normal termination.
    count = None if image.format == 'GIF' else getattr(image, 'n_frames', 1)
    if count is not None and not 1 <= count <= _MAX_FRAMES:
        return False
    remaining = _MAX_TOTAL_PIXELS
    for index in range(_MAX_FRAMES):
        pixels = image.width * image.height
        if pixels > _MAX_PIXELS or pixels > remaining:
            return False
        remaining -= pixels
        image.load()
        if index + 1 == count:
            return True
        try:
            image.seek(index + 1)
        except EOFError:
            return count is None
    return False


def gallery_decodes(data: bytes, ext: str) -> bool:
    """Decode before archiving. Run off the event loop, with bounded parallelism."""
    if len(data) > 128 * 1024 * 1024:
        return False
    # Pillow treats missing GIF trailers as normal EOF when seeking.
    if ext == '.gif' and not data.endswith(b'\x00;'):
        return False
    fmt = _IMAGE_FORMATS.get(ext)
    if fmt and ext in Image.registered_extensions():
        try:
            if fmt == 'PNG':
                # load() can recover pixels even when the final chunks are missing.
                with Image.open(io.BytesIO(data), formats=[fmt]) as png:
                    png.verify()
            with Image.open(io.BytesIO(data), formats=[fmt]) as image:
                return _decode_frames(image)
        except Exception:
            # Pillow plugins can also raise struct.error, IndexError or RuntimeError
            # for malformed frames. Fail closed at the untrusted decoder boundary.
            return False

    # Seekable input also handles MP4s with moov at EOF. Require a decoded
    # frame, exclude cover art, and keep the demuxer off the network.
    ffmpeg = resolve_ffmpeg()
    if not ffmpeg:
        return False
    try:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ('media' + ext)
            path.write_bytes(data)
            cmd = [ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-abort_on', 'empty_output',
                   '-protocol_whitelist', 'file', '-threads', '1', '-max_pixels', str(_MAX_PIXELS)]
            if ext in ('.mp4', '.heic', '.avif'):
                cmd += ['-f', 'mov']
            cmd += ['-i', str(path), '-map', '0:V:0' if ext == '.mp4' else '0:v:0',
                    '-an', '-sn', '-dn', '-threads', '1', '-f', 'null', '-']
            return subprocess.run(cmd, timeout=10, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class MediaError(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


def classify_processing_error(stderr: str) -> MediaError:
    # FFmpeg diagnostics often contain full URLs, cookies or local paths.
    if re.search(r"\b(?:HTTP(?:/\d(?:\.\d)?)?(?: error)?|server returned|status(?: code)?)[: ]+"
                 r"(?:403|404|410)\b|\b(?:403 Forbidden|404 Not Found|410 Gone)\b", stderr, re.I):
        return MediaError("expired", "链接已失效或受限，请重新解析")
    if "No space left" in stderr:
        return MediaError("storage", "服务端空间不足，请清理磁盘后重试")
    if re.search(r"timed out|connection (?:reset|refused)|\b5\d\d\b", stderr, re.I):
        return MediaError("network", "上游连接中断，请稍后重试")
    return MediaError("processing", "无法处理媒体，请检查音轨或更换画质")


async def terminate_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.communicate()


async def run_with_progress(cmd: list[str], total_us: int, job) -> None:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=subprocess_proxy_env(),
    )
    assert proc.stdout and proc.stderr

    async def drain_errors() -> bytes:
        tail = b""
        while chunk := await proc.stderr.read(8192):
            tail = (tail + chunk)[-16384:]
        return tail

    errors = asyncio.create_task(drain_errors())
    try:
        while line := await asyncio.wait_for(proc.stdout.readline(), timeout=180):
            if line.startswith(b"out_time_us=") and total_us > 0:
                try:
                    current = int(line.split(b"=", 1)[1])
                except ValueError:
                    continue
                job.progress_pct = max(job.progress_pct, min(98, int(current * 100 / total_us)))
        status = await asyncio.wait_for(proc.wait(), timeout=30)
        stderr = await errors
        if status:
            raise classify_processing_error(stderr.decode(errors="replace"))
    finally:
        if not errors.done():
            errors.cancel()
        await asyncio.gather(errors, return_exceptions=True)
        if proc.returncode is None:
            await terminate_process(proc)


async def _inspect(path: str) -> tuple[dict[str, list[str]], float]:
    probe = resolve_ffprobe()
    ffmpeg = resolve_ffmpeg()
    if probe:
        cmd = [probe, "-v", "error", "-of", "json", "-show_entries",
               "stream=codec_type,codec_name:format=duration", path]
    elif ffmpeg:
        cmd = [ffmpeg, "-hide_banner", "-i", path, "-t", "0.1", "-f", "null", "-"]
    else:
        raise MediaError("component", "缺少 FFmpeg，无法校验成片")
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=30)
    finally:
        if proc.returncode is None:
            await terminate_process(proc)
    if proc.returncode:
        raise MediaError("invalid_media", "输出文件无法读取，请重试或更换画质")
    tracks: dict[str, list[str]] = {}
    if probe:
        info = json.loads(out)
        for stream in info.get("streams", []):
            tracks.setdefault(stream.get("codec_type", ""), []).append(stream.get("codec_name", ""))
        duration = float(info.get("format", {}).get("duration") or 0)
    else:
        info = err.decode(errors="replace").split("Stream mapping:", 1)[0]
        for kind, codec in re.findall(r"Stream #.*?: (Video|Audio|Subtitle): (\w+)", info):
            tracks.setdefault(kind.lower(), []).append(codec)
        match = re.search(r"Duration: (\d+):(\d+):([\d.]+)", info)
        duration = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3]) if match else 0
    return tracks, duration


async def verify_media_output(
    path: str, mode: str, *, expected_duration: float | None = None,
    require_audio: bool = False, require_subtitle: bool = False,
) -> None:
    if not Path(path).is_file() or not Path(path).stat().st_size:
        raise MediaError("invalid_media", "没有生成有效文件")
    tracks, duration = await _inspect(path)
    video = mode.endswith("_mp4") or mode == "gif"
    if video and "video" not in tracks:
        raise MediaError("invalid_media", "输出缺少视频轨")
    if (require_audio or not video) and "audio" not in tracks:
        raise MediaError("invalid_media", "输出缺少音轨")
    if require_subtitle and "subtitle" not in tracks:
        raise MediaError("invalid_media", "未写入所选字幕")
    if mode == "mute_mp4" and "audio" in tracks:
        raise MediaError("invalid_media", "静音导出仍有音轨")
    if mode == "h264_mp4" and "h264" not in tracks["video"]:
        raise MediaError("invalid_media", "输出不是 H.264 视频")
    if not math.isfinite(duration) or duration <= 0:
        raise MediaError("invalid_media", "无法确认有效媒体时长")
    if expected_duration and abs(duration - expected_duration) > max(1.0, expected_duration * 0.05):
        raise MediaError("invalid_media", "输出时长与所选范围不符，请重新下载")

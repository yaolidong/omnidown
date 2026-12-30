"""Run and validate locally produced media without returning raw FFmpeg diagnostics."""
from __future__ import annotations

import asyncio
import json
import math
import re
from pathlib import Path

from app.binaries import resolve_ffmpeg, resolve_ffprobe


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
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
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

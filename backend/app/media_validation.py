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


def _mp4_track_durations(path: str, track_ids: dict[str, int]) -> dict[str, float]:
    """Read presentation lengths in movie ticks. Skip mdat and sample tables by seeking."""
    with open(path, "rb") as source:
        def boxes(start, end):
            # Bound work even for malformed files with many tiny boxes.
            for _ in range(1024):
                if start + 8 > end:
                    return
                source.seek(start)
                header = source.read(8)
                size = int.from_bytes(header[:4], "big")
                payload = start + 8
                if size == 1:
                    size = int.from_bytes(source.read(8), "big")
                    payload += 8
                stop = start + size if size else end
                if not payload <= stop <= end:
                    return
                yield header[4:], payload, stop
                start = stop

        def header_fields(start, end, track=False):
            source.seek(start)
            data = source.read(min(36, end - start))
            if not data or data[0] not in (0, 1):
                return 0, 0
            # mvhd timescale and tkhd track_ID follow creation/modification times.
            offset, width = (20, 8) if data[0] else (12, 4)
            pos = offset + 8  # tkhd reserved word precedes duration
            if len(data) < (pos + width if track else offset + 4):
                return 0, 0
            ticks = int.from_bytes(data[pos:pos + width], "big")
            if ticks == (1 << (8 * width)) - 1:
                ticks = 0
            return int.from_bytes(data[offset:offset + 4], "big"), ticks

        scale = 0
        lengths = {}
        for kind, start, end in boxes(0, source.seek(0, 2)):
            if kind != b"moov":
                continue
            for name, left, right in boxes(start, end):
                if name == b"mvhd":
                    scale, _ = header_fields(left, right)
                elif name == b"trak":
                    for tag, begin, stop in boxes(left, right):
                        if tag == b"tkhd":
                            track_id, ticks = header_fields(begin, stop, track=True)
                            if track_id and ticks:
                                lengths[track_id] = ticks
                            break
            break
        return {kind: lengths[num] / scale for kind, num in track_ids.items() if scale and num in lengths}


async def _inspect(path: str) -> tuple[dict[str, list[str]], float, dict[str, float], bool]:
    probe = resolve_ffprobe()
    ffmpeg = resolve_ffmpeg()
    if probe:
        cmd = [probe, "-v", "error", "-of", "json", "-show_entries",
               "stream=codec_type,codec_name,duration:stream_disposition=attached_pic:format=duration,format_name", path]
    elif ffmpeg:
        cmd = [ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-i", path, "-t", "0.1", "-f", "null", "-"]
    else:
        raise MediaError("component", "缺少 FFmpeg，无法校验成片")
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE if probe else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL if probe else asyncio.subprocess.PIPE,
    )
    output = proc.stdout if probe else proc.stderr
    assert output is not None
    data = bytearray()
    try:
        async with asyncio.timeout(30):
            while chunk := await output.read(8192):
                if len(data) + len(chunk) > 1024 * 1024:
                    raise MediaError("invalid_media", "媒体信息过大，无法校验成片")
                data.extend(chunk)
            await proc.wait()
    finally:
        if proc.returncode is None:
            await terminate_process(proc)
    if proc.returncode:
        raise MediaError("invalid_media", "输出文件无法读取，请重试或更换画质")
    tracks: dict[str, list[str]] = {}
    primary_durations: dict[str, float] = {}
    if probe:
        info = json.loads(data)
        mp4 = "mp4" in info.get("format", {}).get("format_name", "").split(",")
        for stream in info.get("streams", []):
            kind = stream.get("codec_type", "")
            if kind == "video" and stream.get("disposition", {}).get("attached_pic"):
                continue
            # Match the muxer's first stream of each kind. Some containers only
            # report a format duration, so an unknown track length stays unknown.
            if kind in ("audio", "video") and kind not in tracks:
                value = stream.get("duration")
                if value not in (None, "", "N/A"):
                    primary_durations[kind] = float(value)
            tracks.setdefault(kind, []).append(stream.get("codec_name", ""))
        duration = float(info.get("format", {}).get("duration") or 0)
    else:
        info = data.decode(errors="replace").split("Stream mapping:", 1)[0]
        mp4 = "Input #0, mov,mp4," in info
        track_ids = {}
        for line in info.splitlines():
            stream = re.match(r"\s*Stream #0:\d+(?:\[(0x[\da-fA-F]+)\])?(?:\([^)]*\))?"
                              r": (Video|Audio|Subtitle): (\w+)", line)
            if not stream or "(attached pic)" in line:
                continue
            track_id, kind, codec = stream.groups()
            kind = kind.lower()
            if track_id and kind in ("audio", "video") and kind not in tracks:
                track_ids[kind] = int(track_id, 16)
            tracks.setdefault(kind, []).append(codec)
        if mp4 and len(track_ids) == 2:
            primary_durations = await asyncio.to_thread(_mp4_track_durations, path, track_ids)
        match = re.search(r"Duration: (\d+):(\d+):([\d.]+)", info)
        duration = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3]) if match else 0
    return tracks, duration, primary_durations, mp4


async def verify_media_output(
    path: str, mode: str, *, expected_duration: float | None = None,
    require_audio: bool = False, require_subtitle: bool = False,
) -> None:
    if not Path(path).is_file() or not Path(path).stat().st_size:
        raise MediaError("invalid_media", "没有生成有效文件")
    tracks, duration, primary_durations, mp4 = await _inspect(path)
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
    reference = expected_duration
    if not reference and mp4 and mode.endswith("_mp4") and "audio" in tracks:
        # Subtitles may extend past both tracks. Prefer the longer A/V track.
        reference = max(primary_durations.values()) if len(primary_durations) == 2 else duration
    if reference:
        tolerance = max(1.0, reference * 0.05)
        if expected_duration and abs(duration - expected_duration) > tolerance:
            raise MediaError("invalid_media", "输出时长与所选范围不符，请重新下载")
        for length in primary_durations.values():
            if not math.isfinite(length) or length <= 0 or abs(length - reference) > tolerance:
                raise MediaError("invalid_media", "音视频轨时长与所选范围不符，请重新下载")

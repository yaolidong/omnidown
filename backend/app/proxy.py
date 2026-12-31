from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from PIL import Image

from app.accelerator import (
    PUBLIC_HEADERS,
    check_expired,
    scoped_headers,
    aria2_prefetch_file,
    concurrent_hls_prefetch_ts,
    http_prefetch_file,
    parse_time_to_seconds,
)
from app.binaries import resolve_ffmpeg, resolve_ffprobe
from app.media_validation import (
    MediaError,
    classify_processing_error,
    gallery_decodes,
    run_with_progress,
    verify_media_output,
)
from app.models import (
    AudioFormatType,
    ExtractedMedia,
    JobStatus,
    SponsorSegment,
    TranscodeJobCreateRequest,
    TranscodeJobStatus,
)
from app.sanitizer import (
    build_safe_async_client,
    is_socks_proxy,
    sanitize_filename,
    subprocess_proxy_env,
    validate_public_url,
)
from app.sponsorblock import compute_keep_intervals
from app.subtitles import retime_srt
from app.storage import (
    active_workspace,
    load_job,
    persist_job,
    enforce_temp_cache_quota,
    load_proxy_token,
    load_task_media,
    persist_proxy_token,
    persist_task_media,
    prune_expired_sqlite_rows,
)

router = APIRouter(prefix="/api/v1", tags=["stream"])

_MAX_ENTRIES = 3000
_TTL_SECONDS = 14400  # 4 hours
_FFMPEG_JOB_SEM = asyncio.Semaphore(
    max(1, min(8, int(os.environ.get("OMNIDOWN_FFMPEG_CONCURRENCY", "2") or "2")))
)


@dataclass
class ProxyEntry:
    target_url: str
    headers: dict[str, str]
    filename: str
    content_type: str = "application/octet-stream"
    audio_url_for_mux: str | None = None
    is_hls: bool = False
    meta_title: str | None = None
    meta_author: str | None = None
    cover_target_url: str | None = None
    duration_seconds: float | None = None
    platform: str | None = None
    source_page_url: str | None = None
    subtitle_lang: str | None = None
    created_at: float = field(default_factory=time.time)

    @property
    def private(self) -> bool:
        return any(k.lower() not in PUBLIC_HEADERS for k in self.headers)

    def expired(self, now: float) -> bool:
        return now - self.created_at > (900 if self.private else _TTL_SECONDS)

    def client(self, timeout):
        return build_safe_async_client(timeout=timeout, event_hooks=scoped_headers(self.target_url, self.headers))


@dataclass
class _TranscodeJob:
    job_id: str
    status: JobStatus = "queued"
    request_fingerprint: str = ""
    updated_at: float = field(default_factory=time.time)
    error_code: str | None = None
    output_size: int = 0
    output_mtime_ns: int = 0
    progress_pct: int = 0
    stage: str = "排队中…"
    out_path: str | None = None
    tmp_dir: str | None = None
    filename: str = "omnidown_media.mp4"
    media_type: str = "video/mp4"
    error: str | None = None
    created_at: float = field(default_factory=time.time)


    def output_info(self) -> os.stat_result | None:
        if not self.out_path or not self.tmp_dir:
            return None
        directory = Path(self.tmp_dir)
        path = Path(self.out_path)
        try:
            if (directory.is_symlink() or path.is_symlink() or
                    directory.resolve().parent != Path(tempfile.gettempdir()).resolve() or
                    not directory.name.startswith("omnidown_job_") or
                    path.parent != directory or path.name != self.filename or not path.is_file()):
                return None
            stat = path.stat()
            return stat if stat.st_size > 0 else None
        except OSError:
            return None

    def interrupted(self) -> None:
        self.status = "interrupted"
        self.stage = "处理已中断，可继续任务"
        self.error = "服务已重启或临时文件失效，请继续下载。"
        self.error_code = "interrupted"
        self.out_path = self.tmp_dir = None


class _TokenStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, ProxyEntry] = {}
        self._tasks: dict[str, tuple[float, ExtractedMedia]] = {}
        self._jobs: dict[str, _TranscodeJob] = {}
        self.workers: dict[str, asyncio.Task] = {}
        self._put_counter = 0

    def _prune_locked(self) -> None:
        now = time.time()
        expired = [k for k, v in self._entries.items() if v.expired(now)]
        for k in expired:
            self._entries.pop(k, None)
        if len(self._entries) > _MAX_ENTRIES:
            ordered = sorted(self._entries.items(), key=lambda kv: kv[1].created_at)
            for k, _ in ordered[: len(self._entries) - _MAX_ENTRIES]:
                self._entries.pop(k, None)

        expired_tasks = [k for k, (ts, _) in self._tasks.items() if now - ts > _TTL_SECONDS]
        for k in expired_tasks:
            self._tasks.pop(k, None)
        if len(self._tasks) > 600:
            ordered_t = sorted(self._tasks.items(), key=lambda kv: kv[1][0])
            for k, _ in ordered_t[: len(self._tasks) - 600]:
                self._tasks.pop(k, None)

        expired_jobs = [k for k, j in self._jobs.items()
                        if k not in self.workers and now - j.updated_at > _TTL_SECONDS]
        for k in expired_jobs:
            # Only the quota manager may delete an idle output directory.
            self._jobs.pop(k, None)

    def put(self, entry: ProxyEntry) -> str:
        token = uuid.uuid4().hex
        with self._lock:
            self._prune_locked()
            self._entries[token] = entry
            self._put_counter += 1
            do_maintenance = (self._put_counter % 50) == 0

        try:
            if not entry.private:
                persist_proxy_token(token, dataclasses.asdict(entry), entry.created_at)
            if do_maintenance:
                prune_expired_sqlite_rows(_TTL_SECONDS)
                enforce_temp_cache_quota()
        except Exception:
            pass
        return token

    def get(self, token: str) -> ProxyEntry | None:
        with self._lock:
            entry = self._entries.get(token)
            if entry is not None:
                if entry.expired(time.time()):
                    self._entries.pop(token, None)
                    return None
                return entry

        # Fallback to SQLite so active download links survive uvicorn restarts
        try:
            row = load_proxy_token(token, _TTL_SECONDS)
            if row:
                valid_fields = {f.name for f in dataclasses.fields(ProxyEntry)}
                filtered = {k: v for k, v in row.items() if k in valid_fields}
                restored = ProxyEntry(**filtered)
                if restored.private:  # Never revive credentials persisted by older releases.
                    return None
                with self._lock:
                    self._entries[token] = restored
                return restored
        except Exception:
            pass
        return None

    def put_task(self, task_id: str, media: ExtractedMedia) -> None:
        now = time.time()
        with self._lock:
            self._prune_locked()
            self._tasks[task_id] = (now, media)
        try:
            persist_task_media(task_id, media.model_dump(), now)
        except Exception:
            pass

    def get_task(self, task_id: str) -> ExtractedMedia | None:
        with self._lock:
            row = self._tasks.get(task_id)
            if row:
                ts, media = row
                if time.time() - ts > _TTL_SECONDS:
                    self._tasks.pop(task_id, None)
                    return None
                return media

        try:
            payload = load_task_media(task_id, _TTL_SECONDS)
            if payload:
                restored = ExtractedMedia(**payload)
                with self._lock:
                    self._tasks[task_id] = (time.time(), restored)
                return restored
        except Exception:
            pass
        return None

    def put_job(self, job: _TranscodeJob) -> None:
        with self._lock:
            self._prune_locked()
            self._jobs[job.job_id] = job
            if job.status == "completed" and not job.output_size:
                stat = job.output_info()
                if not stat:
                    job.interrupted()
                else:
                    job.output_size = stat.st_size
                    job.output_mtime_ns = stat.st_mtime_ns
            self._checkpoint(job)

    @staticmethod
    def _checkpoint(job: _TranscodeJob) -> None:
        job.updated_at = time.time()
        persist_job(job.job_id, dataclasses.asdict(job), job.updated_at)

    def get_job(self, job_id: str) -> _TranscodeJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job_id not in self.workers and time.time() - job.updated_at > _TTL_SECONDS:
                self._jobs.pop(job_id, None)
                return None
            if not job:
                data = load_job(job_id, _TTL_SECONDS)
                if not data or data.get("job_id") != job_id:
                    return None
                job = _TranscodeJob(**data)
                if job.status in ("queued", "running"):
                    job.interrupted()
                    self._checkpoint(job)
                self._jobs[job_id] = job
            if job.status == "completed":
                stat = job.output_info()
                if not stat or (stat.st_size, stat.st_mtime_ns) != (job.output_size, job.output_mtime_ns):
                    job.interrupted()
                    self._checkpoint(job)
            elif job.status in ("queued", "running") and time.time() - job.updated_at >= 3:
                self._checkpoint(job)
            return job


store = _TokenStore()


def register_proxy_token(
    target_url: str,
    *,
    headers: dict[str, str] | None = None,
    filename: str = "omnidown_media.mp4",
    content_type: str = "application/octet-stream",
    audio_url_for_mux: str | None = None,
    is_hls: bool = False,
    meta_title: str | None = None,
    meta_author: str | None = None,
    cover_target_url: str | None = None,
    duration_seconds: float | None = None,
    platform: str | None = None,
    source_page_url: str | None = None,
    subtitle_lang: str | None = None,
) -> str:
    return store.put(
        ProxyEntry(
            target_url=target_url,
            headers=dict(headers or {}),
            filename=filename,
            content_type=content_type,
            audio_url_for_mux=audio_url_for_mux,
            is_hls=is_hls,
            meta_title=meta_title,
            meta_author=meta_author,
            cover_target_url=cover_target_url,
            duration_seconds=duration_seconds,
            platform=platform,
            source_page_url=source_page_url,
            subtitle_lang=subtitle_lang,
        )
    )


def register_task_media(media: ExtractedMedia) -> None:
    store.put_task(media.task_id, media)


_KNOWN_MEDIA_EXTS = {
    ".mp4",
    ".webm",
    ".mov",
    ".mkv",
    ".mp3",
    ".m4a",
    ".aac",
    ".wav",
    ".flac",
    ".opus",
    ".srt",
    ".vtt",
    ".zip",
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
}

_AUDIO_FORMAT_META: dict[str, tuple[str, str]] = {
    "mp3": (".mp3", "audio/mpeg"),
    "m4a": (".m4a", "audio/mp4"),
    "wav": (".wav", "audio/wav"),
    "flac": (".flac", "audio/flac"),
    "opus": (".opus", "audio/ogg"),
}


def _safe_override_filename(custom: str | None, default_name: str) -> str:
    if not custom or not custom.strip():
        return default_name
    ext = Path(default_name).suffix or ".mp4"
    raw = custom.strip()
    if raw.lower().endswith(ext.lower()):
        stem = raw[: -len(ext)]
    elif Path(raw).suffix.lower() in _KNOWN_MEDIA_EXTS:
        stem = raw[: -len(Path(raw).suffix)]
    else:
        stem = raw
    return f"{sanitize_filename(stem, 96)}{ext}"


def _content_disposition(filename: str) -> str:
    ascii_fallback = filename.encode("ascii", "ignore").decode("ascii").strip()
    if not ascii_fallback or ascii_fallback.startswith("."):
        ext = Path(filename).suffix or ".bin"
        ascii_fallback = f"omnidown_media{ext}"
    ascii_fallback = ascii_fallback.replace('"', "")
    utf8_encoded = quote(filename, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_encoded}'


def _ffmpeg_headers_arg(headers: dict[str, str]) -> str:
    lines: list[str] = []
    for k, v in headers.items():
        if k.lower() not in PUBLIC_HEADERS:
            continue
        clean_k = re.sub(r"[\r\n:]+", "", str(k)).strip()
        clean_v = re.sub(r"[\r\n]+", " ", str(v)).strip()
        if clean_k and clean_v:
            lines.append(f"{clean_k}: {clean_v}\r\n")
    return "".join(lines)


def _cleanup_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


def vtt_to_srt(vtt_text: str) -> str:
    """Convert WebVTT subtitle text into standard SubRip (.srt) format."""
    text = vtt_text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    if not text.strip().upper().startswith("WEBVTT"):
        return text
    blocks = re.split(r"\n\s*\n", text)
    srt_blocks: list[str] = []
    cue_idx = 1
    ts_re = re.compile(
        r"((?:\d{2}:)?\d{2}:\d{2}\.\d{3})\s*-->\s*((?:\d{2}:)?\d{2}:\d{2}\.\d{3})"
    )

    def _norm_ts(ts: str) -> str:
        ts = ts.replace(".", ",")
        if ts.count(":") == 1:
            ts = f"00:{ts}"
        return ts

    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        first_up = lines[0].upper()
        if first_up.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        ts_line_idx = -1
        m = None
        for i, ln in enumerate(lines[:2]):
            m = ts_re.search(ln)
            if m:
                ts_line_idx = i
                break
        if ts_line_idx < 0 or not m:
            continue
        payload_lines = lines[ts_line_idx + 1 :]
        if not payload_lines:
            continue
        cleaned_payload = [re.sub(r"<[^>]+>", "", ln).strip() for ln in payload_lines]
        cleaned_payload = [ln for ln in cleaned_payload if ln]
        if not cleaned_payload:
            continue
        start_ts, end_ts = _norm_ts(m.group(1)), _norm_ts(m.group(2))
        srt_blocks.append(f"{cue_idx}\n{start_ts} --> {end_ts}\n" + "\n".join(cleaned_payload))
        cue_idx += 1

    return "\n\n".join(srt_blocks) + ("\n" if srt_blocks else "")


@router.get("/thumb")
async def proxy_thumbnail(token: str = Query(..., min_length=8)):
    entry = store.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="Thumbnail token expired or not found")
    if entry.target_url.startswith("localfile://"):
        raw_local = entry.target_url[len("localfile://") :]
        tmp_root = Path(tempfile.gettempdir()).resolve()
        try:
            resolved_local = Path(raw_local).resolve()
        except OSError as exc:
            raise HTTPException(status_code=400, detail="Invalid preview path") from exc
        if (
            not resolved_local.is_relative_to(tmp_root)
            or "uge_shot" not in resolved_local.name
            or resolved_local.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp")
            or not resolved_local.is_file()
        ):
            raise HTTPException(status_code=404, detail="Preview screenshot expired")
        return FileResponse(
            path=str(resolved_local),
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=1800"},
        )
    try:
        validate_public_url(entry.target_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async with entry.client(15.0) as client:
        try:
            resp = await client.get(entry.target_url, headers=entry.headers)
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(status_code=502, detail="Thumbnail fetch failed") from exc

    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail="Upstream rejected thumbnail")

    content_type = resp.headers.get("content-type", entry.content_type or "image/jpeg")
    return Response(
        content=resp.content,
        media_type=content_type,
        headers={
            "Cache-Control": "private, no-store" if entry.private else "public, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


async def _fetch_subtitle_srt_text(sub_entry: ProxyEntry) -> str:
    validate_public_url(sub_entry.target_url)
    async with sub_entry.client(20.0) as client:
        resp = await client.get(sub_entry.target_url, headers=sub_entry.headers)
    check_expired(resp.status_code)
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail="Upstream rejected subtitle")
    return vtt_to_srt(resp.text)


@router.get("/subtitle")
async def download_subtitle(
    token: str = Query(..., min_length=8),
    format: Literal["srt", "vtt"] = Query(default="srt"),
    filename: str | None = Query(default=None),
):
    entry = store.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="Subtitle token expired or not found")
    try:
        validate_public_url(entry.target_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async with entry.client(20.0) as client:
        try:
            resp = await client.get(entry.target_url, headers=entry.headers)
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(status_code=502, detail="Subtitle fetch failed") from exc

    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail="Upstream rejected subtitle")

    raw_text = resp.text
    out_ext = f".{format}"
    if format == "srt":
        out_text = vtt_to_srt(raw_text)
        media_type = "application/x-subrip; charset=utf-8"
    else:
        out_text = raw_text
        media_type = "text/vtt; charset=utf-8"

    base_stem = Path(entry.filename).stem
    out_name = _safe_override_filename(filename, f"{base_stem}{out_ext}")
    return Response(
        content=out_text.encode("utf-8"),
        media_type=media_type,
        headers={"Content-Disposition": _content_disposition(out_name)},
    )


async def _maybe_prefetch_for_socks(
    url_or_path: str,
    headers: dict[str, str],
    tmp_dir: str,
    filename: str,
    *,
    is_hls: bool = False,
    on_segment_progress=None,
) -> str:
    """Prefetch remote media over httpx when a SOCKS5 proxy is configured (FFmpeg/FFprobe lack SOCKS5 support)."""
    if not is_socks_proxy() or not url_or_path.startswith(("http://", "https://")):
        return url_or_path
    if is_hls or url_or_path.split("?")[0].lower().endswith(".m3u8"):
        joined = await concurrent_hls_prefetch_ts(
            url_or_path,
            headers,
            tmp_dir,
            on_segment_progress=on_segment_progress,
        )
        if joined:
            return joined
        raise MediaError(
            "processing",
            "当前 SOCKS5 代理模式暂不支持加密或复杂 HLS（.m3u8）流，请改用 HTTP 代理或直连模式。",
        )
    dst = os.path.join(tmp_dir, filename)
    return await http_prefetch_file(url_or_path, dst, headers=headers)


async def _probe_streams_info(input_url_or_path: str, headers: dict[str, str]) -> tuple[str | None, bool]:
    """Return (video_codec_name, has_audio_stream). Works with ffprobe OR bundled static ffmpeg fallback."""
    if is_socks_proxy() and input_url_or_path.startswith(("http://", "https://")):
        with tempfile.TemporaryDirectory(prefix="omnidown_probe_") as probe_dir:
            local_probe = await http_prefetch_file(
                input_url_or_path,
                os.path.join(probe_dir, "probe_input.bin"),
                headers=headers,
                timeout=60.0,
            )
            return await _probe_streams_info(local_probe, {})
    hdr = _ffmpeg_headers_arg(headers) if input_url_or_path.startswith(("http://", "https://")) else ""
    ffprobe_bin = resolve_ffprobe()
    if ffprobe_bin:
        cmd = [ffprobe_bin, "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "json"]
        if hdr:
            cmd += ["-headers", hdr]
        cmd.append(input_url_or_path)
        try:
            proc = await asyncio.to_thread(
                lambda: subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=subprocess_proxy_env())
            )
            if proc.returncode == 0 and proc.stdout:
                data = json.loads(proc.stdout)
                vcodec: str | None = None
                has_audio = False
                for st in data.get("streams") or []:
                    ctype = str(st.get("codec_type") or "").lower()
                    if ctype == "video" and vcodec is None:
                        vcodec = str(st.get("codec_name") or "").lower() or None
                    elif ctype == "audio":
                        has_audio = True
                return vcodec, has_audio
        except Exception:
            pass

    # Fallback when only static ffmpeg is bundled (e.g. imageio-ffmpeg on bare macOS/Windows)
    ffmpeg_bin = resolve_ffmpeg()
    if ffmpeg_bin:
        cmd_ff = [ffmpeg_bin, "-hide_banner"]
        if hdr:
            cmd_ff += ["-headers", hdr]
        cmd_ff += ["-i", input_url_or_path]
        try:
            proc = await asyncio.to_thread(
                lambda: subprocess.run(cmd_ff, capture_output=True, text=True, timeout=15, env=subprocess_proxy_env())
            )
            stderr = proc.stderr or ""
            vm = re.search(r"Video:\s*([a-zA-Z0-9_]+)", stderr)
            vcodec = vm.group(1).lower() if vm else None
            has_audio = bool(re.search(r"Audio:\s*[a-zA-Z0-9_]+", stderr))
            return vcodec, has_audio
        except Exception:
            pass
    return None, True


async def _mux_or_transcode_mp4(entry: ProxyEntry, tmp_dir: str, *, force_h264: bool = False) -> str:
    ffmpeg_bin = resolve_ffmpeg()
    if not ffmpeg_bin:
        raise HTTPException(status_code=503, detail="ffmpeg is not installed on the server")
    out_path = os.path.join(tmp_dir, sanitize_filename(Path(entry.filename).stem) + ".mp4")

    input_target = entry.target_url
    audio_mux_target = entry.audio_url_for_mux
    if audio_mux_target and audio_mux_target.startswith(("http://", "https://")):
        validate_public_url(audio_mux_target)

    is_hls = entry.is_hls or entry.target_url.split("?")[0].endswith(".m3u8")
    if is_socks_proxy():
        input_target = await _maybe_prefetch_for_socks(
            input_target, entry.headers, tmp_dir, "socks_video.bin", is_hls=is_hls
        )
        if audio_mux_target:
            audio_mux_target = await _maybe_prefetch_for_socks(
                audio_mux_target, entry.headers, tmp_dir, "socks_audio.bin"
            )
    elif is_hls and not audio_mux_target:
        joined = await concurrent_hls_prefetch_ts(entry.target_url, entry.headers, tmp_dir)
        if joined:
            input_target = joined

    need_reencode = False
    if force_h264:
        vcodec, _ = await _probe_streams_info(input_target, entry.headers)
        need_reencode = vcodec not in ("h264", "avc1")

    hdr = _ffmpeg_headers_arg(entry.headers)
    cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    if hdr and input_target.startswith(("http://", "https://")):
        cmd += ["-headers", hdr]
    cmd += ["-i", input_target]
    if audio_mux_target:
        if hdr and audio_mux_target.startswith(("http://", "https://")):
            cmd += ["-headers", hdr]
        cmd += ["-i", audio_mux_target, "-map", "0:v:0", "-map", "1:a:0"]

    if need_reencode:
        cmd += [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            out_path,
        ]
    else:
        cmd += ["-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", out_path]

    env = subprocess_proxy_env()
    proc = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=240, env=env)
    if proc.returncode and not need_reencode:
        error = classify_processing_error(proc.stderr or "")
        if error.code == "expired":
            raise error
        fallback = [c for c in cmd if c not in ("-bsf:a", "aac_adtstoasc")]
        proc = await asyncio.to_thread(subprocess.run, fallback, capture_output=True, text=True, timeout=240, env=env)
    if proc.returncode or not os.path.exists(out_path):
        raise classify_processing_error(proc.stderr or "")
    await verify_media_output(
        out_path, "h264_mp4" if force_h264 else "mux_mp4",
        expected_duration=entry.duration_seconds, require_audio=bool(entry.audio_url_for_mux),
    )
    return out_path


async def _response_workspace():
    # Request-scoped teardown also runs when sending the file raises or is cancelled.
    with ExitStack() as stack:
        try:
            yield stack
        except MediaError as exc:
            raise HTTPException(410 if exc.code == "expired" else 502, str(exc)) from exc
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(504, "FFmpeg processing timed out") from exc
        except (ValueError, asyncio.TimeoutError) as exc:
            raise HTTPException(502, "输出文件校验失败，请重新解析或更换画质") from exc


def _workspace(stack: ExitStack, prefix: str) -> str:
    # Pin before creation so concurrent quota enforcement cannot race mkdir.
    path = Path(tempfile.gettempdir()) / (prefix + uuid.uuid4().hex)
    stack.enter_context(active_workspace(path))
    path.mkdir(mode=0o700)
    stack.callback(_cleanup_dir, str(path))
    return str(path)


def _matches_range(requested: str | None, validator: str | None, headers: httpx.Headers) -> bool:
    match = re.fullmatch(r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20})",
                         headers.get("content-range", ""))
    if not match or not requested:
        return False
    first, last, size = map(int, match.groups())
    begin, end = requested.removeprefix("bytes=").split("-")
    expected = int(begin) if begin else max(0, size - int(end))
    if first != expected or not first <= last < size:
        return False
    if last != (min(int(end), size - 1) if begin and end else size - 1):
        return False
    if headers.get("content-length", str(last - first + 1)) != str(last - first + 1):
        return False
    if validator:
        actual = headers.get("etag" if validator.startswith('"') else "last-modified")
        if validator.startswith('"') and not re.fullmatch(r'"[^"\x00-\x20\x7f]*"', validator):
            return False
        if validator.startswith("W/") or validator != actual:
            return False
    return True


@router.get("/stream")
async def proxy_stream(
    request: Request,
    workspace: ExitStack = Depends(_response_workspace),
    token: str = Query(..., min_length=8),
    h264: bool = Query(default=False),
    filename: str | None = Query(default=None),
):
    entry = store.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="Download token expired or not found")
    try:
        validate_public_url(entry.target_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    is_video = entry.filename.lower().endswith((".mp4", ".webm", ".mov", ".mkv")) or "video" in entry.content_type
    if (
        entry.audio_url_for_mux
        or entry.is_hls
        or entry.target_url.split("?")[0].endswith(".m3u8")
        or (h264 and is_video)
    ):
        tmp_dir = _workspace(workspace, "omnidown_mux_")
        out_path = await _mux_or_transcode_mp4(entry, tmp_dir, force_h264=h264)
        default_mp4 = entry.filename if entry.filename.lower().endswith(".mp4") else f"{Path(entry.filename).stem}.mp4"
        fname = _safe_override_filename(filename, default_mp4)
        return FileResponse(
            path=out_path,
            media_type="video/mp4",
            headers={"Content-Disposition": _content_disposition(fname)},
        )

    out_filename = _safe_override_filename(filename, entry.filename)
    # Offsets and validators must describe the uncompressed media representation.
    req_headers = {k: v for k, v in entry.headers.items()
                   if k.lower() not in {"accept-encoding", "range", "if-range"}}
    req_headers["Accept-Encoding"] = "identity"
    range_header = request.headers.get("range")
    if range_header:
        if not re.fullmatch(r"bytes=(?:[0-9]{1,20}-[0-9]{0,20}|-[0-9]{1,20})", range_header):
            raise HTTPException(416, "请请求单个有效的字节区间")
        req_headers["Range"] = range_header
        if request.headers.get("if-range"):
            req_headers["If-Range"] = request.headers["if-range"]

    client = entry.client(
        timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0),
    )
    try:
        upstream_req = client.build_request("GET", entry.target_url, headers=req_headers)
        upstream_resp = await client.send(upstream_req, stream=True)
    except (httpx.HTTPError, ValueError) as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail="上游连接失败，请稍后重试") from exc

    status_code = upstream_resp.status_code
    if status_code not in (200, 206):
        await upstream_resp.aclose()
        await client.aclose()
        retry = upstream_resp.headers.get("retry-after", "")
        headers = {"Retry-After": retry} if retry.isdigit() and len(retry) < 6 else None
        raise HTTPException(status_code=status_code if status_code >= 400 else 502,
                            detail=f"上游返回 HTTP {status_code}", headers=headers)

    hdrs = upstream_resp.headers
    media_type = hdrs.get("content-type") or entry.content_type
    if (media_type.lower().startswith(("text/html", "application/json", "application/xhtml+xml"))
            or hdrs.get("content-encoding", "identity").lower() != "identity"
            or hdrs.get("content-length") == "0"):
        await upstream_resp.aclose()
        await client.aclose()
        raise HTTPException(502, "上游没有返回有效媒体，请检查权限或重新解析")
    if status_code == 206 and not _matches_range(range_header, req_headers.get("If-Range"), hdrs):
        await upstream_resp.aclose()
        await client.aclose()
        raise HTTPException(416, "续传区间或资源已改变，请从头下载")

    response_headers: dict[str, str] = {
        "Content-Disposition": _content_disposition(out_filename),
        "Accept-Ranges": upstream_resp.headers.get("accept-ranges", "bytes"),
        "X-Content-Type-Options": "nosniff",
    }
    for h in ("content-length", "content-range", "etag", "last-modified"):
        val = upstream_resp.headers.get(h)
        if val:
            response_headers[h.title()] = val

    async def body_iter():
        try:
            async for chunk in upstream_resp.aiter_bytes(chunk_size=65536):
                yield chunk
        finally:
            await upstream_resp.aclose()
            await client.aclose()

    return StreamingResponse(
        body_iter(),
        status_code=upstream_resp.status_code,
        media_type=media_type,
        headers=response_headers,
    )


async def _fetch_cover_jpeg(cover_url: str | None, headers: dict[str, str], tmp_dir: str) -> str | None:
    if not cover_url:
        return None
    try:
        validate_public_url(cover_url)
        async with build_safe_async_client(timeout=10.0) as client:
            resp = await client.get(cover_url, headers={k: v for k, v in headers.items() if k.lower() in PUBLIC_HEADERS})
            if resp.status_code >= 400 or not resp.content:
                return None
        im = Image.open(io.BytesIO(resp.content)).convert("RGB")
        cover_path = os.path.join(tmp_dir, "cover.jpg")
        im.save(cover_path, "JPEG", quality=90)
        return cover_path
    except Exception:
        return None


def _input_seek_args(start_sec: float | None, end_sec: float | None) -> list[str]:
    """Build synchronized FFmpeg input seek flags (-ss / -t) safe for multi-input DASH muxing."""
    args: list[str] = []
    st = start_sec if (start_sec is not None and start_sec > 0) else 0.0
    if st > 0:
        args += ["-ss", f"{st:.3f}"]
    if end_sec is not None and end_sec > st:
        args += ["-t", f"{(end_sec - st):.3f}"]
    return args


def _build_audio_ffmpeg_cmd(
    ffmpeg_bin: str,
    *,
    input_target: str,
    hdr: str,
    audio_fmt: AudioFormatType,
    out_path: str,
    title_tag: str,
    author_tag: str,
    cover_path: str | None = None,
    start_sec: float | None = None,
    end_sec: float | None = None,
    with_progress: bool = False,
) -> list[str]:
    cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    if with_progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    cmd += _input_seek_args(start_sec, end_sec)
    if hdr and input_target.startswith(("http://", "https://")):
        cmd += ["-headers", hdr]
    cmd += ["-i", input_target]

    can_embed_cover = cover_path is not None and audio_fmt in ("mp3", "m4a", "flac")
    if can_embed_cover and cover_path:
        cmd += ["-i", cover_path, "-map", "0:a:0", "-map", "1:v:0"]
        if audio_fmt == "mp3":
            cmd += [
                "-c:a",
                "libmp3lame",
                "-b:a",
                "320k",
                "-c:v",
                "mjpeg",
                "-id3v2_version",
                "3",
                "-disposition:v:0",
                "attached_pic",
                "-metadata:s:v",
                "title=Album cover",
                "-metadata:s:v",
                "comment=Cover (front)",
            ]
        elif audio_fmt == "m4a":
            cmd += [
                "-c:a",
                "aac",
                "-b:a",
                "256k",
                "-c:v",
                "mjpeg",
                "-disposition:v:0",
                "attached_pic",
            ]
        elif audio_fmt == "flac":
            cmd += [
                "-c:a",
                "flac",
                "-c:v",
                "mjpeg",
                "-disposition:v:0",
                "attached_pic",
            ]
    else:
        cmd += ["-vn"]
        if audio_fmt == "mp3":
            cmd += ["-c:a", "libmp3lame", "-b:a", "320k", "-id3v2_version", "3"]
        elif audio_fmt == "m4a":
            cmd += ["-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart"]
        elif audio_fmt == "flac":
            cmd += ["-c:a", "flac"]
        elif audio_fmt == "wav":
            cmd += ["-c:a", "pcm_s16le"]
        elif audio_fmt == "opus":
            cmd += ["-c:a", "libopus", "-b:a", "160k"]

    cmd += [
        "-metadata",
        f"title={title_tag}",
        "-metadata",
        f"artist={author_tag}",
        "-metadata",
        "album=OmniDown",
        out_path,
    ]
    return cmd


async def _build_audio_file(
    entry: ProxyEntry,
    tmp_dir: str,
    out_name: str,
    *,
    audio_fmt: AudioFormatType = "mp3",
    start_sec: float | None = None,
    end_sec: float | None = None,
) -> str:
    ffmpeg_bin = resolve_ffmpeg()
    if not ffmpeg_bin:
        raise HTTPException(status_code=503, detail="ffmpeg is not installed on the server")
    audio_source = entry.audio_url_for_mux or entry.target_url
    if entry.audio_url_for_mux and entry.audio_url_for_mux.startswith(("http://", "https://")):
        validate_public_url(entry.audio_url_for_mux)
    if is_socks_proxy() and audio_source.startswith(("http://", "https://")):
        audio_source = await _maybe_prefetch_for_socks(
            audio_source,
            entry.headers,
            tmp_dir,
            "socks_audio_src.bin",
            is_hls=(False if entry.audio_url_for_mux else entry.is_hls),
        )

    out_path = os.path.join(tmp_dir, out_name)
    cover_path = (
        await _fetch_cover_jpeg(entry.cover_target_url, entry.headers, tmp_dir)
        if audio_fmt in ("mp3", "m4a", "flac")
        else None
    )

    hdr = _ffmpeg_headers_arg(entry.headers)
    title_tag = entry.meta_title or Path(entry.filename).stem
    author_tag = entry.meta_author or "OmniDown"

    cmd = _build_audio_ffmpeg_cmd(
        ffmpeg_bin,
        input_target=audio_source,
        hdr=hdr,
        audio_fmt=audio_fmt,
        out_path=out_path,
        title_tag=title_tag,
        author_tag=author_tag,
        cover_path=cover_path,
        start_sec=start_sec,
        end_sec=end_sec,
    )
    env = subprocess_proxy_env()
    proc = await asyncio.to_thread(
        lambda: subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=env)
    )
    if proc.returncode != 0 and cover_path:
        cmd_nocover = _build_audio_ffmpeg_cmd(
            ffmpeg_bin,
            input_target=audio_source,
            hdr=hdr,
            audio_fmt=audio_fmt,
            out_path=out_path,
            title_tag=title_tag,
            author_tag=author_tag,
            cover_path=None,
            start_sec=start_sec,
            end_sec=end_sec,
        )
        proc = await asyncio.to_thread(
            lambda: subprocess.run(cmd_nocover, capture_output=True, text=True, timeout=180, env=env)
        )

    if proc.returncode != 0 or not os.path.exists(out_path):
        raise classify_processing_error(proc.stderr or "")
    return out_path


@router.get("/audio")
async def extract_audio_endpoint(
    workspace: ExitStack = Depends(_response_workspace),
    token: str = Query(..., min_length=8),
    format: AudioFormatType = Query(default="mp3"),
    start_time: str | None = Query(default=None),
    end_time: str | None = Query(default=None),
    filename: str | None = Query(default=None),
):
    entry = store.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="Audio token expired or not found")
    try:
        validate_public_url(entry.target_url)
        st_sec = parse_time_to_seconds(start_time)
        ed_sec = parse_time_to_seconds(end_time)
        if st_sec is not None and ed_sec is not None and ed_sec <= st_sec:
            raise ValueError("结束时间必须大于开始时间")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ext, media_type = _AUDIO_FORMAT_META[format]
    stem = sanitize_filename(Path(entry.filename).stem)
    out_name = _safe_override_filename(filename, f"{stem}{ext}")
    tmp_dir = _workspace(workspace, "omnidown_mp3_")
    out_path = await _build_audio_file(
        entry, tmp_dir, out_name, audio_fmt=format, start_sec=st_sec, end_sec=ed_sec
    )
    await verify_media_output(out_path, format)

    return FileResponse(
        path=out_path,
        media_type=media_type,
        headers={"Content-Disposition": _content_disposition(out_name)},
    )


def _build_gif_ffmpeg_cmd(
    ffmpeg_bin: str,
    *,
    input_target: str,
    hdr: str,
    out_path: str,
    start_sec: float | None = None,
    end_sec: float | None = None,
    width: int = 480,
    fps: int = 14,
    with_progress: bool = False,
) -> list[str]:
    st = start_sec or 0.0
    # Cap GIF duration at 15 seconds max to prevent runaway memory/size
    max_dur = 15.0
    if end_sec is not None and end_sec > st:
        dur = min(max_dur, end_sec - st)
    else:
        dur = max_dur

    cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    if with_progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    if st > 0:
        cmd += ["-ss", f"{st:.3f}"]
    cmd += ["-t", f"{dur:.3f}"]
    if hdr and input_target.startswith(("http://", "https://")):
        cmd += ["-headers", hdr]
    vf = (
        f"fps={max(6, min(fps, 24))},scale={max(200, min(width, 720))}:-1:flags=lanczos,"
        "split[s0][s1];[s0]palettegen=max_colors=192:stats_mode=diff[p];"
        "[s1][p]paletteuse=dither=bayer:bayer_scale=5"
    )
    cmd += ["-i", input_target, "-vf", vf, "-loop", "0", out_path]
    return cmd


@router.get("/gif")
async def convert_video_to_gif(
    workspace: ExitStack = Depends(_response_workspace),
    token: str = Query(..., min_length=8),
    start_time: str | None = Query(default=None),
    end_time: str | None = Query(default=None),
    width: int = Query(default=480, ge=200, le=720),
    fps: int = Query(default=14, ge=6, le=24),
    filename: str | None = Query(default=None),
):
    entry = store.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="GIF token expired or not found")
    ffmpeg_bin = resolve_ffmpeg()
    if not ffmpeg_bin:
        raise HTTPException(status_code=503, detail="ffmpeg is not installed on the server")

    try:
        validate_public_url(entry.target_url)
        st_sec = parse_time_to_seconds(start_time)
        ed_sec = parse_time_to_seconds(end_time)
        if st_sec is not None and ed_sec is not None and ed_sec <= st_sec:
            raise ValueError("结束时间必须大于开始时间")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    stem = sanitize_filename(Path(entry.filename).stem)
    gif_name = _safe_override_filename(filename, f"{stem}.gif")
    tmp_dir = _workspace(workspace, "omnidown_gif_")
    out_path = os.path.join(tmp_dir, gif_name)
    gif_input = entry.target_url
    if is_socks_proxy() and gif_input.startswith(("http://", "https://")):
        gif_input = await _maybe_prefetch_for_socks(
            gif_input, entry.headers, tmp_dir, "socks_gif_src.bin", is_hls=entry.is_hls
        )
    hdr = _ffmpeg_headers_arg(entry.headers)
    cmd = _build_gif_ffmpeg_cmd(
        ffmpeg_bin,
        input_target=gif_input,
        hdr=hdr,
        out_path=out_path,
        start_sec=st_sec,
        end_sec=ed_sec,
        width=width,
        fps=fps,
    )

    proc = await asyncio.to_thread(
        subprocess.run, cmd, capture_output=True, text=True, timeout=180, env=subprocess_proxy_env()
    )
    if proc.returncode or not os.path.exists(out_path):
        raise classify_processing_error(proc.stderr or "")
    await verify_media_output(out_path, "gif")

    return FileResponse(
        path=out_path,
        media_type="image/gif",
        headers={"Content-Disposition": _content_disposition(gif_name)},
    )


async def _run_async_ffmpeg_job(
    job: _TranscodeJob,
    entry: ProxyEntry,
    req: TranscodeJobCreateRequest,
    start_sec: float | None,
    end_sec: float | None,
) -> None:
    ffmpeg_bin = resolve_ffmpeg()
    if not ffmpeg_bin:
        job.status = "failed"
        job.error_code = "component"
        job.error = "缺少 FFmpeg，无法处理媒体"
        return

    job.stage = "排队等待转码槽位…"
    async with _FFMPEG_JOB_SEM:
        tmp_dir = tempfile.mkdtemp(prefix="omnidown_job_")
        with active_workspace(tmp_dir):
            await _process_job(job, entry, req, start_sec, end_sec, ffmpeg_bin, tmp_dir)


async def _process_job(
    job: _TranscodeJob, entry: ProxyEntry, req: TranscodeJobCreateRequest,
    start_sec: float | None, end_sec: float | None, ffmpeg_bin: str, tmp_dir: str,
) -> None:
    job.tmp_dir = tmp_dir
    job.status = "running"
    hdr = _ffmpeg_headers_arg(entry.headers)
    mode = req.mode
    out_path = os.path.join(tmp_dir, job.filename)

    effective_duration = entry.duration_seconds or 0.0
    if start_sec is not None or end_sec is not None:
        s0 = start_sec or 0.0
        s1 = end_sec if end_sec is not None else effective_duration
        if entry.duration_seconds:
            s1 = min(s1, entry.duration_seconds)
        effective_duration = max(0, s1 - s0)
    if mode == "gif":
        effective_duration = min(15, effective_duration)
    has_audio = False
    total_us = int(effective_duration * 1_000_000)

    try:
        input_target = entry.target_url
        audio_mux_target = entry.audio_url_for_mux
        if audio_mux_target and audio_mux_target.startswith(("http://", "https://")):
            validate_public_url(audio_mux_target)

        is_clip = start_sec is not None or end_sec is not None
        is_hls = entry.is_hls or entry.target_url.split("?")[0].endswith(".m3u8")
        is_audio_mode = mode in _AUDIO_FORMAT_META

        # High-speed pre-fetch (Aria2 multi-connection or concurrent HLS) for full-stream jobs.
        # Under SOCKS5 proxy, skip here and let the dedicated SOCKS5 prefetch block below handle
        # both regular streams and HLS playlists once without redundant fetches.
        if not is_clip and req.use_aria2 and not is_socks_proxy():
            if is_audio_mode and audio_mux_target and audio_mux_target.startswith(("http://", "https://")):
                job.stage = "Aria2 多线程高速预拉纯音频流…"
                local_aud = await aria2_prefetch_file(
                    audio_mux_target, entry.headers, tmp_dir, "prefetch_audio.bin"
                )
                if local_aud:
                    audio_mux_target = local_aud
                    job.progress_pct = 35
            elif is_hls and not audio_mux_target:
                job.stage = "HLS 多协程并发拉取分片…"
                joined = await concurrent_hls_prefetch_ts(
                    entry.target_url,
                    entry.headers,
                    tmp_dir,
                    on_segment_progress=lambda done, tot: setattr(
                        job, "progress_pct", max(1, min(45, int((done / max(1, tot)) * 45)))
                    ),
                )
                if joined:
                    input_target = joined
            elif input_target.startswith(("http://", "https://")):
                job.stage = "Aria2 多线程高速预拉流…"
                local_in = await aria2_prefetch_file(
                    input_target, entry.headers, tmp_dir, "prefetch_video.bin"
                )
                if local_in:
                    input_target = local_in
                    job.progress_pct = 35
                if audio_mux_target and audio_mux_target.startswith(("http://", "https://")):
                    local_aud = await aria2_prefetch_file(
                        audio_mux_target, entry.headers, tmp_dir, "prefetch_audio.bin"
                    )
                    if local_aud:
                        audio_mux_target = local_aud

        # FFmpeg/FFprobe do not natively support SOCKS5 proxies: prefetch remote streams via httpx first.
        if is_socks_proxy():
            if is_audio_mode:
                if audio_mux_target and audio_mux_target.startswith(("http://", "https://")):
                    job.stage = "经 SOCKS5 代理预拉音频流…"
                    audio_mux_target = await _maybe_prefetch_for_socks(
                        audio_mux_target, entry.headers, tmp_dir, "socks_audio.bin"
                    )
                    job.progress_pct = max(job.progress_pct, 35)
                elif input_target.startswith(("http://", "https://")):
                    job.stage = "经 SOCKS5 代理预拉媒体流…"
                    input_target = await _maybe_prefetch_for_socks(
                        input_target, entry.headers, tmp_dir, "socks_video.bin", is_hls=is_hls
                    )
                    job.progress_pct = max(job.progress_pct, 35)
            else:
                if input_target.startswith(("http://", "https://")):
                    job.stage = "经 SOCKS5 代理预拉视频流…"
                    input_target = await _maybe_prefetch_for_socks(
                        input_target,
                        entry.headers,
                        tmp_dir,
                        "socks_video.bin",
                        is_hls=is_hls,
                        on_segment_progress=lambda done, tot: setattr(
                            job, "progress_pct", max(1, min(45, int((done / max(1, tot)) * 45)))
                        ),
                    )
                    job.progress_pct = max(job.progress_pct, 35)
                if (
                    audio_mux_target
                    and mode not in ("mute_mp4", "gif")
                    and audio_mux_target.startswith(("http://", "https://"))
                ):
                    job.stage = "经 SOCKS5 代理预拉音轨流…"
                    audio_mux_target = await _maybe_prefetch_for_socks(
                        audio_mux_target, entry.headers, tmp_dir, "socks_audio.bin"
                    )
                    job.progress_pct = max(job.progress_pct, 45)

        if is_audio_mode:
            audio_fmt: AudioFormatType = mode  # type: ignore[assignment]
            _, mtype = _AUDIO_FORMAT_META[audio_fmt]
            job.media_type = mtype
            job.stage = f"提取 {audio_fmt.upper()} 音频并写入元数据封面…"
            cover_path = (
                await _fetch_cover_jpeg(entry.cover_target_url, entry.headers, tmp_dir)
                if audio_fmt in ("mp3", "m4a", "flac")
                else None
            )
            audio_source = audio_mux_target or input_target
            cmd = _build_audio_ffmpeg_cmd(
                ffmpeg_bin,
                input_target=audio_source,
                hdr=hdr,
                audio_fmt=audio_fmt,
                out_path=out_path,
                title_tag=entry.meta_title or Path(entry.filename).stem,
                author_tag=entry.meta_author or "OmniDown",
                cover_path=cover_path,
                start_sec=start_sec,
                end_sec=end_sec,
                with_progress=True,
            )
        elif mode == "gif":
            job.media_type = "image/gif"
            job.stage = "生成调色板并渲染高清真 GIF…"
            cmd = _build_gif_ffmpeg_cmd(
                ffmpeg_bin,
                input_target=input_target,
                hdr=hdr,
                out_path=out_path,
                start_sec=start_sec,
                end_sec=end_sec,
                with_progress=True,
            )
        else:
            # Video MP4 modes: h264_mp4 | mux_mp4 | mute_mp4
            job.media_type = "video/mp4"
            srt_content = ""
            sub_lang = "und"
            if req.subtitle_token:
                sub_entry = store.get(req.subtitle_token)
                if not sub_entry:
                    raise MediaError("expired", "字幕链接已失效，请重新解析")
                job.stage = "下载并转换内封软字幕…"
                srt_content = await _fetch_subtitle_srt_text(sub_entry)
                sub_lang = (sub_entry.subtitle_lang or "chi")[:3]

            vcodec, has_audio = await _probe_streams_info(input_target, entry.headers)
            mute_video = mode == "mute_mp4"

            # SponsorBlock multi-interval cut calculation
            keep_intervals: list[tuple[float, float]] | None = None
            if req.remove_sponsor and req.sponsor_segments and (entry.duration_seconds or end_sec):
                dur_bound = entry.duration_seconds or (end_sec or 3600.0)
                intervals = compute_keep_intervals(
                    dur_bound, req.sponsor_segments, clip_start=start_sec, clip_end=end_sec
                )
                if not intervals:
                    raise MediaError("invalid_media", "剪辑后没有可用片段")
                effective_duration = sum(end - start for start, end in intervals)
                total_us = int(effective_duration * 1_000_000)
                if len(intervals) > 1:
                    keep_intervals = intervals
                elif len(intervals) == 1:
                    start_sec, end_sec = intervals[0]

            need_reencode = (
                (mode == "h264_mp4" and vcodec not in ("h264", "avc1"))
                or keep_intervals is not None
                or start_sec is not None or end_sec is not None
            )

            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-progress",
                "pipe:1",
                "-nostats",
            ]
            seek_flags = _input_seek_args(start_sec, end_sec) if keep_intervals is None else []

            cmd += seek_flags
            if hdr and input_target.startswith(("http://", "https://")):
                cmd += ["-headers", hdr]
            cmd += ["-i", input_target]

            next_input_idx = 1
            audio_input_idx = 0
            if audio_mux_target and not mute_video:
                cmd += seek_flags
                if audio_mux_target.startswith(("http://", "https://")) and hdr:
                    cmd += ["-headers", hdr]
                cmd += ["-i", audio_mux_target]
                audio_input_idx = next_input_idx
                next_input_idx += 1
                has_audio = True

            sub_input_idx: int | None = None
            if req.subtitle_token:
                if keep_intervals or start_sec is not None or end_sec is not None:
                    intervals = keep_intervals or [(start_sec or 0.0, end_sec)]
                    srt_content = retime_srt(srt_content, intervals)
                if not srt_content.strip():
                    raise MediaError("invalid_media", "所选片段没有可内封的字幕")
                sub_srt_path = Path(tmp_dir) / "embed_sub.srt"
                sub_srt_path.write_text(srt_content, encoding="utf-8")
                cmd += ["-f", "srt", "-i", str(sub_srt_path)]
                sub_input_idx = next_input_idx
                next_input_idx += 1

            if keep_intervals is not None:
                job.stage = f"SponsorBlock 智能剪除广告段（保留 {len(keep_intervals)} 段正片）…"
                n_seg = len(keep_intervals)
                f_parts: list[str] = []
                concat_ins: list[str] = []
                use_aud = has_audio and not mute_video
                for idx, (kst, ked) in enumerate(keep_intervals):
                    f_parts.append(
                        f"[0:v:0]trim=start={kst}:end={ked},setpts=PTS-STARTPTS[v{idx}]"
                    )
                    if use_aud:
                        f_parts.append(
                            f"[{audio_input_idx}:a:0]atrim=start={kst}:end={ked},asetpts=PTS-STARTPTS[a{idx}]"
                        )
                        concat_ins.append(f"[v{idx}][a{idx}]")
                    else:
                        concat_ins.append(f"[v{idx}]")

                if use_aud:
                    f_parts.append(f"{''.join(concat_ins)}concat=n={n_seg}:v=1:a=1[outv][outa]")
                    cmd += ["-filter_complex", ";".join(f_parts), "-map", "[outv]", "-map", "[outa]"]
                else:
                    f_parts.append(f"{''.join(concat_ins)}concat=n={n_seg}:v=1:a=0[outv]")
                    cmd += ["-filter_complex", ";".join(f_parts), "-map", "[outv]"]
            else:
                cmd += ["-map", "0:v:0"]
                if mute_video:
                    job.stage = "导出无声纯画面视频流…"
                    cmd += ["-an"]
                elif audio_mux_target:
                    job.stage = "合并高清音视频流…"
                    cmd += ["-map", f"{audio_input_idx}:a:0"]
                elif has_audio:
                    cmd += ["-map", "0:a:0?"]

            if sub_input_idx is not None:
                cmd += [
                    "-map",
                    f"{sub_input_idx}:0",
                    "-c:s",
                    "mov_text",
                    "-metadata:s:s:0",
                    f"language={sub_lang}",
                ]

            if need_reencode:
                if not keep_intervals:
                    job.stage = "转换为兼容 H.264 编码…"
                cmd += [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "22",
                    "-pix_fmt",
                    "yuv420p",
                ]
                if not mute_video and has_audio:
                    cmd += ["-c:a", "aac", "-b:a", "192k"]
                cmd += ["-movflags", "+faststart", out_path]
            else:
                if not job.stage or job.stage.startswith(("排队", "Aria2", "HLS")):
                    job.stage = "高速无损封装 MP4…"
                cmd += ["-c:v", "copy"]
                if not mute_video and has_audio:
                    cmd += ["-c:a", "copy"]
                cmd += ["-movflags", "+faststart", out_path]

        await run_with_progress(cmd, total_us, job)
        job.stage = "校验文件、音视频轨与时长…"
        job.progress_pct = 99
        await verify_media_output(
            out_path, mode, expected_duration=effective_duration,
            require_audio=has_audio and mode != "mute_mp4",
            require_subtitle=bool(req.subtitle_token),
        )
        job.out_path = out_path
        job.progress_pct = 100
        job.stage = "处理完成"
        job.status = "completed"
    except MediaError as exc:
        job.status, job.error_code, job.error = "failed", exc.code, str(exc)
    except (TimeoutError, httpx.TimeoutException):
        job.status, job.error_code, job.error = "failed", "network", "处理超时，请稍后重试"
    except Exception:
        job.status, job.error_code, job.error = "failed", "processing", "处理失败，请重试或更换格式"
    finally:
        if job.status != "completed":
            _cleanup_dir(tmp_dir)
            job.tmp_dir = None


def _job_ext_for_mode(mode: str) -> str:
    if mode in _AUDIO_FORMAT_META:
        return _AUDIO_FORMAT_META[mode][0]
    if mode == "gif":
        return ".gif"
    return ".mp4"


@router.post("/jobs", response_model=TranscodeJobStatus)
async def create_transcode_job(req: TranscodeJobCreateRequest) -> TranscodeJobStatus:
    if req.subtitle_token and not req.mode.endswith("_mp4"):
        raise HTTPException(400, "仅 MP4 输出支持内封字幕")
    request_id = req.request_id or uuid.uuid4().hex
    fingerprint = hashlib.sha256(req.model_dump_json().encode()).hexdigest()
    if req.request_id:
        previous = store.get_job(request_id)
        if previous:
            if previous.request_fingerprint != fingerprint:
                raise HTTPException(409, "请求编号已用于其他输出")
            return await get_transcode_job(request_id)
    entry = store.get(req.token)
    if not entry:
        raise HTTPException(status_code=404, detail="Token expired or not found")
    try:
        validate_public_url(entry.target_url)
        st_sec = parse_time_to_seconds(req.start_time)
        ed_sec = parse_time_to_seconds(req.end_time)
        if st_sec is not None and ed_sec is not None and ed_sec <= st_sec:
            raise ValueError("结束时间必须大于开始时间")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ext = _job_ext_for_mode(req.mode)
    clip_tag = ""
    if st_sec is not None or ed_sec is not None:
        clip_tag = f"_clip{int(st_sec or 0)}-{int(ed_sec or 0)}"
    elif req.mode == "mute_mp4":
        clip_tag = "_muted"
    default_name = f"{sanitize_filename(Path(entry.filename).stem)}{clip_tag}{ext}"
    fname = _safe_override_filename(req.filename, default_name)

    job = _TranscodeJob(job_id=request_id, filename=fname, request_fingerprint=fingerprint)
    store.put_job(job)

    async def run() -> None:
        try:
            await _run_async_ffmpeg_job(job, entry, req, st_sec, ed_sec)
        except asyncio.CancelledError:
            if job.status != "cancelled":
                job.interrupted()
            raise
        except Exception:
            job.status = "failed"
            job.error_code = "processing"
            job.error = "处理失败，请重试或更换输出格式"
        finally:
            store.workers.pop(job.job_id, None)
            store.put_job(job)

    store.workers[job.job_id] = asyncio.create_task(run())
    return await get_transcode_job(job.job_id)


@router.delete("/jobs/{job_id}", response_model=TranscodeJobStatus)
async def cancel_transcode_job(job_id: str) -> TranscodeJobStatus:
    job = store.get_job(job_id)
    if not job:
        raise HTTPException(404, "找不到任务")
    if job.status in ("queued", "running"):
        job.status = "cancelled"
        job.stage = "已取消"
        task = store.workers.pop(job_id, None)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        store.put_job(job)
    return await get_transcode_job(job_id)


@router.get("/jobs/{job_id}", response_model=TranscodeJobStatus)
async def get_transcode_job(job_id: str) -> TranscodeJobStatus:
    job = store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    dl = f"/api/v1/jobs/{job.job_id}/download" if job.status == "completed" else None
    return TranscodeJobStatus(
        job_id=job.job_id,
        status=job.status,
        progress_pct=job.progress_pct,
        stage=job.stage,
        download_url=dl,
        error=job.error,
        error_code=job.error_code,
    )


class _JobFileResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        with active_workspace(Path(self.path).parent):
            await super().__call__(scope, receive, send)


@router.get("/jobs/{job_id}/download")
async def download_transcode_job(job_id: str) -> FileResponse:
    job = store.get_job(job_id)
    if not job or job.status != "completed" or not job.out_path or not os.path.exists(job.out_path):
        raise HTTPException(status_code=404, detail="Completed job output not available")
    return _JobFileResponse(
        path=job.out_path,
        media_type=job.media_type,
        headers={"Content-Disposition": _content_disposition(job.filename)},
    )


def _extract_token_from_url(local_url: str | None) -> str | None:
    if not local_url or "token=" not in local_url:
        return None
    from urllib.parse import parse_qs, urlparse

    qs = parse_qs(urlparse(local_url).query)
    vals = qs.get("token")
    return vals[0] if vals else None


def _gallery_ext(content_type: str, data: bytes, live: bool) -> str | None:
    mime = content_type.partition(";")[0].strip().lower()
    if mime not in ("", "application/octet-stream", "binary/octet-stream") and not mime.startswith(
        "video/" if live else "image/"
    ):
        return None
    if len(data) >= 12 and data[4:8] == b"ftyp" and int.from_bytes(data[:4], "big") >= 12:
        brand = data[8:12]
        if brand in (b"avif", b"avis", b"heic", b"heix", b"mif1", b"msf1"):
            return None if live else (".avif" if brand.startswith(b"avi") else ".heic")
        if live and brand.startswith((b"iso", b"mp4", b"avc", b"M4V", b"qt  ", b"dash", b"3gp")):
            return ".mp4"
    if live:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    return None


@router.get("/zip")
async def download_gallery_zip(
    task_id: str = Query(..., min_length=6),
    filename: str | None = Query(default=None),
):
    media = store.get_task(task_id)
    if not media:
        raise HTTPException(status_code=404, detail="Task expired or not found")
    if not media.gallery:
        raise HTTPException(status_code=400, detail="This task has no gallery images to archive")

    sem = asyncio.Semaphore(5)
    decoders = asyncio.Semaphore(2)

    expired_status = 0
    received = 0

    async def fetch_entry(token: str, live: bool) -> tuple[bytes, str] | None:
        nonlocal expired_status, received
        entry = store.get(token)
        if not entry:
            expired_status = 410
            return None
        try:
            validate_public_url(entry.target_url)
        except ValueError:
            return None
        async with sem:
            async with entry.client(30.0) as client:
                try:
                    r = await client.get(entry.target_url, headers=entry.headers)
                    if r.status_code in (403, 404, 410):
                        # Older, untyped proxy entries use 502 for incomplete ZIPs.
                        # The explicit reason lets updated clients refresh either form.
                        if entry.content_type == "application/octet-stream":
                            expired_status = expired_status or 502
                        else:
                            expired_status = 410
                    if r.status_code == 200 and r.content:
                        received += 1
                        ext = _gallery_ext(r.headers.get("content-type", ""), r.content, live)
                        if ext:
                            async with decoders:
                                if await asyncio.to_thread(gallery_decodes, r.content, ext):
                                    return r.content, ext
                except (httpx.HTTPError, ValueError):
                    return None
        return None

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_STORED) as zf:
        meta_payload: dict[str, Any] = {
            "platform": media.platform,
            "title": media.title,
            "author": media.author,
            "source_url": media.source_url,
            "extractor_engine": media.extractor_engine,
            "gallery_count": len(media.gallery),
            "created_at": media.created_at,
        }
        zf.writestr("metadata.json", json.dumps(meta_payload, ensure_ascii=False, indent=2))

        tasks: list[tuple[str, asyncio.Task[tuple[bytes, str] | None]]] = []
        for img in media.gallery:
            tok = _extract_token_from_url(img.download_url)
            if tok:
                tasks.append((f"{img.index:02d}_image", asyncio.create_task(fetch_entry(tok, False))))
            if img.live_video_url:
                ltok = _extract_token_from_url(img.live_video_url)
                if ltok:
                    tasks.append((f"{img.index:02d}_live", asyncio.create_task(fetch_entry(ltok, True))))

        added = 0
        for label, t in tasks:
            res = await t
            if res is not None:
                data, ext = res
                zf.writestr(f"{label}{ext}", data)
                added += 1

    expected = sum(1 + bool(image.live_video_url) for image in media.gallery)
    if added != expected:
        raise HTTPException(
            expired_status or 502,
            f"图集收到 {received}/{expected} 项，验证通过 {added}/{expected} 项，请重新解析后重试。",
            headers={"X-OmniDown-Error": "expired"} if expired_status else None,
        )

    zip_name = _safe_override_filename(filename, f"{sanitize_filename(media.title)}_gallery.zip")
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": _content_disposition(zip_name)},
    )

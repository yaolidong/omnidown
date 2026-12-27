from __future__ import annotations

import asyncio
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from PIL import Image

from app.models import ExtractedMedia, TranscodeJobCreateRequest, TranscodeJobStatus
from app.sanitizer import sanitize_filename, validate_public_url

router = APIRouter(prefix="/api/v1", tags=["stream"])

_MAX_ENTRIES = 2500
_TTL_SECONDS = 7200  # 2 hours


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
    created_at: float = field(default_factory=time.time)


@dataclass
class _TranscodeJob:
    job_id: str
    status: Literal["queued", "running", "completed", "failed"] = "queued"
    progress_pct: int = 0
    stage: str = "排队中…"
    out_path: str | None = None
    tmp_dir: str | None = None
    filename: str = "omnidown_media.mp4"
    media_type: str = "video/mp4"
    error: str | None = None
    created_at: float = field(default_factory=time.time)


class _TokenStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, ProxyEntry] = {}
        self._tasks: dict[str, tuple[float, ExtractedMedia]] = {}
        self._jobs: dict[str, _TranscodeJob] = {}

    def _prune_locked(self) -> None:
        now = time.time()
        expired = [k for k, v in self._entries.items() if now - v.created_at > _TTL_SECONDS]
        for k in expired:
            self._entries.pop(k, None)
        if len(self._entries) > _MAX_ENTRIES:
            ordered = sorted(self._entries.items(), key=lambda kv: kv[1].created_at)
            for k, _ in ordered[: len(self._entries) - _MAX_ENTRIES]:
                self._entries.pop(k, None)

        expired_tasks = [k for k, (ts, _) in self._tasks.items() if now - ts > _TTL_SECONDS]
        for k in expired_tasks:
            self._tasks.pop(k, None)
        if len(self._tasks) > 500:
            ordered_t = sorted(self._tasks.items(), key=lambda kv: kv[1][0])
            for k, _ in ordered_t[: len(self._tasks) - 500]:
                self._tasks.pop(k, None)

        expired_jobs = [k for k, j in self._jobs.items() if now - j.created_at > _TTL_SECONDS]
        for k in expired_jobs:
            job = self._jobs.pop(k, None)
            if job and job.tmp_dir:
                shutil.rmtree(job.tmp_dir, ignore_errors=True)

    def put(self, entry: ProxyEntry) -> str:
        token = uuid.uuid4().hex
        with self._lock:
            self._prune_locked()
            self._entries[token] = entry
        return token

    def get(self, token: str) -> ProxyEntry | None:
        with self._lock:
            entry = self._entries.get(token)
            if not entry:
                return None
            if time.time() - entry.created_at > _TTL_SECONDS:
                self._entries.pop(token, None)
                return None
            return entry

    def put_task(self, task_id: str, media: ExtractedMedia) -> None:
        with self._lock:
            self._prune_locked()
            self._tasks[task_id] = (time.time(), media)

    def get_task(self, task_id: str) -> ExtractedMedia | None:
        with self._lock:
            row = self._tasks.get(task_id)
            if not row:
                return None
            ts, media = row
            if time.time() - ts > _TTL_SECONDS:
                self._tasks.pop(task_id, None)
                return None
            return media

    def put_job(self, job: _TranscodeJob) -> None:
        with self._lock:
            self._prune_locked()
            self._jobs[job.job_id] = job

    def get_job(self, job_id: str) -> _TranscodeJob | None:
        with self._lock:
            return self._jobs.get(job_id)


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
    ".srt",
    ".vtt",
    ".zip",
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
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
    return "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k.lower() != "host")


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
        # Strip inline VTT tags like <c.colorE5E5E5> or <00:00:01.000>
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
    # Support locally saved UGE preview screenshots stored in /tmp
    if entry.target_url.startswith("localfile://"):
        local_path = entry.target_url[len("localfile://") :]
        if not os.path.exists(local_path):
            raise HTTPException(status_code=404, detail="Preview screenshot expired")
        return FileResponse(
            path=local_path,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=1800"},
        )
    try:
        validate_public_url(entry.target_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
        try:
            resp = await client.get(entry.target_url, headers=entry.headers)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Thumbnail fetch failed: {exc}") from exc

    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail="Upstream rejected thumbnail")

    content_type = resp.headers.get("content-type", entry.content_type or "image/jpeg")
    return Response(
        content=resp.content,
        media_type=content_type,
        headers={
            "Cache-Control": "public, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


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

    async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
        try:
            resp = await client.get(entry.target_url, headers=entry.headers)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Subtitle fetch failed: {exc}") from exc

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


async def _probe_video_codec(entry: ProxyEntry) -> str | None:
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return None
    hdr = _ffmpeg_headers_arg(entry.headers)
    cmd = [ffprobe_bin, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "default=noprint_wrappers=1:nokey=1"]
    if hdr:
        cmd += ["-headers", hdr]
    cmd.append(entry.target_url)
    try:
        proc = await asyncio.to_thread(
            lambda: subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip().lower() or None
    except Exception:
        pass
    return None


async def _mux_or_transcode_mp4(entry: ProxyEntry, *, force_h264: bool = False) -> tuple[str, str]:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise HTTPException(status_code=503, detail="ffmpeg is not installed on the server")
    tmp_dir = tempfile.mkdtemp(prefix="omnidown_mux_")
    out_path = os.path.join(tmp_dir, sanitize_filename(Path(entry.filename).stem) + ".mp4")

    need_reencode = False
    if force_h264:
        vcodec = await _probe_video_codec(entry)
        need_reencode = vcodec not in ("h264", "avc1")

    hdr = _ffmpeg_headers_arg(entry.headers)
    cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    if hdr:
        cmd += ["-headers", hdr]
    cmd += ["-i", entry.target_url]
    if entry.audio_url_for_mux:
        validate_public_url(entry.audio_url_for_mux)
        if hdr:
            cmd += ["-headers", hdr]
        cmd += ["-i", entry.audio_url_for_mux, "-map", "0:v:0", "-map", "1:a:0"]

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

    def _run(c: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(c, capture_output=True, text=True, timeout=240)

    try:
        proc = await asyncio.to_thread(_run, cmd)
        if proc.returncode != 0 and not need_reencode:
            cmd_fallback = [c for c in cmd if c not in ("-bsf:a", "aac_adtstoasc")]
            proc2 = await asyncio.to_thread(_run, cmd_fallback)
            if proc2.returncode != 0 or not os.path.exists(out_path):
                _cleanup_dir(tmp_dir)
                raise HTTPException(
                    status_code=502,
                    detail=f"FFmpeg muxing failed: {(proc2.stderr or proc.stderr)[:400]}",
                )
        elif proc.returncode != 0 or not os.path.exists(out_path):
            _cleanup_dir(tmp_dir)
            raise HTTPException(
                status_code=502,
                detail=f"FFmpeg H.264 transcode failed: {(proc.stderr or '')[:400]}",
            )
        return tmp_dir, out_path
    except subprocess.TimeoutExpired as exc:
        _cleanup_dir(tmp_dir)
        raise HTTPException(status_code=504, detail="FFmpeg processing timed out") from exc


@router.get("/stream")
async def proxy_stream(
    request: Request,
    background_tasks: BackgroundTasks,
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
        tmp_dir, out_path = await _mux_or_transcode_mp4(entry, force_h264=h264)
        background_tasks.add_task(_cleanup_dir, tmp_dir)
        default_mp4 = entry.filename if entry.filename.lower().endswith(".mp4") else f"{Path(entry.filename).stem}.mp4"
        fname = _safe_override_filename(filename, default_mp4)
        return FileResponse(
            path=out_path,
            media_type="video/mp4",
            headers={"Content-Disposition": _content_disposition(fname)},
        )

    out_filename = _safe_override_filename(filename, entry.filename)
    req_headers = dict(entry.headers)
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header

    client = httpx.AsyncClient(
        follow_redirects=True,
        timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0),
    )
    try:
        upstream_req = client.build_request("GET", entry.target_url, headers=req_headers)
        upstream_resp = await client.send(upstream_req, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"Upstream connection error: {exc}") from exc

    if upstream_resp.status_code >= 400:
        status_code = upstream_resp.status_code
        await upstream_resp.aclose()
        await client.aclose()
        raise HTTPException(status_code=status_code, detail=f"Upstream returned HTTP {status_code}")

    response_headers: dict[str, str] = {
        "Content-Disposition": _content_disposition(out_filename),
        "Accept-Ranges": upstream_resp.headers.get("accept-ranges", "bytes"),
        "X-Content-Type-Options": "nosniff",
    }
    for h in ("content-length", "content-range"):
        val = upstream_resp.headers.get(h)
        if val:
            response_headers[h.title()] = val

    media_type = upstream_resp.headers.get("content-type") or entry.content_type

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
        async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
            resp = await client.get(cover_url, headers=headers)
            if resp.status_code >= 400 or not resp.content:
                return None
        im = Image.open(io.BytesIO(resp.content)).convert("RGB")
        cover_path = os.path.join(tmp_dir, "cover.jpg")
        im.save(cover_path, "JPEG", quality=90)
        return cover_path
    except Exception:
        return None


async def _build_mp3_file(entry: ProxyEntry, tmp_dir: str, mp3_name: str) -> str:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise HTTPException(status_code=503, detail="ffmpeg is not installed on the server")
    out_path = os.path.join(tmp_dir, mp3_name)
    cover_path = await _fetch_cover_jpeg(entry.cover_target_url, entry.headers, tmp_dir)

    hdr = _ffmpeg_headers_arg(entry.headers)
    title_tag = entry.meta_title or Path(entry.filename).stem
    author_tag = entry.meta_author or "OmniDown"

    cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    if hdr:
        cmd += ["-headers", hdr]
    cmd += ["-i", entry.target_url]
    if cover_path:
        cmd += [
            "-i",
            cover_path,
            "-map",
            "0:a:0",
            "-map",
            "1:v:0",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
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
    else:
        cmd += ["-vn", "-c:a", "libmp3lame", "-b:a", "192k", "-id3v2_version", "3"]

    cmd += [
        "-metadata",
        f"title={title_tag}",
        "-metadata",
        f"artist={author_tag}",
        "-metadata",
        "album=OmniDown",
        out_path,
    ]

    proc = await asyncio.to_thread(
        lambda: subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    )
    if proc.returncode != 0 and cover_path:
        # Fallback without cover image if stream mapping failed
        cmd_nocover = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
        if hdr:
            cmd_nocover += ["-headers", hdr]
        cmd_nocover += [
            "-i",
            entry.target_url,
            "-vn",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
            "-id3v2_version",
            "3",
            "-metadata",
            f"title={title_tag}",
            "-metadata",
            f"artist={author_tag}",
            out_path,
        ]
        proc = await asyncio.to_thread(
            lambda: subprocess.run(cmd_nocover, capture_output=True, text=True, timeout=180)
        )

    if proc.returncode != 0 or not os.path.exists(out_path):
        raise HTTPException(
            status_code=502,
            detail=f"Audio extraction failed: {(proc.stderr or '')[:400]}",
        )
    return out_path


@router.get("/audio")
async def extract_audio_mp3(
    background_tasks: BackgroundTasks,
    token: str = Query(..., min_length=8),
    filename: str | None = Query(default=None),
):
    entry = store.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="Audio token expired or not found")
    try:
        validate_public_url(entry.target_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    stem = sanitize_filename(Path(entry.filename).stem)
    mp3_name = _safe_override_filename(filename, f"{stem}.mp3")
    tmp_dir = tempfile.mkdtemp(prefix="omnidown_mp3_")
    try:
        out_path = await _build_mp3_file(entry, tmp_dir, mp3_name)
    except subprocess.TimeoutExpired as exc:
        _cleanup_dir(tmp_dir)
        raise HTTPException(status_code=504, detail="Audio extraction timed out") from exc
    except Exception:
        _cleanup_dir(tmp_dir)
        raise

    background_tasks.add_task(_cleanup_dir, tmp_dir)
    return FileResponse(
        path=out_path,
        media_type="audio/mpeg",
        headers={"Content-Disposition": _content_disposition(mp3_name)},
    )


async def _run_async_ffmpeg_job(job: _TranscodeJob, entry: ProxyEntry, mode: str) -> None:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        job.status = "failed"
        job.error = "ffmpeg is not installed"
        return

    tmp_dir = tempfile.mkdtemp(prefix="omnidown_job_")
    job.tmp_dir = tmp_dir
    job.status = "running"
    hdr = _ffmpeg_headers_arg(entry.headers)
    total_us = int((entry.duration_seconds or 0) * 1_000_000)

    try:
        if mode == "mp3":
            job.stage = "提取 MP3 并写入 ID3 封面…"
            job.media_type = "audio/mpeg"
            out_path = os.path.join(tmp_dir, job.filename)
            cover_path = await _fetch_cover_jpeg(entry.cover_target_url, entry.headers, tmp_dir)
            cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats"]
            if hdr:
                cmd += ["-headers", hdr]
            cmd += ["-i", entry.target_url]
            if cover_path:
                cmd += [
                    "-i",
                    cover_path,
                    "-map",
                    "0:a:0",
                    "-map",
                    "1:v:0",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "192k",
                    "-c:v",
                    "mjpeg",
                    "-id3v2_version",
                    "3",
                    "-disposition:v:0",
                    "attached_pic",
                ]
            else:
                cmd += ["-vn", "-c:a", "libmp3lame", "-b:a", "192k", "-id3v2_version", "3"]
            cmd += [
                "-metadata",
                f"title={entry.meta_title or Path(entry.filename).stem}",
                "-metadata",
                f"artist={entry.meta_author or 'OmniDown'}",
                out_path,
            ]
        else:
            job.media_type = "video/mp4"
            out_path = os.path.join(tmp_dir, job.filename)
            need_reencode = False
            if mode == "h264_mp4":
                job.stage = "检测编码并转换为兼容 H.264…"
                vcodec = await _probe_video_codec(entry)
                need_reencode = vcodec not in ("h264", "avc1")
            else:
                job.stage = "无损合并音视频流…"

            cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats"]
            if hdr:
                cmd += ["-headers", hdr]
            cmd += ["-i", entry.target_url]
            if entry.audio_url_for_mux:
                validate_public_url(entry.audio_url_for_mux)
                if hdr:
                    cmd += ["-headers", hdr]
                cmd += ["-i", entry.audio_url_for_mux, "-map", "0:v:0", "-map", "1:a:0"]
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
                cmd += ["-c", "copy", "-movflags", "+faststart", out_path]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdout is not None
        while True:
            line_bytes = await proc.stdout.readline()
            if not line_bytes:
                break
            line = line_bytes.decode("utf-8", errors="ignore").strip()
            if line.startswith("out_time_us=") and total_us > 0:
                try:
                    cur_us = int(line.split("=", 1)[1])
                    job.progress_pct = max(1, min(99, int((cur_us / total_us) * 100)))
                except ValueError:
                    pass
            elif line == "progress=end":
                job.progress_pct = 99

        stderr_data = await proc.stderr.read() if proc.stderr else b""
        rc = await proc.wait()
        if rc != 0 or not os.path.exists(out_path):
            job.status = "failed"
            job.error = stderr_data.decode("utf-8", errors="ignore")[:400] or f"FFmpeg exited {rc}"
            _cleanup_dir(tmp_dir)
            job.tmp_dir = None
            return

        job.out_path = out_path
        job.progress_pct = 100
        job.stage = "处理完成"
        job.status = "completed"
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)
        _cleanup_dir(tmp_dir)
        job.tmp_dir = None


@router.post("/jobs", response_model=TranscodeJobStatus)
async def create_transcode_job(req: TranscodeJobCreateRequest) -> TranscodeJobStatus:
    entry = store.get(req.token)
    if not entry:
        raise HTTPException(status_code=404, detail="Token expired or not found")
    validate_public_url(entry.target_url)

    ext = ".mp3" if req.mode == "mp3" else ".mp4"
    default_name = f"{sanitize_filename(Path(entry.filename).stem)}{ext}"
    fname = _safe_override_filename(req.filename, default_name)

    job = _TranscodeJob(job_id=uuid.uuid4().hex[:16], filename=fname)
    store.put_job(job)
    asyncio.create_task(_run_async_ffmpeg_job(job, entry, req.mode))
    return TranscodeJobStatus(
        job_id=job.job_id,
        status=job.status,
        progress_pct=job.progress_pct,
        stage=job.stage,
    )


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
    )


@router.get("/jobs/{job_id}/download")
async def download_transcode_job(job_id: str) -> FileResponse:
    job = store.get_job(job_id)
    if not job or job.status != "completed" or not job.out_path or not os.path.exists(job.out_path):
        raise HTTPException(status_code=404, detail="Completed job output not available")
    return FileResponse(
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


def _guess_ext(content_type: str, fallback: str = ".jpg") -> str:
    ct = (content_type or "").lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "gif" in ct:
        return ".gif"
    if "mp4" in ct:
        return ".mp4"
    if "jpeg" in ct or "jpg" in ct:
        return ".jpg"
    return fallback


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

    async def fetch_entry(token: str, default_ext: str) -> tuple[bytes, str] | None:
        entry = store.get(token)
        if not entry:
            return None
        try:
            validate_public_url(entry.target_url)
        except ValueError:
            return None
        async with sem:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
                try:
                    r = await client.get(entry.target_url, headers=entry.headers)
                    if r.status_code < 400 and r.content:
                        return r.content, _guess_ext(r.headers.get("content-type", ""), default_ext)
                except httpx.HTTPError:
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
                tasks.append((f"{img.index:02d}_image", asyncio.create_task(fetch_entry(tok, ".jpg"))))
            if img.live_video_url:
                ltok = _extract_token_from_url(img.live_video_url)
                if ltok:
                    tasks.append((f"{img.index:02d}_live", asyncio.create_task(fetch_entry(ltok, ".mp4"))))

        added = 0
        for label, t in tasks:
            res = await t
            if res is not None:
                data, ext = res
                zf.writestr(f"{label}{ext}", data)
                added += 1

    if added == 0:
        raise HTTPException(status_code=502, detail="Failed to download any gallery items from upstream")

    zip_name = _safe_override_filename(filename, f"{sanitize_filename(media.title)}_gallery.zip")
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": _content_disposition(zip_name)},
    )

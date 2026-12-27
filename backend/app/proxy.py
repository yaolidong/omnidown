from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from app.models import ExtractedMedia
from app.sanitizer import sanitize_filename, validate_public_url

router = APIRouter(prefix="/api/v1", tags=["stream"])

_MAX_ENTRIES = 2000
_TTL_SECONDS = 7200  # 2 hours


@dataclass
class ProxyEntry:
    target_url: str
    headers: dict[str, str]
    filename: str
    content_type: str = "application/octet-stream"
    audio_url_for_mux: str | None = None
    is_hls: bool = False
    created_at: float = field(default_factory=time.time)


class _TokenStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, ProxyEntry] = {}
        self._tasks: dict[str, tuple[float, ExtractedMedia]] = {}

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


store = _TokenStore()


def register_proxy_token(
    target_url: str,
    *,
    headers: dict[str, str] | None = None,
    filename: str = "omnidown_media.mp4",
    content_type: str = "application/octet-stream",
    audio_url_for_mux: str | None = None,
    is_hls: bool = False,
) -> str:
    return store.put(
        ProxyEntry(
            target_url=target_url,
            headers=dict(headers or {}),
            filename=filename,
            content_type=content_type,
            audio_url_for_mux=audio_url_for_mux,
            is_hls=is_hls,
        )
    )


def register_task_media(media: ExtractedMedia) -> None:
    store.put_task(media.task_id, media)


def _content_disposition(filename: str) -> str:
    ascii_fallback = filename.encode("ascii", "ignore").decode("ascii").strip()
    if not ascii_fallback or ascii_fallback.startswith("."):
        ext = Path(filename).suffix or ".bin"
        ascii_fallback = f"omnidown_media{ext}"
    ascii_fallback = ascii_fallback.replace('"', "")
    utf8_encoded = quote(filename, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_encoded}'


def _ffmpeg_headers_arg(headers: dict[str, str]) -> str:
    # FFmpeg requires CRLF-terminated header lines.
    return "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k.lower() != "host")


def _cleanup_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


@router.get("/thumb")
async def proxy_thumbnail(token: str = Query(..., min_length=8)):
    entry = store.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="Thumbnail token expired or not found")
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


async def _mux_to_mp4(entry: ProxyEntry) -> tuple[str, str]:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise HTTPException(status_code=503, detail="ffmpeg is not installed on the server")
    tmp_dir = tempfile.mkdtemp(prefix="omnidown_mux_")
    out_path = os.path.join(tmp_dir, sanitize_filename(Path(entry.filename).stem) + ".mp4")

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
    cmd += ["-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", out_path]

    def _run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=180)

    try:
        proc = await asyncio.to_thread(_run)
        if proc.returncode != 0:
            # Retry without aac_adtstoasc filter (e.g., for opus/mp3 or already clean mp4)
            cmd_fallback = [c for c in cmd if c not in ("-bsf:a", "aac_adtstoasc")]
            proc2 = await asyncio.to_thread(
                lambda: subprocess.run(cmd_fallback, capture_output=True, text=True, timeout=180)
            )
            if proc2.returncode != 0 or not os.path.exists(out_path):
                _cleanup_dir(tmp_dir)
                raise HTTPException(
                    status_code=502,
                    detail=f"FFmpeg muxing failed: {(proc2.stderr or proc.stderr)[:400]}",
                )
        return tmp_dir, out_path
    except subprocess.TimeoutExpired as exc:
        _cleanup_dir(tmp_dir)
        raise HTTPException(status_code=504, detail="FFmpeg muxing timed out") from exc


@router.get("/stream")
async def proxy_stream(
    request: Request,
    background_tasks: BackgroundTasks,
    token: str = Query(..., min_length=8),
):
    entry = store.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="Download token expired or not found")
    try:
        validate_public_url(entry.target_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if entry.audio_url_for_mux or entry.is_hls or entry.target_url.split("?")[0].endswith(".m3u8"):
        tmp_dir, out_path = await _mux_to_mp4(entry)
        background_tasks.add_task(_cleanup_dir, tmp_dir)
        fname = entry.filename if entry.filename.lower().endswith(".mp4") else f"{entry.filename}.mp4"
        return FileResponse(
            path=out_path,
            media_type="video/mp4",
            headers={"Content-Disposition": _content_disposition(fname)},
        )

    req_headers = dict(entry.headers)
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header

    client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0))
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
        "Content-Disposition": _content_disposition(entry.filename),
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


@router.get("/audio")
async def extract_audio_mp3(
    background_tasks: BackgroundTasks,
    token: str = Query(..., min_length=8),
):
    entry = store.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="Audio token expired or not found")
    try:
        validate_public_url(entry.target_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise HTTPException(status_code=503, detail="ffmpeg is not installed on the server")

    stem = sanitize_filename(Path(entry.filename).stem)
    mp3_name = f"{stem}.mp3"

    tmp_dir = tempfile.mkdtemp(prefix="omnidown_mp3_")
    out_path = os.path.join(tmp_dir, mp3_name)
    hdr = _ffmpeg_headers_arg(entry.headers)
    cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    if hdr:
        cmd += ["-headers", hdr]
    cmd += ["-i", entry.target_url, "-vn", "-c:a", "libmp3lame", "-b:a", "192k", out_path]

    def _run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=180)

    try:
        proc = await asyncio.to_thread(_run)
        if proc.returncode != 0 or not os.path.exists(out_path):
            _cleanup_dir(tmp_dir)
            raise HTTPException(
                status_code=502,
                detail=f"Audio extraction failed: {(proc.stderr or '')[:400]}",
            )
    except subprocess.TimeoutExpired as exc:
        _cleanup_dir(tmp_dir)
        raise HTTPException(status_code=504, detail="Audio extraction timed out") from exc

    background_tasks.add_task(_cleanup_dir, tmp_dir)
    return FileResponse(
        path=out_path,
        media_type="audio/mpeg",
        headers={"Content-Disposition": _content_disposition(mp3_name)},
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
async def download_gallery_zip(task_id: str = Query(..., min_length=6)):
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

    zip_name = f"{sanitize_filename(media.title)}_gallery.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": _content_disposition(zip_name)},
    )

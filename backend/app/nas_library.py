"""Server-side NAS offline download queue, Emby/Jellyfin media library archival, and Range playback."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import danmaku as danmaku_mod
from app import notifications as notify_mod
from app import proxy as proxy_mod
from app import storage
from app.accelerator import http_prefetch_file, parse_time_to_seconds
from app.binaries import get_data_dir, resolve_ffmpeg
from app.events import publish_event
from app.extract_errors import redact_error
from app.media_metadata import remux_mp4_with_metadata, write_ffmetadata_file
from app.media_validation import MediaError, verify_media_output
from app.models import SponsorSegment, TranscodeJobCreateRequest
from app.sanitizer import (
    PLATFORM_LABELS,
    apply_naming_template,
    detect_platform,
    is_socks_proxy,
    sanitize_filename,
    validate_public_url,
)
from app.security import OmniDownSecurityMiddleware, is_auth_required, is_loopback_request
from app.subtitles import cues_to_srt, merge_bilingual_srt, parse_subtitles

NasSaveMode = Literal[
    "direct",
    "mux_mp4",
    "h264_mp4",
    "mute_mp4",
    "mp3",
    "m4a",
    "wav",
    "flac",
    "opus",
    "gif",
    "gallery",
]

_NAS_SEM = asyncio.Semaphore(
    max(1, min(6, int(os.environ.get("OMNIDOWN_NAS_CONCURRENCY", "2") or "2")))
)
_NAS_WORKERS: dict[str, asyncio.Task[Any]] = {}
_ID_RE = re.compile(r"^[a-f0-9]{16,32}$")


def get_download_dir() -> Path:
    env_dir = os.environ.get("OMNIDOWN_DOWNLOAD_DIR", "").strip()
    if env_dir:
        p = Path(env_dir).expanduser().resolve()
    else:
        p = (get_data_dir() / "downloads").resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


@contextmanager
def _db():
    with storage._DB_LOCK:
        conn = storage._get_conn()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS nas_downloads (
                    id TEXT PRIMARY KEY,
                    task_id TEXT,
                    platform TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL,
                    quality TEXT NOT NULL DEFAULT 'HD',
                    mode TEXT NOT NULL DEFAULT 'direct',
                    status TEXT NOT NULL DEFAULT 'queued',
                    progress_pct INTEGER NOT NULL DEFAULT 0,
                    stage TEXT NOT NULL DEFAULT '排队中…',
                    rel_path TEXT,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    duration_seconds REAL,
                    nfo_path TEXT,
                    cover_path TEXT,
                    subtitle_paths_json TEXT NOT NULL DEFAULT '[]',
                    danmaku_path TEXT,
                    extra_paths_json TEXT NOT NULL DEFAULT '[]',
                    error TEXT,
                    request_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    completed_at REAL
                )
                """
            )
            cols = {row[1] for row in conn.execute("PRAGMA table_info(nas_downloads)")}
            if "extra_paths_json" not in cols:
                conn.execute("ALTER TABLE nas_downloads ADD COLUMN extra_paths_json TEXT NOT NULL DEFAULT '[]'")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_nas_downloads_created ON nas_downloads(created_at DESC)"
            )
            yield conn


def _assert_inside_root(root: Path, candidate: Path) -> Path:
    root_res = root.resolve()
    # Check EVERY unresolved segment beneath root BEFORE resolving symlinks.
    for ancestor in (candidate, *candidate.parents):
        if ancestor == root or ancestor == root_res:
            break
        if ancestor.is_symlink():
            raise ValueError("拒绝写入或访问符号链接目录或文件")
    cand_res = candidate.resolve()
    if not cand_res.is_relative_to(root_res) or cand_res == root_res:
        raise ValueError("拒绝访问下载目录之外的路径")
    return cand_res


def resolve_safe_output_dir(
    root: Path,
    *,
    naming_template: str = "{platform}/{author}/{date}_{title}",
    platform: str = "通用站点",
    author: str = "Unknown",
    title: str = "omnidown_gallery",
    quality: str = "Gallery",
    date: str | None = None,
) -> Path:
    """Resolve a traversal-proof, unique directory inside root for gallery archives."""
    root_res = root.resolve()
    rendered = apply_naming_template(
        naming_template or "{platform}/{author}/{date}_{title}",
        platform=platform,
        author=author,
        title=title,
        quality=quality,
        date=date,
        ext="dir",
        allow_subdirs=True,
    )
    parts = [p for p in rendered.split("/") if p and p not in (".", "..")]
    if not parts:
        parts = ["omnidown_gallery.dir"]
    parts[-1] = Path(parts[-1]).stem or "omnidown_gallery"
    base_dir = _assert_inside_root(root_res, root_res.joinpath(*parts))
    base_dir.parent.mkdir(parents=True, exist_ok=True)
    if not base_dir.exists():
        return base_dir
    for n in range(2, 1000):
        alt = _assert_inside_root(root_res, base_dir.with_name(f"{base_dir.name}_{n}"))
        if not alt.exists():
            return alt
    return _assert_inside_root(root_res, base_dir.with_name(f"{base_dir.name}_{uuid.uuid4().hex[:6]}"))


def resolve_safe_output_path(
    root: Path,
    *,
    naming_template: str = "{platform}/{author}/{date}_{title}",
    platform: str = "通用站点",
    author: str = "Unknown",
    title: str = "omnidown_media",
    quality: str = "HD",
    ext: str = "mp4",
    date: str | None = None,
) -> Path:
    """Resolve a guaranteed-safe, traversal-proof, unique output path inside root."""
    root_res = root.resolve()
    rendered = apply_naming_template(
        naming_template or "{platform}/{author}/{date}_{title}",
        platform=platform,
        author=author,
        title=title,
        quality=quality,
        date=date,
        ext=ext,
        allow_subdirs=True,
    )
    parts = [p for p in rendered.split("/") if p and p not in (".", "..")]
    if not parts:
        parts = [f"omnidown_media.{ext}"]
    candidate = root_res.joinpath(*parts)
    candidate = _assert_inside_root(root_res, candidate)
    candidate.parent.mkdir(parents=True, exist_ok=True)
    # Deduplicate filename if an existing artifact occupies the exact path
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for n in range(2, 1000):
        alt = candidate.with_name(f"{stem}_{n}{suffix}")
        alt = _assert_inside_root(root_res, alt)
        if not alt.exists():
            return alt
    return _assert_inside_root(root_res, candidate.with_name(f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"))


def build_nfo_xml(
    *,
    title: str,
    author: str,
    platform: str,
    source_url: str,
    description: str = "",
    premiered: str = "",
    media_id: str = "",
    thumb_filename: str = "",
) -> str:
    """Generate Emby / Jellyfin / Kodi compatible .nfo XML metadata."""
    root = ET.Element("movie")
    ET.SubElement(root, "title").text = (title or "OmniDown Media").strip()
    if description and description.strip():
        ET.SubElement(root, "plot").text = description.strip()[:4000]
    ET.SubElement(root, "director").text = (author or "Unknown").strip()
    ET.SubElement(root, "studio").text = PLATFORM_LABELS.get(platform, platform)  # type: ignore[arg-type]
    prem = (premiered or datetime.now(timezone.utc).strftime("%Y-%m-%d")).strip()
    ET.SubElement(root, "premiered").text = prem
    if len(prem) >= 4 and prem[:4].isdigit():
        ET.SubElement(root, "year").text = prem[:4]
    if media_id:
        uid = ET.SubElement(root, "uniqueid", {"type": "omnidown", "default": "true"})
        uid.text = str(media_id).strip()
    ET.SubElement(root, "tag").text = PLATFORM_LABELS.get(platform, platform)  # type: ignore[arg-type]
    if author and author.strip():
        ET.SubElement(root, "tag").text = author.strip()
    if thumb_filename:
        ET.SubElement(root, "thumb").text = thumb_filename
    clean_src = storage._history_source(source_url)
    if clean_src and "xsec_token" not in clean_src.lower():
        ET.SubElement(root, "website").text = clean_src
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n' + ET.tostring(
        root, encoding="unicode"
    ) + "\n"


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    try:
        sub_paths = json.loads(row["subtitle_paths_json"] or "[]")
        if not isinstance(sub_paths, list):
            sub_paths = []
    except Exception:
        sub_paths = []
    nas_id = row["id"]
    completed = row["status"] == "completed" and bool(row["rel_path"])
    return {
        "id": nas_id,
        "task_id": row["task_id"],
        "platform": row["platform"],
        "platform_label": PLATFORM_LABELS.get(row["platform"], row["platform"]),  # type: ignore[arg-type]
        "source_url": row["source_url"],
        "title": row["title"],
        "author": row["author"],
        "quality": row["quality"],
        "mode": row["mode"],
        "status": row["status"],
        "progress_pct": int(row["progress_pct"] or 0),
        "stage": row["stage"] or "",
        "rel_path": row["rel_path"],
        "size_bytes": int(row["size_bytes"] or 0),
        "duration_seconds": row["duration_seconds"],
        "nfo_path": row["nfo_path"],
        "cover_path": row["cover_path"],
        "subtitle_paths": sub_paths,
        "danmaku_path": row["danmaku_path"],
        "error": row["error"],
        "stream_url": f"/api/v1/nas/files/{nas_id}" if completed else None,
        "cover_url": f"/api/v1/nas/files/{nas_id}/cover" if row["cover_path"] else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
    }


def _update_task(nas_id: str, **fields: Any) -> dict[str, Any] | None:
    if not fields:
        return get_nas_task(nas_id)
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [nas_id]
    with _db() as conn:
        conn.execute(f"UPDATE nas_downloads SET {cols} WHERE id = ?", vals)
        row = conn.execute("SELECT * FROM nas_downloads WHERE id = ?", (nas_id,)).fetchone()
    out = _row_to_dict(row) if row else None
    if out:
        publish_event("nas_update", out)
    return out


def get_nas_task(nas_id: str) -> dict[str, Any] | None:
    with _db() as conn:
        row = conn.execute("SELECT * FROM nas_downloads WHERE id = ?", (nas_id,)).fetchone()
    return _row_to_dict(row) if row else None


def list_nas_tasks(*, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    with _db() as conn:
        if status and status != "all":
            rows = conn.execute(
                "SELECT * FROM nas_downloads WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, max(1, min(limit, 500))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM nas_downloads ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 500))),
            ).fetchall()
    return [_row_to_dict(r) for r in rows]


def search_nas_library(*, q: str = "", platform: str = "", limit: int = 100) -> dict[str, Any]:
    with _db() as conn:
        clauses = ["status = 'completed'", "rel_path IS NOT NULL"]
        params: list[Any] = []
        if platform and platform != "all":
            clauses.append("platform = ?")
            params.append(platform)
        if q and q.strip():
            like = f"%{q.strip()}%"
            clauses.append("(title LIKE ? OR author LIKE ? OR rel_path LIKE ?)")
            params.extend([like, like, like])
        where = " AND ".join(clauses)
        total = conn.execute(f"SELECT COUNT(*) FROM nas_downloads WHERE {where}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM nas_downloads WHERE {where} ORDER BY completed_at DESC, created_at DESC LIMIT ?",
            [*params, max(1, min(limit, 500))],
        ).fetchall()
    dl_root = get_download_dir()
    items = []
    for r in rows:
        d = _row_to_dict(r)
        rel = d.get("rel_path")
        d["file_exists"] = bool(rel and (dl_root / rel).exists())
        items.append(d)
    return {"total": int(total), "download_dir_name": dl_root.name, "items": items}


class NasSaveRequest(BaseModel):
    token: str | None = Field(default=None, min_length=8)
    task_id: str | None = Field(default=None, max_length=64)
    url: str | None = Field(default=None, max_length=4096)
    mode: NasSaveMode = "direct"
    naming_template: str = Field(default="{platform}/{author}/{date}_{title}", max_length=200)
    subtitle_token: str | None = None
    secondary_subtitle_token: str | None = None
    start_time: str | float | None = None
    end_time: str | float | None = None
    remove_sponsor: bool = False
    sponsor_segments: list[SponsorSegment] = Field(default_factory=list)
    include_nfo: bool = True
    include_cover: bool = True
    include_subtitles: bool = True
    include_danmaku: bool = True
    use_aria2: bool = True
    anonymous: bool = False


def _atomic_copy_to_dest(src_path: str | Path, dest_path: Path) -> int:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part = dest_path.with_name(f".{dest_path.name}.{uuid.uuid4().hex[:6]}.omnidown.part")
    try:
        shutil.copy2(str(src_path), str(part))
        os.replace(str(part), str(dest_path))
        return dest_path.stat().st_size
    except Exception:
        part.unlink(missing_ok=True)
        raise


def _atomic_write_text(text: str, dest_path: Path) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part = dest_path.with_name(f".{dest_path.name}.{uuid.uuid4().hex[:6]}.omnidown.part")
    try:
        part.write_text(text, encoding="utf-8")
        os.replace(str(part), str(dest_path))
    except Exception:
        part.unlink(missing_ok=True)
        raise


def _ext_for_mode(mode: NasSaveMode, entry: proxy_mod.ProxyEntry | None) -> str:
    if mode in proxy_mod._AUDIO_FORMAT_META:
        return proxy_mod._AUDIO_FORMAT_META[mode][0].lstrip(".")
    if mode == "gif":
        return "gif"
    if mode in ("mux_mp4", "h264_mp4", "mute_mp4"):
        return "mp4"
    if entry:
        suf = Path(entry.filename).suffix.lstrip(".").lower()
        if suf in ("mp4", "webm", "mov", "mkv", "mp3", "m4a", "flac", "wav", "opus"):
            return suf
    return "mp4"


async def _execute_nas_task(nas_id: str, req: NasSaveRequest) -> None:
    dl_root = get_download_dir()
    try:
        async with _NAS_SEM:
            _update_task(nas_id, status="running", progress_pct=5, stage="准备解析与校验资源…")

            media = proxy_mod.store.get_task(req.task_id) if req.task_id else None
            entry = proxy_mod.store.get(req.token) if req.token else None
            chosen_token = req.token
            mode: NasSaveMode = req.mode

            if not entry and req.url:
                from app.extractors import dispatch_extract

                validate_public_url(req.url)
                plat = detect_platform(req.url)
                _update_task(nas_id, progress_pct=12, stage="正在服务端解析媒体链接…")
                media = await dispatch_extract(
                    req.url,
                    plat,
                    cookies={} if req.anonymous else None,
                    auto_uge_fallback=not req.anonymous,
                )
                if media.media_kind == "gallery" and not media.variants:
                    mode = "gallery"
                else:
                    picked_var = next((v for v in media.variants if not v.is_audio_only), None) or (
                        media.variants[0] if media.variants else None
                    )
                    if not picked_var:
                        raise MediaError("invalid_media", "未解析到可保存的媒体流")
                    chosen_token = proxy_mod._extract_token_from_url(picked_var.download_url)
                    if chosen_token:
                        entry = proxy_mod.store.get(chosen_token)
                _update_task(
                    nas_id,
                    task_id=media.task_id,
                    platform=media.platform,
                    source_url=storage._history_source(media.source_url),
                    title=media.title[:200],
                    author=media.author[:80],
                    duration_seconds=media.duration_seconds,
                )

            if mode == "gallery":
                if not media or not media.gallery:
                    raise MediaError("expired", "图集任务已过期或不存在，请重新解析")
                await _save_gallery_to_nas(nas_id, req, media, dl_root)
                return

            if not entry or not chosen_token:
                raise MediaError("expired", "下载链接令牌已过期，请重新解析后再存到 NAS")

            platform = (media.platform if media else entry.platform) or detect_platform(
                entry.source_page_url or entry.target_url
            )
            title = (media.title if media else entry.meta_title) or Path(entry.filename).stem
            author = (media.author if media else entry.meta_author) or "Unknown"
            source_url = (media.source_url if media else entry.source_page_url) or entry.target_url
            duration = (media.duration_seconds if media else entry.duration_seconds)
            quality = "HD"
            if media and media.variants:
                for v in media.variants:
                    if chosen_token in (v.download_url or ""):
                        quality = v.quality or "HD"
                        break

            out_ext = _ext_for_mode(mode, entry)
            dest_path = resolve_safe_output_path(
                dl_root,
                naming_template=req.naming_template,
                platform=PLATFORM_LABELS.get(platform, platform),  # type: ignore[arg-type]
                author=author,
                title=title,
                quality=quality,
                ext=out_ext,
            )

            st_sec = parse_time_to_seconds(req.start_time)
            ed_sec = parse_time_to_seconds(req.end_time)
            if st_sec is not None and ed_sec is not None and ed_sec <= st_sec:
                raise MediaError("invalid_media", "结束时间必须大于开始时间")

            needs_processing = (
                mode != "direct"
                or bool(entry.audio_url_for_mux)
                or entry.is_hls
                or entry.target_url.split("?")[0].lower().endswith(".m3u8")
                or st_sec is not None
                or ed_sec is not None
                or req.remove_sponsor
                or bool(req.subtitle_token)
                or bool(entry.chapters)
            )

            with tempfile.TemporaryDirectory(prefix="omnidown_nas_") as tmp_dir:
                prefetched_cover: str | None = None
                if not needs_processing:
                    _update_task(nas_id, progress_pct=25, stage="正在高速拉取原画媒体流到 NAS…")
                    local_file, _used_url = await proxy_mod._prefetch_with_fallback(
                        entry,
                        tmp_dir,
                        dest_path.name,
                        use_aria2=req.use_aria2,
                        is_hls=False,
                        timeout=300.0,
                    )
                    _update_task(nas_id, progress_pct=70, stage="校验下载媒体完整性…")
                    verify_mode = out_ext if out_ext in proxy_mod._AUDIO_FORMAT_META else ("gif" if out_ext == "gif" else "mux_mp4")
                    await verify_media_output(
                        local_file,
                        verify_mode,
                        require_audio=False,
                    )
                    final_src = local_file
                    if out_ext == "mp4":
                        ffmpeg_bin = resolve_ffmpeg()
                        if ffmpeg_bin:
                            _update_task(nas_id, progress_pct=80, stage="无损写入 MP4 元数据与内嵌封面…")
                            if req.include_cover and entry.cover_target_url:
                                prefetched_cover = await proxy_mod._fetch_cover_jpeg(
                                    entry.cover_target_url, entry.headers, tmp_dir
                                )
                            meta_file = write_ffmetadata_file(
                                tmp_dir,
                                title=title,
                                artist=author,
                                album="OmniDown",
                                comment=proxy_mod._safe_comment_url(source_url),
                                description=entry.meta_description,
                                chapters=entry.chapters,
                            )
                            tagged_mp4 = os.path.join(tmp_dir, f"tagged_{dest_path.name}")
                            remuxed = await asyncio.to_thread(
                                remux_mp4_with_metadata,
                                ffmpeg_bin,
                                local_file,
                                tagged_mp4,
                                meta_file,
                                cover_path=prefetched_cover,
                            )
                            if remuxed:
                                final_src = tagged_mp4
                    _update_task(nas_id, progress_pct=88, stage="原子写入 NAS 媒体库…")
                    size_bytes = _atomic_copy_to_dest(final_src, dest_path)
                else:
                    ffmpeg_bin = resolve_ffmpeg()
                    if not ffmpeg_bin:
                        raise MediaError("component", "服务端缺少 FFmpeg，无法合成/转码")
                    proc_mode = "mux_mp4" if mode == "direct" else mode
                    job_req = TranscodeJobCreateRequest(
                        token=chosen_token,
                        mode=proc_mode,  # type: ignore[arg-type]
                        filename=dest_path.name,
                        start_time=req.start_time,
                        end_time=req.end_time,
                        subtitle_token=req.subtitle_token if proc_mode.endswith("_mp4") else None,
                        secondary_subtitle_token=(
                            req.secondary_subtitle_token if proc_mode.endswith("_mp4") else None
                        ),
                        remove_sponsor=req.remove_sponsor,
                        sponsor_segments=req.sponsor_segments,
                        use_aria2=req.use_aria2,
                    )
                    inner_job = proxy_mod._TranscodeJob(job_id=f"nas_{nas_id}", filename=dest_path.name)

                    async def _mirror_progress():
                        last_pct = -1
                        last_stage = ""
                        while inner_job.status in ("queued", "running"):
                            if inner_job.progress_pct != last_pct or inner_job.stage != last_stage:
                                last_pct = inner_job.progress_pct
                                last_stage = inner_job.stage
                                mapped_pct = max(10, min(88, int(10 + last_pct * 0.78)))
                                _update_task(nas_id, progress_pct=mapped_pct, stage=last_stage)
                            await asyncio.sleep(0.35)

                    mirror = asyncio.create_task(_mirror_progress())
                    try:
                        await proxy_mod._process_job(
                            inner_job, entry, job_req, st_sec, ed_sec, ffmpeg_bin, tmp_dir
                        )
                    finally:
                        mirror.cancel()
                        await asyncio.gather(mirror, return_exceptions=True)

                    if inner_job.status != "completed" or not inner_job.out_path:
                        raise MediaError(
                            inner_job.error_code or "processing",
                            inner_job.error or "媒体合成失败",
                        )
                    _update_task(nas_id, progress_pct=90, stage="原子写入 NAS 媒体库…")
                    size_bytes = _atomic_copy_to_dest(inner_job.out_path, dest_path)

                # Sidecar 1: Cover poster (.jpg)
                cover_rel: str | None = None
                thumb_name = ""
                if req.include_cover and entry.cover_target_url:
                    cov_tmp = prefetched_cover or await proxy_mod._fetch_cover_jpeg(
                        entry.cover_target_url, entry.headers, tmp_dir
                    )
                    if cov_tmp:
                        cov_dest = _assert_inside_root(dl_root, dest_path.with_suffix(".jpg"))
                        _atomic_copy_to_dest(cov_tmp, cov_dest)
                        cover_rel = cov_dest.relative_to(dl_root.resolve()).as_posix()
                        thumb_name = cov_dest.name

                # Sidecar 2: External SRT subtitles (single or merged bilingual)
                sub_rels: list[str] = []
                if req.include_subtitles:
                    sub_tok = req.subtitle_token
                    if not sub_tok and media and media.subtitles:
                        sub_tok = media.subtitles[0].token
                    if sub_tok:
                        sub_entry = proxy_mod.store.get(sub_tok)
                        if sub_entry:
                            try:
                                srt_txt = await proxy_mod._fetch_subtitle_srt_text(sub_entry)
                                lang_tag = sanitize_filename(sub_entry.subtitle_lang or "sub", 16)
                                if req.secondary_subtitle_token:
                                    sec_entry = proxy_mod.store.get(req.secondary_subtitle_token)
                                    if sec_entry:
                                        sec_txt = await proxy_mod._fetch_subtitle_srt_text(sec_entry)
                                        srt_txt = merge_bilingual_srt(srt_txt, sec_txt)
                                        lang_tag = f"{lang_tag}_bilingual"
                                if srt_txt.strip():
                                    sub_dest = _assert_inside_root(
                                        dl_root, dest_path.with_name(f"{dest_path.stem}.{lang_tag}.srt")
                                    )
                                    _atomic_write_text(srt_txt, sub_dest)
                                    sub_rels.append(sub_dest.relative_to(dl_root.resolve()).as_posix())
                            except Exception:
                                pass

                # Sidecar 3: Bilibili native danmaku (.ass)
                danmaku_rel: str | None = None
                raw_cid = (media.raw_metadata.get("cid") if media else None) or entry.danmaku_cid
                if req.include_danmaku and raw_cid:
                    try:
                        cid = danmaku_mod.validate_cid(str(raw_cid))
                        raw_xml = await danmaku_mod.fetch_bilibili_danmaku_xml(cid)
                        dm_items = danmaku_mod.parse_bilibili_danmaku_xml(raw_xml)
                        if dm_items:
                            ass_text = danmaku_mod.danmaku_to_ass(dm_items, title=title)
                            dm_dest = _assert_inside_root(
                                dl_root, dest_path.with_name(f"{dest_path.stem}.danmaku.ass")
                            )
                            _atomic_write_text(ass_text, dm_dest)
                            danmaku_rel = dm_dest.relative_to(dl_root.resolve()).as_posix()
                    except Exception:
                        pass

                # Sidecar 4: Emby / Jellyfin compatible .nfo
                nfo_rel: str | None = None
                if req.include_nfo:
                    nfo_xml = build_nfo_xml(
                        title=title,
                        author=author,
                        platform=platform,
                        source_url=source_url,
                        description=entry.meta_description or "",
                        media_id=str((media.raw_metadata.get("id") if media else "") or ""),
                        thumb_filename=thumb_name,
                    )
                    nfo_dest = _assert_inside_root(dl_root, dest_path.with_suffix(".nfo"))
                    _atomic_write_text(nfo_xml, nfo_dest)
                    nfo_rel = nfo_dest.relative_to(dl_root.resolve()).as_posix()

            rel_path = dest_path.relative_to(dl_root.resolve()).as_posix()
            storage.mark_archived(
                platform=platform,
                source_url=source_url,
                title=title,
                author=author,
                media_id=str((media.raw_metadata.get("id") if media else "") or "") or None,
                output_key=f"nas:{mode}:{quality}",
            )
            _update_task(
                nas_id,
                status="completed",
                progress_pct=100,
                stage="已归档至 NAS 媒体库",
                rel_path=rel_path,
                size_bytes=size_bytes,
                duration_seconds=duration,
                nfo_path=nfo_rel,
                cover_path=cover_rel,
                subtitle_paths_json=json.dumps(sub_rels, ensure_ascii=False),
                danmaku_path=danmaku_rel,
                error=None,
                completed_at=time.time(),
            )
            size_mb = round(size_bytes / (1024 * 1024), 2)
            await notify_mod.dispatch_notification(
                "OmniDown NAS 归档完成",
                f"[{PLATFORM_LABELS.get(platform, platform)}] {author} - {title}\n保存路径：{rel_path} ({size_mb} MB)",
                event="nas_completed",
                extra={"id": nas_id, "rel_path": rel_path, "size_bytes": size_bytes},
            )
    except asyncio.CancelledError:
        _update_task(nas_id, status="cancelled", stage="已取消", error="任务已取消")
        raise
    except Exception as exc:
        err_msg = redact_error(str(exc)) or "NAS 离线保存失败"
        _update_task(nas_id, status="failed", stage="保存失败", error=err_msg)
        await notify_mod.dispatch_notification(
            "OmniDown NAS 归档失败",
            f"任务失败：{err_msg}",
            event="nas_failed",
            extra={"id": nas_id},
        )
    finally:
        _NAS_WORKERS.pop(nas_id, None)


async def _save_gallery_to_nas(nas_id: str, req: NasSaveRequest, media, dl_root: Path) -> None:
    _update_task(nas_id, progress_pct=20, stage=f"正在下载图集（共 {len(media.gallery)} 项）…")
    gallery_dir = resolve_safe_output_dir(
        dl_root,
        naming_template=req.naming_template,
        platform=PLATFORM_LABELS.get(media.platform, media.platform),  # type: ignore[arg-type]
        author=media.author,
        title=media.title,
        quality="Gallery",
    )
    gallery_dir.mkdir(parents=True, exist_ok=True)
    total_size = 0
    saved_first_img: Path | None = None
    saved_rels: list[str] = []
    dl_root_res = dl_root.resolve()
    total_items = len(media.gallery)

    for idx, img in enumerate(media.gallery, start=1):
        tok = proxy_mod._extract_token_from_url(img.download_url)
        if not tok:
            continue
        entry = proxy_mod.store.get(tok)
        if not entry:
            continue
        reachable = await proxy_mod._resolve_reachable_url(entry)
        with tempfile.TemporaryDirectory(prefix="omnidown_nas_gal_") as tdir:
            fetched = await http_prefetch_file(
                reachable, os.path.join(tdir, f"{idx:02d}.bin"), headers=entry.headers, timeout=60.0
            )
            raw = Path(fetched).read_bytes()
            ext = proxy_mod._gallery_ext(entry.content_type, raw, False) or ".jpg"
            img_dest = _assert_inside_root(gallery_dir, gallery_dir / f"{idx:02d}{ext}")
            total_size += _atomic_copy_to_dest(fetched, img_dest)
            saved_rels.append(img_dest.relative_to(dl_root_res).as_posix())
            if saved_first_img is None:
                saved_first_img = img_dest
        if img.live_video_url:
            ltok = proxy_mod._extract_token_from_url(img.live_video_url)
            lentry = proxy_mod.store.get(ltok) if ltok else None
            if lentry:
                lreach = await proxy_mod._resolve_reachable_url(lentry)
                with tempfile.TemporaryDirectory(prefix="omnidown_nas_live_") as tdir:
                    lfetched = await http_prefetch_file(
                        lreach, os.path.join(tdir, f"{idx:02d}_live.mp4"), headers=lentry.headers, timeout=90.0
                    )
                    ldest = _assert_inside_root(gallery_dir, gallery_dir / f"{idx:02d}_live.mp4")
                    total_size += _atomic_copy_to_dest(lfetched, ldest)
                    saved_rels.append(ldest.relative_to(dl_root_res).as_posix())
        _update_task(nas_id, progress_pct=min(90, 20 + int((idx / max(1, total_items)) * 70)))

    if total_size <= 0 or saved_first_img is None:
        raise MediaError("invalid_media", "图集没有可保存的有效图片")

    nfo_rel: str | None = None
    if req.include_nfo:
        nfo_xml = build_nfo_xml(
            title=media.title,
            author=media.author,
            platform=media.platform,
            source_url=media.source_url,
            thumb_filename=saved_first_img.name,
        )
        nfo_dest = _assert_inside_root(gallery_dir, gallery_dir / "gallery.nfo")
        _atomic_write_text(nfo_xml, nfo_dest)
        nfo_rel = nfo_dest.relative_to(dl_root_res).as_posix()

    rel_path = saved_first_img.relative_to(dl_root_res).as_posix()
    storage.mark_archived(
        platform=media.platform,
        source_url=media.source_url,
        title=media.title,
        author=media.author,
        output_key="nas:gallery",
    )
    _update_task(
        nas_id,
        status="completed",
        progress_pct=100,
        stage=f"图集已归档（{total_items} 项）",
        rel_path=rel_path,
        size_bytes=total_size,
        nfo_path=nfo_rel,
        cover_path=rel_path,
        extra_paths_json=json.dumps(saved_rels, ensure_ascii=False),
        completed_at=time.time(),
    )
    await notify_mod.dispatch_notification(
        "OmniDown NAS 图集归档完成",
        f"[{PLATFORM_LABELS.get(media.platform, media.platform)}] {media.author} - {media.title}（{total_items} 项）",
        event="nas_completed",
        extra={"id": nas_id, "rel_path": rel_path},
    )


def enqueue_nas_save(req: NasSaveRequest) -> dict[str, Any]:
    if not req.token and not req.url and not (req.mode == "gallery" and req.task_id):
        raise ValueError("请提供下载令牌 token 或有效媒体链接 url")
    if req.url:
        validate_public_url(req.url)

    entry = proxy_mod.store.get(req.token) if req.token else None
    media = proxy_mod.store.get_task(req.task_id) if req.task_id else None

    platform = (
        (media.platform if media else None)
        or (entry.platform if entry else None)
        or (detect_platform(req.url) if req.url else "universal")
    )
    title = (
        (media.title if media else None)
        or (entry.meta_title if entry else None)
        or (Path(entry.filename).stem if entry else None)
        or "NAS 离线任务"
    )
    author = (media.author if media else None) or (entry.meta_author if entry else None) or "Unknown"
    raw_source = (
        (media.source_url if media else None)
        or (entry.source_page_url if entry else None)
        or req.url
        or (entry.target_url if entry else "")
    )
    clean_source = storage._history_source(raw_source)
    nas_id = uuid.uuid4().hex[:24]
    now = time.time()

    # Never persist Xiaohongshu private xsec_token in request_json
    persisted_req = req.model_dump()
    if persisted_req.get("url"):
        persisted_req["url"] = storage._history_source(persisted_req["url"])

    with _db() as conn:
        conn.execute(
            """
            INSERT INTO nas_downloads (
                id, task_id, platform, source_url, title, author, quality, mode,
                status, progress_pct, stage, request_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, '排队等待 NAS 离线下载…', ?, ?, ?)
            """,
            (
                nas_id,
                req.task_id,
                platform,
                clean_source,
                title[:200],
                author[:80],
                "HD",
                req.mode,
                json.dumps(persisted_req, ensure_ascii=False),
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM nas_downloads WHERE id = ?", (nas_id,)).fetchone()

    record = _row_to_dict(row)
    publish_event("nas_update", record)
    _NAS_WORKERS[nas_id] = asyncio.create_task(_execute_nas_task(nas_id, req))
    return record


def recover_orphaned_nas_tasks() -> int:
    """Mark leftover queued/running NAS rows from a prior process crash/restart as failed so users can retry."""
    active_ids = {nid for nid, task in _NAS_WORKERS.items() if not task.done()}
    now = time.time()
    recovered = 0
    with _db() as conn:
        rows = conn.execute(
            "SELECT id FROM nas_downloads WHERE status IN ('queued', 'running')"
        ).fetchall()
        for row in rows:
            nid = row["id"]
            if nid in active_ids:
                continue
            conn.execute(
                """
                UPDATE nas_downloads
                SET status = 'failed', stage = '服务重启中断', error = '服务重启导致任务中断，可点击重试', updated_at = ?
                WHERE id = ?
                """,
                (now, nid),
            )
            recovered += 1
    return recovered


@asynccontextmanager
async def _nas_lifespan(_app):
    recover_orphaned_nas_tasks()
    try:
        yield
    finally:
        workers = list(_NAS_WORKERS.values())
        _NAS_WORKERS.clear()
        for task in workers:
            if not task.done():
                task.cancel()
        if workers:
            with suppress(Exception):
                await asyncio.gather(*workers, return_exceptions=True)


def _authorize(request: Request, response: Response) -> None:
    if not any(m.cls is OmniDownSecurityMiddleware for m in request.app.user_middleware):
        raise HTTPException(403, "未启用安全中间件")
    if not is_auth_required() and not is_loopback_request(request):
        raise HTTPException(403, "远程访问 NAS 离线下载与媒体库需先设置服务访问密钥")
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/api/v1/nas",
    tags=["nas"],
    lifespan=_nas_lifespan,
    dependencies=[Depends(_authorize)],
)


@router.post("/save")
async def save_to_nas(req: NasSaveRequest) -> dict[str, Any]:
    try:
        return enqueue_nas_save(req)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/tasks")
async def get_nas_tasks(
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    items = list_nas_tasks(status=status, limit=limit)
    return {"count": len(items), "items": items}


@router.get("/tasks/{nas_id}")
async def get_nas_task_detail(nas_id: str) -> dict[str, Any]:
    if not _ID_RE.fullmatch(nas_id):
        raise HTTPException(400, "无效的任务编号")
    item = get_nas_task(nas_id)
    if not item:
        raise HTTPException(404, "找不到该 NAS 任务")
    return item


@router.post("/tasks/{nas_id}/retry")
async def retry_nas_task(nas_id: str) -> dict[str, Any]:
    if not _ID_RE.fullmatch(nas_id):
        raise HTTPException(400, "无效的任务编号")
    with _db() as conn:
        row = conn.execute("SELECT * FROM nas_downloads WHERE id = ?", (nas_id,)).fetchone()
    if not row:
        raise HTTPException(404, "找不到该 NAS 任务")
    if nas_id in _NAS_WORKERS and not _NAS_WORKERS[nas_id].done():
        raise HTTPException(409, "该任务仍在运行中")
    try:
        saved_req = NasSaveRequest(**json.loads(row["request_json"] or "{}"))
    except Exception as exc:
        raise HTTPException(400, "无法重建原任务参数") from exc
    if not saved_req.url and not (saved_req.token and proxy_mod.store.get(saved_req.token)):
        saved_req.url = row["source_url"]
    _update_task(nas_id, status="queued", progress_pct=0, stage="重新排队中…", error=None)
    _NAS_WORKERS[nas_id] = asyncio.create_task(_execute_nas_task(nas_id, saved_req))
    return get_nas_task(nas_id) or {}


@router.delete("/tasks/{nas_id}")
async def delete_nas_task(
    nas_id: str,
    delete_files: bool = Query(default=False),
) -> dict[str, Any]:
    if not _ID_RE.fullmatch(nas_id):
        raise HTTPException(400, "无效的任务编号")
    worker = _NAS_WORKERS.pop(nas_id, None)
    if worker and not worker.done():
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    with _db() as conn:
        row = conn.execute("SELECT * FROM nas_downloads WHERE id = ?", (nas_id,)).fetchone()
        if not row:
            raise HTTPException(404, "找不到该 NAS 任务")
        conn.execute("DELETE FROM nas_downloads WHERE id = ?", (nas_id,))

    removed_files = 0
    if delete_files:
        dl_root = get_download_dir()
        rel_candidates: list[str] = []
        for col in ("rel_path", "nfo_path", "cover_path", "danmaku_path"):
            if row[col]:
                rel_candidates.append(str(row[col]))
        for json_col in ("subtitle_paths_json", "extra_paths_json"):
            try:
                raw_json = row[json_col] if json_col in row.keys() else "[]"
                for sp in json.loads(raw_json or "[]"):
                    if isinstance(sp, str) and sp:
                        rel_candidates.append(sp)
            except Exception:
                pass
        seen_rels: set[str] = set()
        touched_parents: set[Path] = set()
        for rel in rel_candidates:
            if rel in seen_rels:
                continue
            seen_rels.add(rel)
            try:
                target = _assert_inside_root(dl_root, dl_root / rel)
                if target.is_file():
                    touched_parents.add(target.parent)
                    target.unlink()
                    removed_files += 1
            except (ValueError, OSError):
                continue
        if row["mode"] == "gallery":
            dl_root_res = dl_root.resolve()
            for parent in sorted(touched_parents, key=lambda p: len(p.parts), reverse=True):
                try:
                    if parent.is_relative_to(dl_root_res) and parent != dl_root_res:
                        parent.rmdir()
                except OSError:
                    pass
    publish_event("nas_deleted", {"id": nas_id})
    return {"ok": True, "id": nas_id, "removed_files": removed_files}


@router.get("/library")
async def get_nas_library(
    q: str = Query(default="", max_length=120),
    platform: str = Query(default="", max_length=32),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    return search_nas_library(q=q, platform=platform, limit=limit)


@router.get("/files/{nas_id}")
async def serve_nas_file(
    nas_id: str,
    download: bool = Query(default=False),
) -> FileResponse:
    if not _ID_RE.fullmatch(nas_id):
        raise HTTPException(400, "无效的文件编号")
    item = get_nas_task(nas_id)
    if not item or not item.get("rel_path"):
        raise HTTPException(404, "媒体文件不存在")
    dl_root = get_download_dir()
    try:
        target = _assert_inside_root(dl_root, dl_root / item["rel_path"])
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not target.is_file():
        raise HTTPException(404, "媒体文件已从磁盘移除")
    headers = {}
    if download:
        headers["Content-Disposition"] = proxy_mod._content_disposition(target.name)
    return FileResponse(path=str(target), headers=headers)


@router.get("/files/{nas_id}/cover")
async def serve_nas_cover(nas_id: str) -> FileResponse:
    if not _ID_RE.fullmatch(nas_id):
        raise HTTPException(400, "无效的封面编号")
    item = get_nas_task(nas_id)
    if not item or not item.get("cover_path"):
        raise HTTPException(404, "封面不存在")
    dl_root = get_download_dir()
    try:
        target = _assert_inside_root(dl_root, dl_root / item["cover_path"])
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not target.is_file():
        raise HTTPException(404, "封面文件已移除")
    return FileResponse(path=str(target), media_type="image/jpeg")

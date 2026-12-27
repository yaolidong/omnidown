from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import yt_dlp

from app.cookies import get_cookie, write_netscape_cookie_tempfile
from app.models import ExtractedMedia, MediaVariant, PlatformType
from app.proxy import register_proxy_token, register_task_media
from app.sanitizer import PLATFORM_LABELS, sanitize_filename, validate_public_url


def _format_label(fmt: dict[str, Any], *, needs_mux: bool = False) -> str:
    height = fmt.get("height")
    ext = (fmt.get("ext") or "mp4").upper()
    vcodec = fmt.get("vcodec") or ""
    acodec = fmt.get("acodec") or ""
    if vcodec == "none" and acodec != "none":
        abr = int(fmt["abr"]) if fmt.get("abr") else None
        return f"纯音频 {ext}" + (f" ({abr}kbps)" if abr else "")
    q = f"{height}p" if height else (fmt.get("format_note") or "HD")
    suffix = " (音视频合并)" if needs_mux else ""
    return f"{q} {ext}{suffix}"


def _build_variants_from_info(
    info: dict[str, Any],
    *,
    safe_base: str,
    default_headers: dict[str, str],
) -> tuple[list[MediaVariant], str | None]:
    formats = info.get("formats") or []
    variants: list[MediaVariant] = []
    audio_extract_url: str | None = None

    # Find best audio-only stream for muxing DASH video-only streams
    audio_only = [
        f
        for f in formats
        if f.get("url")
        and f.get("vcodec") == "none"
        and (
            f.get("acodec") not in (None, "none")
            or "audio" in str(f.get("format_id") or "").lower()
        )
        and str(f.get("url")).startswith("http")
    ]
    audio_only.sort(key=lambda f: (f.get("abr") or 0, f.get("tbr") or 0), reverse=True)
    best_audio = audio_only[0] if audio_only else None

    # Progressive streams (video + audio together).
    # Note: yt-dlp sets vcodec/acodec to None on some combined HTTP MP4 streams (e.g. X/Twitter http-*).
    prog = [
        f
        for f in formats
        if f.get("url")
        and str(f.get("url")).startswith("http")
        and f.get("vcodec") != "none"
        and f.get("acodec") != "none"
        and "audio" not in str(f.get("format_id") or "").lower()
        and (
            (f.get("vcodec") is not None and f.get("acodec") is not None)
            or (
                str(f.get("protocol") or "").startswith("http")
                and (f.get("ext") or "").lower() in ("mp4", "webm", "mov")
                and not (f.get("url") or "").split("?")[0].endswith(".m3u8")
            )
        )
    ]
    prog.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)

    seen_heights: set[int | str] = set()
    for f in prog:
        ext = (f.get("ext") or "mp4").lower()
        key = (f.get("height") or 0, ext)
        if key in seen_heights and len(variants) >= 4:
            continue
        seen_heights.add(key)
        hdrs = dict(default_headers)
        if isinstance(f.get("http_headers"), dict):
            hdrs.update(f["http_headers"])
        furl = str(f["url"])
        is_hls = ".m3u8" in furl or (f.get("protocol") or "").startswith("m3u8")
        out_ext = "mp4" if is_hls else ext
        q = f"{f['height']}p" if f.get("height") else (f.get("format_note") or "HD")
        tok = register_proxy_token(
            furl,
            headers=hdrs,
            filename=f"{safe_base}_{q}.{out_ext}",
            content_type="video/mp4" if out_ext == "mp4" else f"video/{out_ext}",
            is_hls=is_hls,
        )
        variants.append(
            MediaVariant(
                id=str(f.get("format_id") or f"v_{len(variants)}"),
                label=_format_label(f),
                format=out_ext,
                quality=q,
                width=f.get("width"),
                height=f.get("height"),
                filesize=f.get("filesize") or f.get("filesize_approx"),
                bitrate=int(f["tbr"]) if f.get("tbr") else None,
                download_url=f"/api/v1/stream?token={tok}",
            )
        )
        if audio_extract_url is None:
            audio_extract_url = f"/api/v1/audio?token={tok}"
        if len(variants) >= 6:
            break

    # Best video-only stream if higher resolution than progressive options
    video_only = [
        f
        for f in formats
        if f.get("url")
        and f.get("vcodec") not in (None, "none")
        and f.get("acodec") in (None, "none")
        and str(f.get("url")).startswith("http")
    ]
    video_only.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
    max_prog_h = max((v.height or 0 for v in variants), default=0)
    if video_only and best_audio and (video_only[0].get("height") or 0) > max_prog_h:
        vf = video_only[0]
        hdrs = dict(default_headers)
        if isinstance(vf.get("http_headers"), dict):
            hdrs.update(vf["http_headers"])
        q = f"{vf['height']}p" if vf.get("height") else "HD"
        tok = register_proxy_token(
            str(vf["url"]),
            headers=hdrs,
            filename=f"{safe_base}_{q}.mp4",
            content_type="video/mp4",
            audio_url_for_mux=str(best_audio["url"]),
            is_hls=".m3u8" in str(vf["url"]),
        )
        variants.insert(
            0,
            MediaVariant(
                id=f"mux_{vf.get('format_id', 'best')}",
                label=_format_label(vf, needs_mux=True),
                format="mp4",
                quality=q,
                width=vf.get("width"),
                height=vf.get("height"),
                filesize=(vf.get("filesize") or vf.get("filesize_approx") or 0)
                + (best_audio.get("filesize") or best_audio.get("filesize_approx") or 0)
                or None,
                bitrate=int(vf["tbr"]) if vf.get("tbr") else None,
                download_url=f"/api/v1/stream?token={tok}",
            ),
        )

    # Fallback direct top-level url
    if not variants and info.get("url") and str(info["url"]).startswith("http"):
        hdrs = dict(default_headers)
        if isinstance(info.get("http_headers"), dict):
            hdrs.update(info["http_headers"])
        furl = str(info["url"])
        is_hls = ".m3u8" in furl
        ext = "mp4" if is_hls else (info.get("ext") or "mp4")
        tok = register_proxy_token(
            furl,
            headers=hdrs,
            filename=f"{safe_base}.{ext}",
            content_type=f"video/{ext}",
            is_hls=is_hls,
        )
        variants.append(
            MediaVariant(
                id="best_direct",
                label=f"{info.get('height') or 'HD'} {ext.upper()}",
                format=ext,
                quality=f"{info['height']}p" if info.get("height") else "HD",
                width=info.get("width"),
                height=info.get("height"),
                download_url=f"/api/v1/stream?token={tok}",
            )
        )
        audio_extract_url = f"/api/v1/audio?token={tok}"

    # Add best standalone audio stream if available
    if best_audio:
        ahdrs = dict(default_headers)
        if isinstance(best_audio.get("http_headers"), dict):
            ahdrs.update(best_audio["http_headers"])
        aext = (best_audio.get("ext") or "m4a").lower()
        atok = register_proxy_token(
            str(best_audio["url"]),
            headers=ahdrs,
            filename=f"{safe_base}.{aext}",
            content_type=f"audio/{aext}",
        )
        variants.append(
            MediaVariant(
                id=f"audio_{best_audio.get('format_id', 'best')}",
                label=_format_label(best_audio),
                format=aext,
                quality="Audio",
                is_audio_only=True,
                filesize=best_audio.get("filesize") or best_audio.get("filesize_approx"),
                bitrate=int(best_audio["abr"]) if best_audio.get("abr") else None,
                download_url=f"/api/v1/stream?token={atok}",
            )
        )
        if audio_extract_url is None:
            audio_extract_url = f"/api/v1/audio?token={atok}"

    return variants, audio_extract_url


def _extract_sync(url: str, cookie_file: str | None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "geo_bypass": True,
        "skip_download": True,
        "socket_timeout": 20,
        "extractor_args": {},
    }
    if cookie_file:
        opts["cookiefile"] = cookie_file
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("yt-dlp returned empty info")
        if info.get("_type") == "playlist" and info.get("entries"):
            info = next((e for e in info["entries"] if e), info)
        return info


async def extract_with_ytdlp(
    url: str,
    *,
    platform: PlatformType = "universal",
    cookies: dict[str, str] | None = None,
) -> ExtractedMedia:
    validate_public_url(url)
    cookie_header = get_cookie(platform, cookies) or get_cookie("universal", cookies)
    cookie_file: str | None = None
    try:
        if cookie_header:
            host = urlparse(url).hostname or "example.com"
            parts = host.split(".")
            domain = ".".join(parts[-2:]) if len(parts) >= 2 else host
            cookie_file = write_netscape_cookie_tempfile(cookie_header, domain)

        info = await asyncio.to_thread(_extract_sync, url, cookie_file)
    finally:
        if cookie_file and os.path.exists(cookie_file):
            try:
                os.unlink(cookie_file)
            except OSError:
                pass

    task_id = uuid.uuid4().hex[:16]
    title = (info.get("title") or "").strip() or f"Media_{info.get('id', task_id)}"
    author = (info.get("uploader") or info.get("creator") or info.get("channel") or "Unknown").strip()
    author_handle = info.get("uploader_id")
    safe_base = sanitize_filename(f"{author}_{title[:40]}")
    default_headers = dict(info.get("http_headers") or {})

    cover_url = None
    thumb = info.get("thumbnail")
    if thumb and str(thumb).startswith("http"):
        ctok = register_proxy_token(
            str(thumb), headers=default_headers, filename=f"{safe_base}_cover.jpg", content_type="image/jpeg"
        )
        cover_url = f"/api/v1/thumb?token={ctok}"

    variants, audio_extract_url = _build_variants_from_info(
        info, safe_base=safe_base, default_headers=default_headers
    )
    if not variants:
        raise RuntimeError("No downloadable media formats found")

    media_kind = "audio" if all(v.is_audio_only for v in variants) else "video"
    resolved_url = info.get("webpage_url") or url
    media = ExtractedMedia(
        task_id=task_id,
        platform=platform,
        platform_label=PLATFORM_LABELS.get(platform, info.get("extractor_key") or "通用站点"),
        source_url=url,
        resolved_url=resolved_url,
        title=title,
        author=author,
        author_handle=str(author_handle) if author_handle else None,
        cover_url=cover_url,
        duration_seconds=float(info["duration"]) if info.get("duration") else None,
        media_kind=media_kind,
        variants=variants,
        gallery=[],
        audio_extract_url=audio_extract_url,
        zip_download_url=None,
        extractor_engine=f"ytdlp:{info.get('extractor_key', 'generic')}",
        created_at=datetime.now(timezone.utc).isoformat(),
        raw_metadata={
            "id": info.get("id"),
            "extractor": info.get("extractor_key"),
            "view_count": info.get("view_count"),
            "like_count": info.get("like_count"),
            "upload_date": info.get("upload_date"),
        },
    )
    register_task_media(media)
    return media

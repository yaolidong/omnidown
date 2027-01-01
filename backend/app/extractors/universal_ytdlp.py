from __future__ import annotations

import asyncio
import os
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlparse

import yt_dlp

from app.binaries import resolve_deno
from app.cookies import cookie_domains_for, get_cookie, write_netscape_cookie_tempfile
from app.danmaku import extract_bilibili_cid
from app.extractors.member_identity import member_id
from app.models import ChapterItem, ExtractedMedia, MediaVariant, PlatformType, SubtitleTrack
from app.proxy import _extract_token_from_url, register_proxy_token, register_task_media
from app.sanitizer import PLATFORM_LABELS, get_explicit_proxy, sanitize_filename, validate_public_url
from app.storage import is_archived

_LANG_LABELS: dict[str, str] = {
    "zh-hans": "简体中文",
    "zh-cn": "简体中文",
    "zh-hant": "繁體中文",
    "zh-tw": "繁體中文",
    "zh-hk": "繁體中文",
    "zh": "中文",
    "en": "English",
    "en-us": "English",
    "ja": "日本語",
    "ko": "한국어",
}
_PREFERRED_LANGS = ("zh-Hans", "zh-CN", "zh", "zh-Hant", "zh-TW", "en", "en-US", "ja", "ko")


def _codec_family(vcodec: Any) -> str:
    raw = str(vcodec or "").strip()
    low = raw.lower()
    if not raw or low == "none":
        return ""
    if "av01" in low or low == "av1" or low.startswith("av1."):
        return "AV1"
    if "avc" in low or "h264" in low or low.startswith("h.264"):
        return "H.264"
    if "hev" in low or "h265" in low or "hvc" in low or low.startswith("h.265"):
        return "HEVC"
    return raw


def _format_label(fmt: dict[str, Any], *, needs_mux: bool = False, clip_prefix: str = "") -> str:
    height = fmt.get("height")
    ext = (fmt.get("ext") or "mp4").upper()
    vcodec = fmt.get("vcodec") or ""
    acodec = fmt.get("acodec") or ""
    if vcodec == "none" and (acodec != "none" or "audio" in str(fmt.get("format_id") or "").lower()):
        abr = int(fmt["abr"]) if fmt.get("abr") else None
        return f"{clip_prefix}纯音频 {ext}" + (f" ({abr}kbps)" if abr else "")
    q = f"{height}p" if height else (fmt.get("format_note") or "HD")
    family = _codec_family(vcodec)
    codec = f" {family}" if family else ""
    suffix = " (音视频合并)" if needs_mux else ""
    return f"{clip_prefix}{q}{codec} {ext}{suffix}"


def _build_subtitles_from_info(
    info: dict[str, Any],
    *,
    safe_base: str,
    default_headers: dict[str, str],
    meta_title: str | None = None,
    meta_author: str | None = None,
    source_page_url: str | None = None,
) -> list[SubtitleTrack]:
    tracks: list[SubtitleTrack] = []
    manual_subs = info.get("subtitles") or {}
    auto_subs = info.get("automatic_captions") or {}

    def _pick_sub_entry(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
        for ext_pref in ("srt", "vtt", "ttml", "json3"):
            for e in entries:
                if isinstance(e, dict) and (e.get("ext") or "").lower() == ext_pref and str(e.get("url") or "").startswith("http"):
                    return e
        for e in entries:
            if isinstance(e, dict) and str(e.get("url") or "").startswith("http"):
                return e
        return None

    ordered_langs: list[tuple[str, list[dict[str, Any]], bool]] = []
    seen_lang: set[str] = set()

    # Manual subtitles first (preferred languages, then remaining)
    for pref in _PREFERRED_LANGS:
        for k, val in manual_subs.items():
            if k.lower() == pref.lower() and k.lower() not in seen_lang and isinstance(val, list):
                seen_lang.add(k.lower())
                ordered_langs.append((k, val, False))
    for k, val in manual_subs.items():
        if k.lower() not in seen_lang and k.lower() not in ("live_chat", "danmaku") and isinstance(val, list):
            seen_lang.add(k.lower())
            ordered_langs.append((k, val, False))

    # Automatic captions for preferred languages if manual tracks < 4
    if len(ordered_langs) < 4:
        for pref in _PREFERRED_LANGS:
            for k, val in auto_subs.items():
                if k.lower() == pref.lower() and k.lower() not in seen_lang and isinstance(val, list):
                    seen_lang.add(k.lower())
                    ordered_langs.append((k, val, True))

    for lang_code, raw_list, is_auto in ordered_langs[:6]:
        picked = _pick_sub_entry(raw_list)
        if not picked:
            continue
        tok = register_proxy_token(
            str(picked["url"]),
            headers=default_headers,
            filename=f"{safe_base}.{lang_code}.srt",
            content_type="application/x-subrip",
            meta_title=meta_title,
            meta_author=meta_author,
            source_page_url=source_page_url,
            subtitle_lang=lang_code,
        )
        human = _LANG_LABELS.get(lang_code.lower(), picked.get("name") or lang_code)
        label = f"{human}{' (自动)' if is_auto else ''} .SRT"
        tracks.append(
            SubtitleTrack(
                lang=lang_code,
                label=label,
                ext="srt",
                is_auto=is_auto,
                token=tok,
                download_url=f"/api/v1/subtitle?token={tok}&format=srt",
            )
        )
    return tracks


def _build_variants_from_info(
    info: dict[str, Any],
    *,
    safe_base: str,
    default_headers: dict[str, str],
    meta_title: str | None = None,
    meta_author: str | None = None,
    cover_target_url: str | None = None,
    duration_seconds: float | None = None,
    clip_prefix: str = "",
    chapters: list[dict[str, Any]] | None = None,
    meta_description: str | None = None,
    source_page_url: str | None = None,
    platform: str | None = None,
    danmaku_cid: str | None = None,
) -> tuple[list[MediaVariant], str | None]:
    formats = info.get("formats") or []
    variants: list[MediaVariant] = []
    audio_extract_url: str | None = None

    # Best audio-only stream for muxing DASH video-only streams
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

    seen_progressive: set[tuple[int, str]] = set()
    progressive_count = 0
    for f in prog:
        ext = (f.get("ext") or "mp4").lower()
        key = (int(f.get("height") or 0), _codec_family(f.get("vcodec")))
        if key in seen_progressive:
            continue
        seen_progressive.add(key)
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
            meta_title=meta_title,
            meta_author=meta_author,
            cover_target_url=cover_target_url,
            duration_seconds=duration_seconds,
            platform=platform,
            source_page_url=source_page_url,
            chapters=chapters,
            meta_description=meta_description,
            danmaku_cid=danmaku_cid,
        )
        variants.append(
            MediaVariant(
                id=f"{clip_prefix}{f.get('format_id') or len(variants)}",
                label=_format_label(f, clip_prefix=clip_prefix),
                format=out_ext,
                quality=q,
                width=f.get("width"),
                height=f.get("height"),
                filesize=f.get("filesize") or f.get("filesize_approx"),
                bitrate=int(f["tbr"]) if f.get("tbr") else None,
                vcodec=str(f["vcodec"]) if f.get("vcodec") else None,
                download_url=f"/api/v1/stream?token={tok}",
            )
        )
        if audio_extract_url is None:
            audio_extract_url = f"/api/v1/audio?token={tok}"
        progressive_count += 1
        if progressive_count >= 16:
            break

    # Offer one muxable option per height and codec. A progressive stream at the
    # same height does not hide a stream that still needs its audio merged.
    video_only = [
        f
        for f in formats
        if f.get("url")
        and f.get("vcodec") not in (None, "none")
        and f.get("acodec") in (None, "none")
        and str(f.get("url")).startswith("http")
    ]
    video_only.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
    mux_heights: set[int] = set()
    seen_mux: set[tuple[int, str]] = set()
    for vf in video_only:
        if not best_audio:
            break
        height = vf.get("height") or 0
        key = (height, _codec_family(vf.get("vcodec")))
        if key in seen_mux:
            continue
        if height not in mux_heights and len(mux_heights) >= 16:
            continue
        seen_mux.add(key)
        mux_heights.add(height)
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
            meta_title=meta_title,
            meta_author=meta_author,
            cover_target_url=cover_target_url,
            duration_seconds=duration_seconds,
            platform=platform,
            source_page_url=source_page_url,
            chapters=chapters,
            meta_description=meta_description,
            danmaku_cid=danmaku_cid,
        )
        variants.append(
            MediaVariant(
                id=f"{clip_prefix}mux_{vf.get('format_id', 'best')}",
                label=_format_label(vf, needs_mux=True, clip_prefix=clip_prefix),
                format="mp4",
                quality=q,
                width=vf.get("width"),
                height=vf.get("height"),
                filesize=(vf.get("filesize") or vf.get("filesize_approx") or 0)
                + (best_audio.get("filesize") or best_audio.get("filesize_approx") or 0)
                or None,
                bitrate=int(vf["tbr"]) if vf.get("tbr") else None,
                vcodec=str(vf["vcodec"]) if vf.get("vcodec") else None,
                audio_id=member_id("audio", best_audio["url"], best_audio.get("format_id")),
                download_url=f"/api/v1/stream?token={tok}",
            ),
        )

    variants.sort(key=lambda v: (v.height or 0, v.format == "mp4", v.bitrate or 0), reverse=True)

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
            meta_title=meta_title,
            meta_author=meta_author,
            cover_target_url=cover_target_url,
            duration_seconds=duration_seconds,
            platform=platform,
            source_page_url=source_page_url,
            chapters=chapters,
            meta_description=meta_description,
            danmaku_cid=danmaku_cid,
        )
        variants.append(
            MediaVariant(
                id=f"{clip_prefix}best_direct",
                label=f"{clip_prefix}{info.get('height') or 'HD'} {ext.upper()}",
                format=ext,
                quality=f"{info['height']}p" if info.get("height") else "HD",
                width=info.get("width"),
                height=info.get("height"),
                vcodec=info.get("vcodec"),
                download_url=f"/api/v1/stream?token={tok}",
            )
        )
        audio_extract_url = f"/api/v1/audio?token={tok}"

    # Add best standalone audio stream if available
    if best_audio and not clip_prefix:
        ahdrs = dict(default_headers)
        if isinstance(best_audio.get("http_headers"), dict):
            ahdrs.update(best_audio["http_headers"])
        aext = (best_audio.get("ext") or "m4a").lower()
        atok = register_proxy_token(
            str(best_audio["url"]),
            headers=ahdrs,
            filename=f"{safe_base}.{aext}",
            content_type=f"audio/{aext}",
            meta_title=meta_title,
            meta_author=meta_author,
            cover_target_url=cover_target_url,
            duration_seconds=duration_seconds,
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
    deno_bin = resolve_deno()
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "geo_bypass": True,
        "skip_download": True,
        "socket_timeout": 20,
        "js_runtimes": {
            "deno": {"path": deno_bin} if deno_bin else {},
            "node": {},
        },
    }
    if cookie_file:
        opts["cookiefile"] = cookie_file
    proxy = get_explicit_proxy()
    if proxy:
        opts["proxy"] = proxy
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("yt-dlp returned empty info")
        return info


def _entry_member_ids(entries: list[dict[str, Any]]) -> list[str | None]:
    ids = [member_id("video", "", e.get("id")) for e in entries]
    # Some extractors repeat the parent id on every child.
    sources = []
    for entry in entries:
        source = entry.get("url") or next(
            (f["url"] for f in entry.get("formats") or [] if f.get("url") and f.get("vcodec") != "none"),
            entry.get("webpage_url"),
        )
        sources.append(member_id("video", source or ""))
    id_counts = Counter(ids)
    source_counts = Counter(sources)
    members = []
    for key, source in zip(ids, sources):
        if key and id_counts[key] == 1:
            members.append(key)
        else:
            members.append(source if source_counts[source] == 1 else None)
    return members


async def extract_with_ytdlp(
    url: str,
    *,
    platform: PlatformType = "universal",
    cookies: dict[str, str] | None = None,
) -> ExtractedMedia:
    validate_public_url(url)
    cookie_header = get_cookie(platform, cookies)
    cookie_file: str | None = None
    try:
        if cookie_header:
            cookie_file = write_netscape_cookie_tempfile(
                cookie_header, cookie_domains_for(platform, url)
            )

        raw_info = await asyncio.to_thread(_extract_sync, url, cookie_file)
    except Exception as exc:
        from app.extract_errors import classify_extract_error

        # Dedicated platform extractors classify once, after comparing raw failures.
        if platform in ("douyin", "xiaohongshu", "kuaishou"):
            raise
        error, hint = classify_extract_error(platform, str(exc), url)
        if hint:
            from app.extract_errors import ClassifiedExtractError

            raise ClassifiedExtractError(error, url) from exc
        raise
    finally:
        if cookie_file and os.path.exists(cookie_file):
            try:
                os.unlink(cookie_file)
            except OSError:
                pass

    entries: list[dict[str, Any]] = []
    members = []
    selected_clip = None
    if platform == "twitter_x":
        from app.extractors.twitter_x import parse_tweet_video_index

        selected_clip = parse_tweet_video_index(url)
    if raw_info.get("_type") in ("playlist", "multi_video") and raw_info.get("entries"):
        entries = [e for e in raw_info["entries"] if isinstance(e, dict)]
        if len(entries) > 1 or selected_clip:
            members = _entry_member_ids(entries)
        if selected_clip:
            raw_entries = raw_info["entries"]
            if selected_clip > len(raw_entries) or not isinstance(raw_entries[selected_clip - 1], dict):
                raise ValueError(f"X 视频 #{selected_clip} 不存在")
            position = sum(isinstance(e, dict) for e in raw_entries[:selected_clip - 1])
            members = [members[position]]
            entries = [raw_entries[selected_clip - 1]]
        info = entries[0] if entries else raw_info
    else:
        # yt-dlp already applies /video/N as the media position when noplaylist is set.
        info = raw_info

    task_id = uuid.uuid4().hex[:16]
    title = (raw_info.get("title") or info.get("title") or "").strip() or f"Media_{info.get('id', task_id)}"
    author = (
        info.get("uploader")
        or raw_info.get("uploader")
        or info.get("creator")
        or info.get("channel")
        or "Unknown"
    ).strip()
    author_handle = info.get("uploader_id") or raw_info.get("uploader_id")
    safe_base = sanitize_filename(f"{author}_{title[:40]}")
    default_headers = dict(info.get("http_headers") or {})
    duration_seconds = float(info["duration"]) if info.get("duration") else None

    cover_url = None
    thumb = info.get("thumbnail") or raw_info.get("thumbnail")
    raw_cover = str(thumb) if (thumb and str(thumb).startswith("http")) else None
    if raw_cover:
        ctok = register_proxy_token(
            raw_cover, headers=default_headers, filename=f"{safe_base}_cover.jpg", content_type="image/jpeg"
        )
        cover_url = f"/api/v1/thumb?token={ctok}"

    chapters: list[ChapterItem] = []
    for ch in info.get("chapters") or []:
        if isinstance(ch, dict) and ch.get("start_time") is not None and ch.get("end_time") is not None:
            try:
                chapters.append(
                    ChapterItem(
                        title=str(ch.get("title") or "章节"),
                        start_seconds=round(float(ch["start_time"]), 2),
                        end_seconds=round(float(ch["end_time"]), 2),
                    )
                )
            except (TypeError, ValueError):
                pass
    chapter_dicts = [ch.model_dump() for ch in chapters]
    meta_desc = str(info.get("description") or raw_info.get("description") or "").strip()[:1000] or None

    host = urlparse(url).hostname or ""
    is_bili_target = (
        platform == "bilibili" or host in {"bilibili.com", "b23.tv"} or host.endswith(".bilibili.com")
    )
    bili_cid = (
        extract_bilibili_cid(info) or extract_bilibili_cid(raw_info)
        if is_bili_target
        else None
    )

    multi_clip = len(entries) > 1
    variants, audio_extract_url = _build_variants_from_info(
        info,
        safe_base=safe_base,
        default_headers=default_headers,
        meta_title=title,
        meta_author=author,
        cover_target_url=raw_cover,
        duration_seconds=duration_seconds,
        clip_prefix="#1 " if multi_clip else "",
        chapters=chapter_dicts,
        meta_description=meta_desc,
        source_page_url=url,
        platform=platform,
        danmaku_cid=bili_cid,
    )

    # Only the extractor knows that these formats came from one video entry.
    if not multi_clip and not selected_clip and is_bili_target:
        videos = [v for v in variants if not v.is_audio_only]
        if len(videos) > 1:
            for variant in videos:
                variant.member_id = "main"

    # Preserve additional clips on multi-video tweets / posts (up to 4 clips)
    if multi_clip or selected_clip:
        if not members:
            members = _entry_member_ids([info])
        for variant in variants:
            variant.member_id = members[0]
        for clip_idx, extra_entry in enumerate(entries[1:4], start=2):
            extra_vars, _ = _build_variants_from_info(
                extra_entry,
                safe_base=f"{safe_base}_p{clip_idx}",
                default_headers=dict(extra_entry.get("http_headers") or default_headers),
                meta_title=f"{title} #{clip_idx}",
                meta_author=author,
                cover_target_url=raw_cover,
                duration_seconds=float(extra_entry["duration"]) if extra_entry.get("duration") else None,
                clip_prefix=f"#{clip_idx} ",
            )
            if extra_vars:
                extra_vars[0].member_id = members[clip_idx - 1]
                variants.append(extra_vars[0])

    if not variants:
        raise RuntimeError("No downloadable media formats found")

    subtitles = _build_subtitles_from_info(
        info,
        safe_base=safe_base,
        default_headers=default_headers,
        meta_title=title,
        meta_author=author,
        source_page_url=url,
    )
    danmaku_url = (
        f"/api/v1/danmaku?cid={bili_cid}&format=ass&title={quote(title[:60], safe='')}"
        if bili_cid
        else None
    )

    first_vid_tok = next(
        (_extract_token_from_url(v.download_url) for v in variants if not v.is_audio_only),
        None,
    )
    gif_convert_url = f"/api/v1/gif?token={first_vid_tok}" if first_vid_tok else None

    media_kind = "audio" if all(v.is_audio_only for v in variants) else "video"
    resolved_url = raw_info.get("webpage_url") or info.get("webpage_url") or url
    ek = raw_info.get("extractor_key") or info.get("extractor_key") or "generic"
    media = ExtractedMedia(
        task_id=task_id,
        platform=platform,
        platform_label=PLATFORM_LABELS.get(platform, ek),
        source_url=url,
        resolved_url=resolved_url,
        title=title,
        author=author,
        author_handle=str(author_handle) if author_handle else None,
        cover_url=cover_url,
        duration_seconds=duration_seconds,
        media_kind=media_kind,
        variants=variants,
        subtitles=subtitles,
        chapters=chapters,
        gallery=[],
        audio_extract_url=audio_extract_url,
        gif_convert_url=gif_convert_url,
        zip_download_url=None,
        danmaku_url=danmaku_url,
        already_downloaded=is_archived(platform, url),
        extractor_engine=f"ytdlp:{ek}",
        created_at=datetime.now(timezone.utc).isoformat(),
        raw_metadata={
            "id": info.get("id"),
            "cid": bili_cid,
            "extractor": ek,
            "view_count": info.get("view_count"),
            "like_count": info.get("like_count"),
            "upload_date": info.get("upload_date"),
            "selected_clip": selected_clip,
            # Unavailable entries still belong to the work unless an individual clip was requested.
            "clip_count": len(raw_info["entries"]) if entries and not selected_clip else 1,
            "subtitle_count": len(subtitles),
            "chapter_count": len(chapters),
        },
    )
    register_task_media(media)
    return media

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.extractors.page_state import detail_nodes, page_state

from curl_cffi.requests import AsyncSession

from app.extract_errors import (
    ClassifiedExtractError, XHS_PROFILE, classify_extract_error, prefer_extract_failure,
)
from app.extractors.member_identity import member_id
from app.cookies import build_playwright_cookies, get_cookie
from app.extractors.universal_ytdlp import extract_with_ytdlp
from app.uge_browser import uge_browser
from app.models import ExtractedMedia, GalleryImage, MediaVariant, SubtitleTrack
from app.proxy import register_proxy_token, register_task_media
from app.sanitizer import (
    PLATFORM_LABELS,
    get_outbound_proxy,
    is_xhs_profile,
    safe_session_get,
    sanitize_filename,
    validate_public_url,
)

_DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)

def _note_id(url: str) -> str | None:
    parts = urlsplit(url)
    match = re.fullmatch(r"/(?:explore|discovery/item|item|user/profile/[^/]+)/([^/]+)/?", parts.path)
    if match:
        return match.group(1)
    query = parse_qs(parts.query)
    return next((query[k][0] for k in ("noteId", "note_id") if query.get(k)), None)


def _find_xhs_note(state: dict[str, Any], target: str | None) -> dict[str, Any] | None:
    candidates = []
    for key, node in detail_nodes(state):
        entries = node.get("noteDetailMap")
        if isinstance(entries, dict):
            for map_id, entry in entries.items():
                if isinstance(entry, dict) and isinstance(entry.get("note"), dict):
                    candidates.append((entry["note"], map_id))
        if key in ("", "note", "noteData", "noteDetail") and ("noteId" in node or "note_id" in node):
            candidates.append((node, None))

    matches = {}
    for note, map_id in candidates:
        note_id = str(note.get("noteId") or note.get("note_id") or map_id or "")
        if not note_id or (target and note_id != target):
            continue
        video = note.get("video") or {}
        images = note.get("imageList") or []
        if not isinstance(video, dict) or not isinstance(images, list):
            continue
        streams = (video.get("media") or {}).get("stream") or {}
        has_video = (video.get("consumer") or {}).get("originVideoKey") or any(
            _stream_url(item) for codec in ("h264", "h265", "av1")
            for item in streams.get(codec) or [] if isinstance(item, dict)
        )
        if not has_video and (note.get("type") == "video" or not any(
            _pick_image_url(image) for image in images if isinstance(image, dict)
        )):
            continue
        matches.setdefault(note_id, {**note, "noteId": note_id})
    return next(iter(matches.values())) if len(matches) == 1 else None


_XHS_ORIGIN_CDN_HOSTS = (
    "sns-video-bd.xhscdn.com",
    "sns-video-hw.xhscdn.com",
    "sns-video-al.xhscdn.com",
)
_XHS_SUB_LABELS = {
    "zh-cn": "简体中文",
    "zh-hans": "简体中文",
    "zh-tw": "繁體中文",
    "zh-hk": "繁體中文",
    "en-us": "English",
    "en": "English",
    "ja-jp": "日本語",
    "ko-kr": "한국어",
}


def _stream_urls(stream: dict[str, Any]) -> tuple[str | None, list[str]]:
    ordered: list[str] = []
    master = _normalize_url(stream.get("masterUrl"))
    if master:
        ordered.append(master)
    for raw in stream.get("backupUrls") or []:
        url = _normalize_url(raw)
        if url and url not in ordered:
            ordered.append(url)
    if not ordered:
        return None, []
    return ordered[0], ordered[1:]


def _stream_url(stream: dict[str, Any]) -> str | None:
    primary, _ = _stream_urls(stream)
    return primary


def _parse_media_v2(video: dict[str, Any]) -> dict[str, Any]:
    raw = video.get("mediaV2")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _extract_xhs_subtitles(
    media_v2: dict[str, Any],
    *,
    headers: dict[str, str],
    safe_base: str,
) -> list[SubtitleTrack]:
    video_info = media_v2.get("video") if isinstance(media_v2.get("video"), dict) else {}
    subs_raw = video_info.get("subtitles")
    if not isinstance(subs_raw, dict):
        return []
    tracks: list[SubtitleTrack] = []
    seen_langs: set[str] = set()
    # Prefer explicit locale keys over generic "source" alias to avoid duplicate Chinese tracks.
    ordered_keys = [k for k in subs_raw if k != "source"] + (["source"] if "source" in subs_raw else [])
    for key in ordered_keys:
        items = subs_raw.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            sub_url = _normalize_url(item.get("url"))
            if not sub_url:
                continue
            lang = str(item.get("language") or key or "zh-CN").strip()
            lang_norm = lang.lower()
            if lang_norm in seen_langs:
                continue
            seen_langs.add(lang_norm)
            ext = "vtt" if ".vtt" in sub_url.lower() else "srt"
            friendly = _XHS_SUB_LABELS.get(lang_norm)
            label = f"{friendly} ({lang})" if friendly else lang
            stok = register_proxy_token(
                sub_url,
                headers=headers,
                filename=f"{safe_base}_{lang}.{ext}",
                content_type="text/vtt" if ext == "vtt" else "application/x-subrip",
                subtitle_lang=lang,
            )
            tracks.append(
                SubtitleTrack(
                    lang=lang,
                    label=label,
                    ext=ext,
                    is_auto=(key == "source" or item.get("type") == 1),
                    token=stok,
                    download_url=f"/api/v1/subtitle?token={stok}&format=srt",
                )
            )
            break
    return tracks


def _normalize_url(url: str | None) -> str | None:
    if not url:
        return None
    u = str(url).strip()
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("http://"):
        u = "https://" + u[len("http://") :]
    return u if u.startswith("https://") else None


def _pick_image_url(img: dict[str, Any]) -> str | None:
    info_list = img.get("infoList") or []
    for preferred in ("WB_DFT", "WB_PRV"):
        for info in info_list:
            if isinstance(info, dict) and info.get("imageScene") == preferred and info.get("url"):
                return _normalize_url(info["url"])
    for key in ("urlDefault", "url", "urlPre", "original"):
        val = _normalize_url(img.get(key))
        if val:
            return val
    return None


def _pick_live_photo_url(img: dict[str, Any]) -> str | None:
    stream = img.get("stream") or {}
    for codec in ("h264", "h265", "av1"):
        items = stream.get(codec) or []
        if isinstance(items, list):
            for s in items:
                if isinstance(s, dict):
                    master = _normalize_url(s.get("masterUrl"))
                    if master:
                        return master
                    backups = s.get("backupUrls") or []
                    if backups:
                        b = _normalize_url(backups[0])
                        if b:
                            return b
    return None


def build_media_from_xhs_note(
    note: dict[str, Any],
    *,
    source_url: str,
    resolved_url: str,
    engine: str,
) -> ExtractedMedia:
    task_id = uuid.uuid4().hex[:16]
    note_id = note.get("noteId") or note.get("note_id") or task_id
    title = (note.get("title") or "").strip() or (note.get("desc") or "").strip()[:60] or f"小红书笔记_{note_id}"
    user = note.get("user") or {}
    author = (user.get("nickname") or user.get("nickName") or "小红书作者").strip()
    author_handle = user.get("userId") or user.get("user_id")
    safe_base = sanitize_filename(f"{author}_{title[:40]}")
    headers = {
        "User-Agent": _DESKTOP_UA,
        "Referer": "https://www.xiaohongshu.com/",
    }

    gallery: list[GalleryImage] = []
    variants: list[MediaVariant] = []
    subtitles: list[SubtitleTrack] = []
    audio_extract_url: str | None = None
    duration_seconds: float | None = None
    cover_url: str | None = None

    image_list = note.get("imageList") or []
    note_type = str(note.get("type") or "").lower()

    # Extract video streams first if present
    video = note.get("video") or {}
    media_v2 = _parse_media_v2(video)
    v2_video = media_v2.get("video") if isinstance(media_v2.get("video"), dict) else {}
    v2_opaque = v2_video.get("opaque1") if isinstance(v2_video.get("opaque1"), dict) else {}
    subtitles = _extract_xhs_subtitles(media_v2, headers=headers, safe_base=safe_base)

    media_obj = video.get("media") or {}
    stream_map = media_obj.get("stream") or {}
    raw_streams: list[dict[str, Any]] = []
    for codec in ("h264", "h265", "av1"):
        for s in stream_map.get(codec) or []:
            if isinstance(s, dict):
                s_url, backups = _stream_urls(s)
                if s_url:
                    raw_streams.append(
                        {
                            "codec": codec.upper(),
                            "url": s_url,
                            "fallbacks": backups,
                            "width": s.get("width"),
                            "height": s.get("height"),
                            "avgBitrate": s.get("avgBitrate") or s.get("videoBitrate") or 0,
                            "size": s.get("size"),
                            "duration": s.get("duration"),
                        }
                    )

    raw_streams.sort(key=lambda x: (x.get("height") or 0, x.get("avgBitrate") or 0), reverse=True)
    first_cover_raw = (
        _pick_image_url(image_list[0])
        if isinstance(image_list, list) and image_list and isinstance(image_list[0], dict)
        else None
    )
    if duration_seconds is None:
        v2_dur = v2_video.get("duration") or (video.get("capa") or {}).get("duration")
        if v2_dur:
            try:
                dur_val = float(v2_dur)
                duration_seconds = round(dur_val / 1000.0 if dur_val > 600 else dur_val, 2)
            except (TypeError, ValueError):
                pass
    desc_text = (note.get("desc") or "").strip()[:2000] or None
    seen_urls: set[str] = set()
    for i, s in enumerate(raw_streams):
        if s["url"] in seen_urls:
            continue
        seen_urls.add(s["url"])
        h = s.get("height")
        q = f"{h}p" if h else s.get("codec", "HD")
        if duration_seconds is None and s.get("duration"):
            dur_val = float(s["duration"])
            duration_seconds = round(dur_val / 1000.0 if dur_val > 600 else dur_val, 2)
        vtok = register_proxy_token(
            s["url"],
            headers=headers,
            filename=f"{safe_base}_{q}.mp4",
            content_type="video/mp4",
            meta_title=title,
            meta_author=author,
            meta_description=desc_text,
            cover_target_url=first_cover_raw,
            duration_seconds=duration_seconds,
            platform="xiaohongshu",
            source_page_url=source_url,
            fallback_urls=s.get("fallbacks"),
        )
        variants.append(
            MediaVariant(
                id=f"xhs_{s['codec'].lower()}_{i}",
                label=f"{q} 无水印 MP4 ({s['codec']})",
                format="mp4",
                quality=q,
                width=s.get("width"),
                height=s.get("height"),
                filesize=s.get("size"),
                bitrate=s.get("avgBitrate") or None,
                vcodec=s["codec"].lower(),
                download_url=f"/api/v1/stream?token={vtok}",
            )
        )
        if audio_extract_url is None:
            audio_extract_url = f"/api/v1/audio?token={vtok}"

    # Original lossless-reencode stream via originVideoKey (multi-CDN failover)
    origin_key = ((video.get("consumer") or {}).get("originVideoKey") or "").strip()
    if origin_key:
        clean_key = origin_key.lstrip("/")
        origin_urls = [f"https://{host}/{clean_key}" for host in _XHS_ORIGIN_CDN_HOSTS]
        origin_url = origin_urls[0]
        if origin_url not in seen_urls:
            orig_w = v2_video.get("width") if isinstance(v2_video.get("width"), int) else None
            orig_h = v2_video.get("height") if isinstance(v2_video.get("height"), int) else None
            orig_size: int | None = None
            raw_size = v2_opaque.get("raw_size_byte")
            if raw_size is not None:
                try:
                    parsed_size = int(str(raw_size))
                    if parsed_size > 0:
                        orig_size = parsed_size
                except ValueError:
                    pass
            short_edge = min(orig_w, orig_h) if (orig_w and orig_h) else (orig_h or orig_w)
            if short_edge and short_edge >= 2160:
                orig_label = "4K 原画无水印 MP4 (Origin)"
            elif short_edge:
                orig_label = f"{short_edge}p 原画无水印 MP4 (Origin)"
            else:
                orig_label = "原画无水印 MP4 (Origin)"
            otok = register_proxy_token(
                origin_url,
                headers=headers,
                filename=f"{safe_base}_original.mp4",
                content_type="video/mp4",
                meta_title=title,
                meta_author=author,
                meta_description=desc_text,
                cover_target_url=first_cover_raw,
                duration_seconds=duration_seconds,
                platform="xiaohongshu",
                source_page_url=source_url,
                fallback_urls=origin_urls[1:],
            )
            variants.insert(
                0,
                MediaVariant(
                    id="xhs_origin",
                    label=orig_label,
                    format="mp4",
                    quality="Original",
                    width=orig_w,
                    height=orig_h,
                    filesize=orig_size,
                    download_url=f"/api/v1/stream?token={otok}",
                ),
            )
            if audio_extract_url is None:
                audio_extract_url = f"/api/v1/audio?token={otok}"

    # Extract gallery images & LivePhotos
    if isinstance(image_list, list) and image_list:
        for idx, img in enumerate(image_list, start=1):
            if not isinstance(img, dict):
                continue
            img_url = _pick_image_url(img)
            if not img_url:
                continue
            ptok = register_proxy_token(
                img_url, headers=headers, filename=f"{safe_base}_{idx:02d}.jpg", content_type="image/jpeg"
            )
            live_raw = _pick_live_photo_url(img)
            live_url = None
            if live_raw:
                ltok = register_proxy_token(
                    live_raw,
                    headers=headers,
                    filename=f"{safe_base}_{idx:02d}_live.mp4",
                    content_type="video/mp4",
                )
                live_url = f"/api/v1/stream?token={ltok}"
            if note_type != "video" or not variants:
                gallery.append(
                    GalleryImage(
                        member_id=member_id("image", img_url, img.get("fileId") or img.get("traceId")),
                        index=idx,
                        preview_url=f"/api/v1/thumb?token={ptok}",
                        download_url=f"/api/v1/stream?token={ptok}",
                        live_video_url=live_url,
                    )
                )
            if cover_url is None:
                cover_url = f"/api/v1/thumb?token={ptok}"

    media_kind = "video" if (variants and note_type == "video") or (variants and not gallery) else "gallery"
    media = ExtractedMedia(
        task_id=task_id,
        platform="xiaohongshu",
        platform_label=PLATFORM_LABELS["xiaohongshu"],
        source_url=source_url,
        resolved_url=resolved_url,
        title=title,
        author=author,
        author_handle=str(author_handle) if author_handle else None,
        cover_url=cover_url,
        duration_seconds=duration_seconds,
        media_kind=media_kind,
        variants=variants,
        subtitles=subtitles,
        gallery=gallery,
        audio_extract_url=audio_extract_url,
        zip_download_url=f"/api/v1/zip?task_id={task_id}" if gallery else None,
        extractor_engine=engine,
        created_at=datetime.now(timezone.utc).isoformat(),
        raw_metadata={
            "note_id": note_id,
            "type": note_type or media_kind,
            "desc": (note.get("desc") or "")[:500],
            "image_count": len(gallery),
            "has_live_photo": any(bool(g.live_video_url) for g in gallery),
        },
    )
    register_task_media(media)
    return media


def parse_xhs_initial_state(html_or_state: str | dict[str, Any], source_url: str, resolved_url: str) -> ExtractedMedia | None:
    """Parse Xiaohongshu __INITIAL_STATE__ HTML (with bare undefined) or dict."""
    if is_xhs_profile(resolved_url):
        raise ClassifiedExtractError(XHS_PROFILE, resolved_url)
    data = page_state(html_or_state, "window.__INITIAL_STATE__") if isinstance(html_or_state, str) else html_or_state
    if not data:
        return None
    note = _find_xhs_note(data, _note_id(source_url) or _note_id(resolved_url))
    if not note:
        return None
    return build_media_from_xhs_note(
        note,
        source_url=source_url,
        resolved_url=resolved_url,
        engine="xiaohongshu_initial_state",
    )


async def _tier2_playwright(target_url: str, source_url: str, cookie: str | None) -> ExtractedMedia | None:
    validate_public_url(target_url)
    async with uge_browser() as browser:
        context = await browser.new_context(
            service_workers="block",
            user_agent=_DESKTOP_UA,
            viewport={"width": 1280, "height": 800},
        )
        if cookie:
            cookies_list = build_playwright_cookies(cookie, "xiaohongshu", target_url)
            if cookies_list:
                await context.add_cookies(cookies_list)

        ssrf_blocked: list[str] = []

        async def _ssrf_route_guard(route):
            req_url = route.request.url
            if req_url.startswith(("data:", "blob:", "about:")):
                await route.continue_()
                return
            try:
                validate_public_url(req_url)
                await route.continue_()
            except ValueError as exc:
                frame = getattr(route.request, "frame", None)
                is_main_frame = frame is None or getattr(frame, "parent_frame", None) is None
                is_nav = getattr(route.request, "is_navigation_request", None)
                if is_main_frame and (
                    (callable(is_nav) and is_nav())
                    or getattr(route.request, "resource_type", None) == "document"
                ):
                    ssrf_blocked.append(str(exc))
                await route.abort("blockedbyclient")

        await context.route("**/*", _ssrf_route_guard)
        page = await context.new_page()
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
        except Exception:
            if ssrf_blocked:
                raise ValueError(ssrf_blocked[0])
            raise
        if ssrf_blocked:
            raise ValueError(ssrf_blocked[0])
        await page.wait_for_timeout(2000)
        state = await page.evaluate("() => window.__INITIAL_STATE__ || null")
        final_url = page.url or target_url
        if final_url.startswith(("http://", "https://")):
            validate_public_url(final_url)

    if is_xhs_profile(final_url):
        raise ClassifiedExtractError(XHS_PROFILE, final_url)
    if isinstance(state, dict):
        note = _find_xhs_note(state, _note_id(source_url) or _note_id(target_url) or _note_id(final_url))
        if note:
            return build_media_from_xhs_note(
                note,
                source_url=source_url,
                resolved_url=final_url,
                engine="xiaohongshu_playwright",
            )
    return None


async def extract_xiaohongshu(url: str, cookies: dict[str, str] | None = None) -> ExtractedMedia:
    validate_public_url(url)
    if is_xhs_profile(url):
        raise ClassifiedExtractError(XHS_PROFILE, url)
    cookie = get_cookie("xiaohongshu", cookies)

    # Keep TLS fingerprint and User-Agent consistent per profile; mismatched UA+TLS
    # (e.g. Chrome TLS with iPhone Safari UA) triggers Xiaohongshu /captcha or /login.
    # safari_ios goes first: it resolves xhslink.com cleanly and exposes originVideoKey + subtitles.
    profiles: tuple[tuple[str, dict[str, str]], ...] = (
        (
            "safari_ios",
            {
                "Referer": "https://app.xhs.cn/",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        ),
        (
            "chrome",
            {
                "Referer": "https://www.xiaohongshu.com/",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        ),
        (
            "safari",
            {
                "Referer": "https://www.xiaohongshu.com/",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        ),
    )

    resolved_url = url
    fallback_target = url
    last_failure = ""
    # Tier 1: Follow redirects while preserving xsec_token query params.
    for impersonate, base_headers in profiles:
        headers = dict(base_headers)
        if cookie:
            headers["Cookie"] = cookie
        try:
            proxy = get_outbound_proxy()
            session_kw: dict[str, Any] = {"impersonate": impersonate}
            if proxy:
                session_kw["proxy"] = proxy
            async with AsyncSession(**session_kw) as session:
                resp = await safe_session_get(
                    session,
                    url,
                    headers=headers,
                    allowed_cookie_domains=("xiaohongshu.com", "rednote.com"),
                    validator=validate_public_url,
                    timeout=15,
                )
                candidate = str(resp.url)
                validate_public_url(candidate)
                resolved_url = candidate
                if resp.status_code >= 400:
                    last_failure = prefer_extract_failure("xiaohongshu", f"HTTP {resp.status_code}", last_failure)
                    continue
                path = urlsplit(candidate).path.rstrip("/")
                if path in ("/login", "/website-login/login"):
                    last_failure = prefer_extract_failure("xiaohongshu", "需要登录", last_failure)
                    continue
                if path in ("/website-login/captcha", "/website-login/error"):
                    last_failure = prefer_extract_failure("xiaohongshu", "需要登录或验证", last_failure)
                    continue
                if path == "/404" or path.startswith("/404/"):
                    last_failure = prefer_extract_failure("xiaohongshu", "小红书返回了错误页", last_failure)
                    continue
                fallback_target = candidate
                parsed = parse_xhs_initial_state(resp.text, url, candidate)
                if parsed and (parsed.variants or parsed.gallery):
                    return parsed
                if any(marker in resp.text for marker in ("请先登录", "登录后查看", "安全验证", "完成验证")):
                    last_failure = prefer_extract_failure("xiaohongshu", "需要登录或验证", last_failure)
                elif not last_failure:
                    last_failure = "页面没有笔记"
        except (ValueError, ClassifiedExtractError):
            raise
        except Exception as exc:
            last_failure = prefer_extract_failure("xiaohongshu", str(exc), last_failure)

    # Tier 2: Playwright hydration fallback (avoid navigating to /login or /captcha)
    try:
        pw_media = await _tier2_playwright(fallback_target, url, cookie)
        if pw_media and (pw_media.variants or pw_media.gallery):
            return pw_media
    except (ValueError, ClassifiedExtractError):
        raise
    except Exception as exc:
        last_failure = prefer_extract_failure("xiaohongshu", str(exc), last_failure)

    # Tier 3: yt-dlp fallback
    try:
        return await extract_with_ytdlp(fallback_target, platform="xiaohongshu", cookies=cookies)
    except Exception as exc:
        detail = prefer_extract_failure("xiaohongshu", str(exc), last_failure)
        error, _hint = classify_extract_error("xiaohongshu", detail, resolved_url)
        raise ClassifiedExtractError(error, resolved_url) from exc

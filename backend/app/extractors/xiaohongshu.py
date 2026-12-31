from __future__ import annotations

import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any

from curl_cffi.requests import AsyncSession

from app.extractors.member_identity import member_id
from app.cookies import build_playwright_cookies, get_cookie
from app.extractors.universal_ytdlp import extract_with_ytdlp
from app.models import ExtractedMedia, GalleryImage, MediaVariant
from app.proxy import register_proxy_token, register_task_media
from app.sanitizer import (
    PLATFORM_LABELS,
    get_outbound_proxy,
    playwright_proxy_config,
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

_INITIAL_STATE_RE = re.compile(
    r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>", re.DOTALL
)
_UNDEFINED_RE = re.compile(r"(?<=[:\[,])\s*undefined\b")


def _extract_initial_state(html: str) -> dict[str, Any] | None:
    m = _INITIAL_STATE_RE.search(html)
    if not m:
        return None
    raw_js = m.group(1).strip()
    sanitized = _UNDEFINED_RE.sub(" null", raw_js)
    try:
        return json.loads(sanitized)
    except json.JSONDecodeError:
        # Handle occasional trailing comma or JS comment edge cases
        try:
            trimmed = re.sub(r",\s*([}\]])", r"\1", sanitized)
            return json.loads(trimmed)
        except json.JSONDecodeError:
            return None


def _find_xhs_note(obj: Any, depth: int = 0) -> dict[str, Any] | None:
    if depth > 14:
        return None
    if isinstance(obj, dict):
        if "noteDetailMap" in obj and isinstance(obj["noteDetailMap"], dict):
            for entry in obj["noteDetailMap"].values():
                if isinstance(entry, dict) and isinstance(entry.get("note"), dict):
                    note = entry["note"]
                    if note.get("imageList") or note.get("video"):
                        return note
        if ("noteId" in obj or "note_id" in obj) and (
            isinstance(obj.get("imageList"), list) or isinstance(obj.get("video"), dict)
        ):
            if obj.get("imageList") or obj.get("video"):
                return obj
        for val in obj.values():
            found = _find_xhs_note(val, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_xhs_note(item, depth + 1)
            if found:
                return found
    return None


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
    audio_extract_url: str | None = None
    duration_seconds: float | None = None
    cover_url: str | None = None

    image_list = note.get("imageList") or []
    note_type = str(note.get("type") or "").lower()

    # Extract video streams first if present
    video = note.get("video") or {}
    media_obj = video.get("media") or {}
    stream_map = media_obj.get("stream") or {}
    raw_streams: list[dict[str, Any]] = []
    for codec in ("h264", "h265", "av1"):
        for s in stream_map.get(codec) or []:
            if isinstance(s, dict):
                s_url = _normalize_url(s.get("masterUrl"))
                if not s_url and s.get("backupUrls"):
                    s_url = _normalize_url(s["backupUrls"][0])
                if s_url:
                    raw_streams.append(
                        {
                            "codec": codec.upper(),
                            "url": s_url,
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
            cover_target_url=first_cover_raw,
            duration_seconds=duration_seconds,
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

    # Fallback originVideoKey
    origin_key = ((video.get("consumer") or {}).get("originVideoKey") or "").strip()
    if origin_key:
        origin_url = f"https://sns-video-bd.xhscdn.com/{origin_key.lstrip('/')}"
        if origin_url not in seen_urls:
            otok = register_proxy_token(
                origin_url,
                headers=headers,
                filename=f"{safe_base}_original.mp4",
                content_type="video/mp4",
                meta_title=title,
                meta_author=author,
                cover_target_url=first_cover_raw,
                duration_seconds=duration_seconds,
            )
            variants.insert(
                0,
                MediaVariant(
                    id="xhs_origin",
                    label="原画无水印 MP4 (Origin)",
                    format="mp4",
                    quality="Original",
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
    data = _extract_initial_state(html_or_state) if isinstance(html_or_state, str) else html_or_state
    if not data:
        return None
    note = _find_xhs_note(data)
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
    if sys.platform.startswith("linux") and os.path.isdir("/opt/ms-playwright"):
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/ms-playwright")
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return None

    async with async_playwright() as p:
        pw_proxy = playwright_proxy_config()
        launch_kw: dict[str, Any] = {"headless": True, "args": ["--no-sandbox"]}
        if pw_proxy:
            launch_kw["proxy"] = pw_proxy
        browser = await p.chromium.launch(**launch_kw)
        try:
            context = await browser.new_context(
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
        finally:
            await browser.close()

    if isinstance(state, dict):
        note = _find_xhs_note(state)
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
    cookie = get_cookie("xiaohongshu", cookies)
    mobile_headers = {
        "User-Agent": _MOBILE_UA,
        "Referer": "https://app.xhs.cn/",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    desktop_headers = {
        "User-Agent": _DESKTOP_UA,
        "Referer": "https://www.xiaohongshu.com/",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if cookie:
        mobile_headers["Cookie"] = cookie
        desktop_headers["Cookie"] = cookie

    resolved_url = url
    last_failure = ""
    # Tier 1: Follow redirects while preserving xsec_token query params.
    # Try mobile headers first (avoids /login redirect on overseas rednote.com), then desktop.
    for headers in (mobile_headers, desktop_headers):
        try:
            proxy = get_outbound_proxy()
            session_kw: dict[str, Any] = {"impersonate": "chrome"}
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
                    last_failure = f"HTTP {resp.status_code}"
                    continue
                parsed = parse_xhs_initial_state(resp.text, url, resolved_url)
                if parsed and (parsed.variants or parsed.gallery):
                    return parsed
                last_failure = "页面没有笔记"
        except ValueError:
            raise
        except Exception as exc:
            last_failure = str(exc) or last_failure

    # Tier 2: Playwright hydration fallback
    try:
        pw_media = await _tier2_playwright(resolved_url, url, cookie)
        if pw_media and (pw_media.variants or pw_media.gallery):
            return pw_media
    except ValueError:
        raise
    except Exception as exc:
        last_failure = str(exc) or last_failure

    # Tier 3: yt-dlp fallback
    try:
        return await extract_with_ytdlp(resolved_url, platform="xiaohongshu", cookies=cookies)
    except Exception as exc:
        from app.extract_errors import classify_extract_error, prefer_extract_failure

        detail = prefer_extract_failure("xiaohongshu", str(exc), last_failure)
        error, _hint = classify_extract_error("xiaohongshu", detail, resolved_url)
        from app.extract_errors import ClassifiedExtractError

        raise ClassifiedExtractError(error, resolved_url) from exc

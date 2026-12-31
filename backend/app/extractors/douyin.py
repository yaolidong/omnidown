from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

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

_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)
_DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

_AWEME_ID_PATTERNS = (
    re.compile(r"/(?:video|note|slides)/(\d{10,25})"),
    re.compile(r"/share/(?:video|note|slides)/(\d{10,25})"),
)
_ROUTER_DATA_RE = re.compile(
    r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*;?\s*</script>", re.DOTALL
)
_RENDER_DATA_RE = re.compile(
    r'<script[^>]*id="RENDER_DATA"[^>]*>(.*?)</script>', re.DOTALL
)


def extract_aweme_id(url: str) -> str | None:
    for pat in _AWEME_ID_PATTERNS:
        m = pat.search(url)
        if m:
            return m.group(1)
    qs = parse_qs(urlparse(url).query)
    for key in ("modal_id", "aweme_id", "vid"):
        vals = qs.get(key)
        if vals and vals[0].isdigit():
            return vals[0]
    return None


def _find_aweme_item(obj: Any, depth: int = 0) -> dict[str, Any] | None:
    """Recursively locate a Douyin aweme item dict inside _ROUTER_DATA / RENDER_DATA."""
    if depth > 14:
        return None
    if isinstance(obj, dict):
        if ("aweme_id" in obj or "desc" in obj) and (
            isinstance(obj.get("video"), dict) or isinstance(obj.get("images"), list)
        ):
            if obj.get("video") or obj.get("images"):
                return obj
        # Prioritize common keys
        for key in ("item_list", "aweme_detail", "videoInfoRes", "loaderData", "detail"):
            if key in obj:
                found = _find_aweme_item(obj[key], depth + 1)
                if found:
                    return found
        for val in obj.values():
            found = _find_aweme_item(val, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_aweme_item(item, depth + 1)
            if found:
                return found
    return None


def _to_no_watermark_url(url: str) -> str:
    return url.replace("/playwm/", "/play/").replace("watermark=1", "watermark=0")


def _extract_json_from_html(html: str) -> dict[str, Any] | None:
    m = _ROUTER_DATA_RE.search(html)
    if m:
        raw = m.group(1).strip()
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass
    m2 = _RENDER_DATA_RE.search(html)
    if m2:
        from urllib.parse import unquote

        raw = unquote(m2.group(1).strip())
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass
    return None


def build_media_from_aweme(
    aweme: dict[str, Any],
    *,
    source_url: str,
    resolved_url: str,
    engine: str,
) -> ExtractedMedia:
    task_id = uuid.uuid4().hex[:16]
    title = (aweme.get("desc") or "").strip() or f"抖音作品_{aweme.get('aweme_id', task_id)}"
    author_info = aweme.get("author") or {}
    author = (author_info.get("nickname") or "抖音用户").strip()
    author_handle = author_info.get("unique_id") or author_info.get("short_id")
    safe_base = sanitize_filename(f"{author}_{title[:40]}")
    headers = {
        "User-Agent": _MOBILE_UA,
        "Referer": "https://www.iesdouyin.com/",
    }

    # Cover thumbnail
    video = aweme.get("video") or {}
    cover_candidates = (
        (video.get("cover") or {}).get("url_list")
        or (video.get("origin_cover") or {}).get("url_list")
        or []
    )
    cover_raw = cover_candidates[0] if cover_candidates else None
    cover_url = None
    if cover_raw and str(cover_raw).startswith("http"):
        ctok = register_proxy_token(
            str(cover_raw), headers=headers, filename=f"{safe_base}_cover.jpg", content_type="image/jpeg"
        )
        cover_url = f"/api/v1/thumb?token={ctok}"

    duration_ms = video.get("duration") or 0
    duration_seconds = round(float(duration_ms) / 1000.0, 2) if duration_ms else None

    images = aweme.get("images") or []
    gallery: list[GalleryImage] = []
    variants: list[MediaVariant] = []
    audio_extract_url: str | None = None

    if isinstance(images, list) and images:
        for idx, img in enumerate(images, start=1):
            url_list = img.get("url_list") or []
            if not url_list:
                continue
            hd_url = str(url_list[-1])
            preview_raw = str(url_list[0])
            ptok = register_proxy_token(
                preview_raw, headers=headers, filename=f"{safe_base}_{idx:02d}.jpg", content_type="image/jpeg"
            )
            dtok = register_proxy_token(
                hd_url, headers=headers, filename=f"{safe_base}_{idx:02d}.jpg", content_type="image/jpeg"
            )
            live_url = None
            live_urls = ((img.get("video") or {}).get("play_addr") or {}).get("url_list") or []
            if live_urls:
                l_clean = _to_no_watermark_url(str(live_urls[0]))
                ltok = register_proxy_token(
                    l_clean, headers=headers, filename=f"{safe_base}_{idx:02d}_live.mp4", content_type="video/mp4"
                )
                live_url = f"/api/v1/stream?token={ltok}"
            gallery.append(
                GalleryImage(
                    member_id=member_id("image", hd_url, img.get("uri")),
                    index=idx,
                    preview_url=f"/api/v1/thumb?token={ptok}",
                    download_url=f"/api/v1/stream?token={dtok}",
                    live_video_url=live_url,
                )
            )
        if not cover_url and gallery:
            cover_url = gallery[0].preview_url

    # Video streams
    play_addr = video.get("play_addr") or {}
    seen_urls: set[str] = set()
    raw_play_urls = list(play_addr.get("url_list") or [])
    vid_uri = play_addr.get("uri")
    width = video.get("width")
    height = video.get("height")
    ratio_label = f"{height}p" if height else "HD"

    raw_cover_str = str(cover_raw) if (cover_raw and str(cover_raw).startswith("http")) else None
    for i, u in enumerate(raw_play_urls):
        clean_u = _to_no_watermark_url(str(u))
        if not clean_u.startswith("http") or clean_u in seen_urls:
            continue
        seen_urls.add(clean_u)
        vtok = register_proxy_token(
            clean_u,
            headers=headers,
            filename=f"{safe_base}.mp4",
            content_type="video/mp4",
            meta_title=title,
            meta_author=author,
            cover_target_url=raw_cover_str,
            duration_seconds=duration_seconds,
        )
        variants.append(
            MediaVariant(
                id=f"dy_mp4_{i}",
                label=f"{ratio_label} 无水印 MP4" if i == 0 else f"备用线路 {i} ({ratio_label} MP4)",
                format="mp4",
                quality=ratio_label,
                width=width,
                height=height,
                download_url=f"/api/v1/stream?token={vtok}",
            )
        )
        if audio_extract_url is None and i == 0:
            audio_extract_url = f"/api/v1/audio?token={vtok}"

    if vid_uri and not str(vid_uri).startswith("http"):
        snssdk_url = f"https://aweme.snssdk.com/aweme/v1/play/?video_id={vid_uri}&ratio=1080p&line=0"
        if snssdk_url not in seen_urls:
            stok = register_proxy_token(
                snssdk_url,
                headers=headers,
                filename=f"{safe_base}_1080p.mp4",
                content_type="video/mp4",
                meta_title=title,
                meta_author=author,
                cover_target_url=raw_cover_str,
                duration_seconds=duration_seconds,
            )
            variants.append(
                MediaVariant(
                    id="dy_snssdk_1080p",
                    label="1080p 原画线路 (MP4)",
                    format="mp4",
                    quality="1080p",
                    width=width,
                    height=height,
                    download_url=f"/api/v1/stream?token={stok}",
                )
            )
            if audio_extract_url is None:
                audio_extract_url = f"/api/v1/audio?token={stok}"

    # BGM audio
    music_urls = ((aweme.get("music") or {}).get("play_url") or {}).get("url_list") or []
    if music_urls:
        m_url = str(music_urls[0])
        if m_url.startswith("http"):
            mtok = register_proxy_token(
                m_url, headers=headers, filename=f"{safe_base}_bgm.mp3", content_type="audio/mpeg"
            )
            variants.append(
                MediaVariant(
                    id="dy_bgm",
                    label="原声 BGM (MP3)",
                    format="mp3",
                    quality="Original",
                    is_audio_only=True,
                    download_url=f"/api/v1/stream?token={mtok}",
                )
            )
            if audio_extract_url is None:
                audio_extract_url = f"/api/v1/stream?token={mtok}"

    media_kind = "gallery" if gallery else ("video" if variants else "audio")
    media = ExtractedMedia(
        task_id=task_id,
        platform="douyin",
        platform_label=PLATFORM_LABELS["douyin"],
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
            "aweme_id": aweme.get("aweme_id"),
            "statistics": aweme.get("statistics", {}),
            "image_count": len(gallery),
        },
    )
    register_task_media(media)
    return media


def parse_douyin_router_data(html_or_data: str | dict[str, Any], source_url: str, resolved_url: str) -> ExtractedMedia | None:
    """Parse Douyin _ROUTER_DATA / RENDER_DATA HTML or JSON into ExtractedMedia."""
    data = _extract_json_from_html(html_or_data) if isinstance(html_or_data, str) else html_or_data
    if not data:
        return None
    aweme = _find_aweme_item(data)
    if not aweme:
        return None
    return build_media_from_aweme(
        aweme,
        source_url=source_url,
        resolved_url=resolved_url,
        engine="douyin_router_data",
    )


async def _tier2_playwright(share_url: str, source_url: str, cookie: str | None) -> ExtractedMedia | None:
    validate_public_url(share_url)
    if sys.platform.startswith("linux") and os.path.isdir("/opt/ms-playwright"):
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/ms-playwright")
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return None

    captured_aweme: dict[str, Any] = {}

    async with async_playwright() as p:
        pw_proxy = playwright_proxy_config()
        launch_kw: dict[str, Any] = {"headless": True, "args": ["--no-sandbox"]}
        if pw_proxy:
            launch_kw["proxy"] = pw_proxy
        browser = await p.chromium.launch(**launch_kw)
        try:
            context = await browser.new_context(
                user_agent=_MOBILE_UA,
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
            )
            if cookie:
                cookies_list = build_playwright_cookies(cookie, "douyin", share_url)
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

            async def _on_response(resp):
                if captured_aweme:
                    return
                if any(k in resp.url for k in ("/aweme/v1/web/aweme/detail", "/iteminfo/", "/slidesinfo/")):
                    try:
                        payload = await resp.json()
                        found = _find_aweme_item(payload)
                        if found:
                            captured_aweme.update(found)
                    except Exception:
                        pass

            page.on("response", _on_response)
            try:
                await page.goto(share_url, wait_until="domcontentloaded", timeout=12000)
            except Exception:
                if ssrf_blocked:
                    raise ValueError(ssrf_blocked[0])
                raise
            if ssrf_blocked:
                raise ValueError(ssrf_blocked[0])
            await page.wait_for_timeout(2000)

            if not captured_aweme:
                router_data = await page.evaluate("() => window._ROUTER_DATA || null")
                if router_data:
                    found = _find_aweme_item(router_data)
                    if found:
                        captured_aweme.update(found)
            final_url = page.url or share_url
            if final_url.startswith(("http://", "https://")):
                validate_public_url(final_url)
        finally:
            await browser.close()

    if captured_aweme:
        return build_media_from_aweme(
            captured_aweme,
            source_url=source_url,
            resolved_url=final_url,
            engine="douyin_playwright",
        )
    return None


async def extract_douyin(url: str, cookies: dict[str, str] | None = None) -> ExtractedMedia:
    validate_public_url(url)
    cookie = get_cookie("douyin", cookies)
    headers = {"User-Agent": _MOBILE_UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    if cookie:
        headers["Cookie"] = cookie

    resolved_url = url
    aweme_id = extract_aweme_id(url)

    # Tier 1: Follow short-link & inspect iesdouyin share HTML
    profile_error: ValueError | None = None
    last_failure = ""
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
                allowed_cookie_domains=("douyin.com", "iesdouyin.com"),
                validator=validate_public_url,
                timeout=15,
            )
            candidate = str(resp.url)
            validate_public_url(candidate)
            resolved_url = candidate
            if "/share/user/" in resolved_url or "/user/" in urlparse(resolved_url).path:
                profile_error = ValueError("该链接为抖音用户主页链接，请复制单个视频或图文作品的分享链接。")
            elif resp.status_code >= 400:
                last_failure = f"HTTP {resp.status_code}"
            else:
                aweme_id = aweme_id or extract_aweme_id(resolved_url)

                # Try direct HTML first
                parsed = parse_douyin_router_data(resp.text, url, resolved_url)
                if parsed and (parsed.variants or parsed.gallery):
                    return parsed
                if "验证码" in resp.text or "captcha" in resp.text.lower():
                    last_failure = "captcha 验证码"

                if aweme_id:
                    for kind in ("video", "note"):
                        share_url = f"https://www.iesdouyin.com/share/{kind}/{aweme_id}/"
                        sresp = await safe_session_get(
                            session,
                            share_url,
                            headers=headers,
                            allowed_cookie_domains=("douyin.com", "iesdouyin.com"),
                            validator=validate_public_url,
                            timeout=15,
                        )
                        share_candidate = str(sresp.url)
                        validate_public_url(share_candidate)
                        if sresp.status_code >= 400:
                            last_failure = last_failure or f"HTTP {sresp.status_code}"
                            continue
                        parsed = parse_douyin_router_data(sresp.text, url, share_candidate)
                        if parsed and (parsed.variants or parsed.gallery):
                            return parsed
                        if "验证码" in sresp.text or "captcha" in sresp.text.lower():
                            last_failure = "captcha 验证码"
    except ValueError:
        raise
    except Exception as exc:
        last_failure = str(exc) or last_failure

    if profile_error is not None:
        raise profile_error

    # Tier 2: Playwright mobile hydration fallback
    target_for_pw = (
        f"https://www.iesdouyin.com/share/video/{aweme_id}/" if aweme_id else resolved_url
    )
    try:
        pw_media = await _tier2_playwright(target_for_pw, url, cookie)
        if pw_media and (pw_media.variants or pw_media.gallery):
            return pw_media
    except ValueError:
        raise
    except Exception as exc:
        last_failure = last_failure or str(exc)

    # Tier 3: yt-dlp fallback
    try:
        return await extract_with_ytdlp(url, platform="douyin", cookies=cookies)
    except Exception as exc:
        from app.extract_errors import (
            ClassifiedExtractError,
            _has_http_404,
            classify_extract_error,
            prefer_extract_failure,
        )

        # Preserve an earlier specific failure (HTTP 404, timeout, or captcha/slider from Tier 1)
        # over yt-dlp's generic "Fresh cookies" hint.
        lf_low = (last_failure or "").lower()
        if last_failure and (
            _has_http_404(last_failure)
            or any(
                tok in lf_low
                for tok in ("not found", "timeout", "timed out", "captcha", "验证码", "滑块")
            )
        ):
            detail = last_failure
        else:
            detail = prefer_extract_failure("douyin", str(exc), last_failure)
        error, _hint = classify_extract_error("douyin", detail, resolved_url)
        raise ClassifiedExtractError(error, resolved_url) from exc

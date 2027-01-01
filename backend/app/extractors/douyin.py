from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from app.extractors.page_state import decode_state, detail_nodes, page_state

from curl_cffi.requests import AsyncSession

from app.extractors.member_identity import member_id
from app.cookies import build_playwright_cookies, get_cookie
from app.extractors.universal_ytdlp import extract_with_ytdlp
from app.uge_browser import uge_browser
from app.models import ExtractedMedia, GalleryImage, MediaVariant
from app.proxy import register_proxy_token, register_task_media
from app.sanitizer import (
    PLATFORM_LABELS,
    get_outbound_proxy,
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
_RENDER_DATA_RE = re.compile(
    r'<script[^>]*id="RENDER_DATA"[^>]*>(.*?)</script>', re.DOTALL
)
_FILTER_REASON_LABELS = {
    "music_deleted_video": "原声音乐已下架",
    "delete": "作者已删除",
    "item_deleted": "作品已删除",
    "private": "作者已设为私密",
    "self_see": "仅作者自己可见",
    "friend_see": "仅好友可见",
    "audit": "作品审核中",
    "review": "作品审核中",
    "forbidden": "作品受限无法查看",
    "status_deleted": "作品已删除",
}


def _extract_filter_reason(html: str, target: str | None) -> str | None:
    state = page_state(html, "window._ROUTER_DATA")
    if not state:
        return None
    for _, node in detail_nodes(state):
        flist = node.get("filter_list")
        if not isinstance(flist, list) or not flist:
            continue
        item_list = node.get("item_list")
        if isinstance(item_list, list) and item_list:
            continue
        for entry in flist:
            if not isinstance(entry, dict):
                continue
            aid = str(entry.get("aweme_id") or entry.get("awemeId") or "")
            if target and aid and aid != target:
                continue
            detail = str(entry.get("detail_msg") or entry.get("notice") or "").strip()
            raw_reason = str(entry.get("filter_reason") or "").strip()
            if detail:
                return detail
            if raw_reason:
                return _FILTER_REASON_LABELS.get(raw_reason.lower(), raw_reason)
    return None


def extract_aweme_id(url: str) -> str | None:
    for pat in _AWEME_ID_PATTERNS:
        m = pat.search(urlparse(url).path)
        if m:
            return m.group(1)
    qs = parse_qs(urlparse(url).query)
    for key in ("modal_id", "aweme_id", "vid"):
        vals = qs.get(key)
        if vals and vals[0].isdigit():
            return vals[0]
    return None


def _find_aweme_item(obj: Any, target: str | None) -> dict[str, Any] | None:
    matches = []
    for key, item in detail_nodes(obj):
        item_id = str(item.get("aweme_id") or item.get("awemeId") or "")
        if target and item_id != target:
            continue
        if not target and key not in ("", "item_list", "aweme_detail", "awemeDetail", "detail"):
            continue
        if not item_id and "desc" not in item:
            continue
        video = item.get("video") or {}
        if not isinstance(video, dict):
            continue
        addr = video.get("play_addr") or video.get("playAddr") or {}
        if isinstance(addr, list):
            addr = {"url_list": [v.get("src") if isinstance(v, dict) else v for v in addr]}
        if not isinstance(addr, dict):
            continue
        urls = addr.get("url_list") or addr.get("urlList") or []
        images = [
            {**image, "url_list": image.get("url_list") or image.get("urlList") or []}
            for image in item.get("images") or [] if isinstance(image, dict)
        ]
        uri = addr.get("uri")
        if not (isinstance(uri, str) and uri.strip() and not uri.startswith("http")) and not any(
            isinstance(u, str) and u.startswith(("http://", "https://"))
            for group in [urls, *(image["url_list"] for image in images)] for u in group
        ):
            continue
        video = {**video, "play_addr": {**addr, "url_list": urls}}
        matches.append({**item, "aweme_id": item_id, "video": video, "images": images})
        if target:
            return matches[0]
    return matches[0] if len(matches) == 1 else None


def _to_no_watermark_url(url: str) -> str:
    return url.replace("/playwm/", "/play/").replace("watermark=1", "watermark=0")


def _parse_aweme_html(html: str, target: str | None) -> dict[str, Any] | None:
    item = _find_aweme_item(page_state(html, "window._ROUTER_DATA"), target)
    if item:
        return item
    render = _RENDER_DATA_RE.search(html)
    if render:
        return _find_aweme_item(decode_state(unquote(render.group(1).strip())), target)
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
    clean_play_urls: list[str] = []
    for u in raw_play_urls:
        clean_u = _to_no_watermark_url(str(u))
        if clean_u.startswith("http") and clean_u not in clean_play_urls:
            clean_play_urls.append(clean_u)

    snssdk_url = (
        f"https://aweme.snssdk.com/aweme/v1/play/?video_id={vid_uri}&ratio=1080p&line=0"
        if (vid_uri and not str(vid_uri).startswith("http"))
        else None
    )

    desc_text = (aweme.get("desc") or "").strip()[:2000] or None
    for i, clean_u in enumerate(clean_play_urls):
        seen_urls.add(clean_u)
        fallbacks = [u for u in clean_play_urls if u != clean_u]
        if snssdk_url and snssdk_url != clean_u and snssdk_url not in fallbacks:
            fallbacks.append(snssdk_url)
        vtok = register_proxy_token(
            clean_u,
            headers=headers,
            filename=f"{safe_base}.mp4",
            content_type="video/mp4",
            meta_title=title,
            meta_author=author,
            meta_description=desc_text,
            cover_target_url=raw_cover_str,
            duration_seconds=duration_seconds,
            platform="douyin",
            source_page_url=source_url,
            fallback_urls=fallbacks,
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

    if snssdk_url and snssdk_url not in seen_urls:
        stok = register_proxy_token(
            snssdk_url,
            headers=headers,
            filename=f"{safe_base}_1080p.mp4",
            content_type="video/mp4",
            meta_title=title,
            meta_author=author,
            meta_description=desc_text,
            cover_target_url=raw_cover_str,
            duration_seconds=duration_seconds,
            platform="douyin",
            source_page_url=source_url,
            fallback_urls=clean_play_urls,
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
    target = extract_aweme_id(source_url) or extract_aweme_id(resolved_url)
    aweme = (_parse_aweme_html(html_or_data, target) if isinstance(html_or_data, str)
             else _find_aweme_item(html_or_data, target))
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
    target = extract_aweme_id(source_url) or extract_aweme_id(share_url)
    captured_aweme: dict[str, Any] = {}

    async with uge_browser() as browser:
        context = await browser.new_context(
            service_workers="block",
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
                    found = _find_aweme_item(payload, target)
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
                found = _find_aweme_item(router_data, target)
                if found:
                    captured_aweme.update(found)
        final_url = page.url or share_url
        if final_url.startswith(("http://", "https://")):
            validate_public_url(final_url)

    if captured_aweme:
        return build_media_from_aweme(
            captured_aweme,
            source_url=source_url,
            resolved_url=final_url,
            engine="douyin_playwright",
        )
    return None


async def extract_douyin(url: str, cookies: dict[str, str] | None = None) -> ExtractedMedia:
    from app.extract_errors import (
        ClassifiedExtractError,
        _has_http_404,
        classify_extract_error,
        prefer_extract_failure,
    )

    validate_public_url(url)
    cookie = get_cookie("douyin", cookies)
    headers: dict[str, str] = {"Accept-Language": "zh-CN,zh;q=0.9"}
    if cookie:
        headers["Cookie"] = cookie

    resolved_url = url
    aweme_id = extract_aweme_id(url)

    # Tier 1: Follow short-link & inspect iesdouyin share HTML using consistent iOS Safari TLS+UA
    profile_error: ValueError | None = None
    filtered_reason: str | None = None
    last_failure = ""
    proxy = get_outbound_proxy()

    def _session_kw(impersonate: str) -> dict[str, Any]:
        kw: dict[str, Any] = {"impersonate": impersonate}
        if proxy:
            kw["proxy"] = proxy
        return kw

    try:
        # When aweme_id is not yet known (short link like v.douyin.com), resolve redirects first.
        if not aweme_id:
            async with AsyncSession(**_session_kw("safari_ios")) as session:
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
                    aweme_id = extract_aweme_id(resolved_url)
                    parsed = parse_douyin_router_data(resp.text, url, resolved_url)
                    if parsed and (parsed.variants or parsed.gallery):
                        return parsed
                    filtered_reason = filtered_reason or _extract_filter_reason(resp.text, aweme_id)
                    if "验证码" in resp.text or "captcha" in resp.text.lower():
                        last_failure = "captcha 验证码"

        if aweme_id and profile_error is None:
            # Query iesdouyin mobile share pages in a clean safari_ios session so desktop WAF cookies cannot pollute it.
            async with AsyncSession(**_session_kw("safari_ios")) as share_session:
                for kind in ("video", "note"):
                    share_url = f"https://www.iesdouyin.com/share/{kind}/{aweme_id}/"
                    sresp = await safe_session_get(
                        share_session,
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
                    reason = _extract_filter_reason(sresp.text, aweme_id)
                    if reason:
                        filtered_reason = reason
                    elif "验证码" in sresp.text or "captcha" in sresp.text.lower():
                        last_failure = "captcha 验证码"
    except ValueError:
        raise
    except Exception as exc:
        last_failure = str(exc) or last_failure

    if profile_error is not None:
        raise profile_error

    if filtered_reason and not cookie:
        raise ClassifiedExtractError(
            f"抖音作品不存在或已下架（{filtered_reason}）",
            resolved_url,
        )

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
        if filtered_reason:
            raise ClassifiedExtractError(
                f"抖音作品不存在或已下架（{filtered_reason}）",
                resolved_url,
            ) from exc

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

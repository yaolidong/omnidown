from __future__ import annotations

import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from app.cookies import build_playwright_cookies, get_cookie
from app.models import ExtractedMedia, MediaVariant, UgeImportRequest
from app.proxy import register_proxy_token, register_task_media
from app.sanitizer import (
    PLATFORM_LABELS,
    detect_platform,
    playwright_proxy_config,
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

_MEDIA_URL_RE = re.compile(
    r"\.(mp4|m3u8|m4a|mp3|webm|mov|flv)(\?|$)", re.IGNORECASE
)
_IGNORE_RE = re.compile(
    r"(google-analytics|doubleclick|googlesyndication|beacon|telemetry|\.ts(\?|$)|\.m4s(\?|$))",
    re.IGNORECASE,
)


def _classify_stream(stream_url: str, content_type: str = "") -> tuple[str, str, bool, bool]:
    """Return (format_ext, label_kind, is_hls, is_audio)."""
    path_low = stream_url.split("?")[0].lower()
    ct_low = (content_type or "").lower()
    if path_low.endswith(".m3u8") or "mpegurl" in ct_low:
        return "mp4", "HLS 直播/分片流 (自动转 MP4)", True, False
    if path_low.endswith(".mp3") or "audio/mpeg" in ct_low:
        return "mp3", "嗅探音频流 (MP3)", False, True
    if path_low.endswith(".m4a") or "audio/mp4" in ct_low:
        return "m4a", "嗅探音频流 (M4A)", False, True
    if path_low.endswith(".webm") or "video/webm" in ct_low:
        return "webm", "嗅探直链 (WEBM)", False, False
    return "mp4", "嗅探视频直链 (MP4)", False, False


def build_uge_extracted_media(
    *,
    page_url: str,
    title: str,
    streams: list[dict[str, Any]],
    base_headers: dict[str, str],
    cover_token: str | None = None,
    engine: str = "uge_playwright_sniffer",
) -> ExtractedMedia:
    platform = detect_platform(page_url)
    host = urlparse(page_url).hostname or "Web"
    task_id = uuid.uuid4().hex[:16]
    clean_title = (title or "").strip() or f"UGE 嗅探媒体 ({host})"
    safe_base = sanitize_filename(clean_title[:56])

    variants: list[MediaVariant] = []
    audio_extract_url: str | None = None
    seen: set[str] = set()

    for idx, s in enumerate(streams, start=1):
        s_url = str(s.get("url") or "").strip()
        if not s_url.startswith(("http://", "https://")) or s_url in seen:
            continue
        try:
            validate_public_url(s_url)
        except ValueError:
            continue
        seen.add(s_url)

        ext, kind_label, is_hls, is_audio = _classify_stream(s_url, str(s.get("content_type") or ""))
        page, stream = urlparse(page_url), urlparse(s_url)
        same_origin = (page.scheme, page.netloc) == (stream.scheme, stream.netloc)
        hdrs = {k: v for k, v in base_headers.items() if k.lower() != "cookie" or same_origin}
        if not same_origin:
            hdrs["Referer"] = f"{page.scheme}://{page.netloc}/"
        if isinstance(s.get("headers"), dict):
            for hk in ("referer", "user-agent", "origin", "cookie"):
                for k, v in s["headers"].items():
                    if hk in {"cookie", "referer"} and not same_origin:
                        continue
                    if k.lower() == hk and v:
                        hdrs[k] = str(v)

        filesize = s.get("size") if isinstance(s.get("size"), int) else None
        tok = register_proxy_token(
            s_url,
            headers=hdrs,
            filename=f"{safe_base}_{idx}.{ext}",
            content_type="audio/mpeg" if ext == "mp3" else f"video/{ext}",
            is_hls=is_hls,
            meta_title=clean_title,
            meta_author=host,
        )
        variants.append(
            MediaVariant(
                id=f"uge_{idx}",
                label=f"#{idx} {kind_label}",
                format=ext,
                quality="HLS" if is_hls else ("Audio" if is_audio else "Direct"),
                filesize=filesize,
                is_audio_only=is_audio,
                download_url=f"/api/v1/stream?token={tok}",
            )
        )
        if audio_extract_url is None and not is_audio:
            audio_extract_url = f"/api/v1/audio?token={tok}"

    if not variants:
        raise RuntimeError("UGE 未在该页面捕获到可下载的 mp4 / m3u8 / 音频流（若页面需要登录，建议使用 OmniDown 浏览器扩展在已登录标签页点击「UGE 嗅探流」）")

    media = ExtractedMedia(
        task_id=task_id,
        platform=platform,
        platform_label=f"{PLATFORM_LABELS.get(platform, host)} · UGE",
        source_url=page_url,
        resolved_url=page_url,
        title=clean_title,
        author=host,
        cover_url=f"/api/v1/thumb?token={cover_token}" if cover_token else None,
        media_kind="audio" if all(v.is_audio_only for v in variants) else "video",
        variants=variants,
        subtitles=[],
        gallery=[],
        audio_extract_url=audio_extract_url,
        extractor_engine=engine,
        created_at=datetime.now(timezone.utc).isoformat(),
        raw_metadata={"sniffed_count": len(variants), "host": host},
    )
    register_task_media(media)
    return media


def import_uge_streams(req: UgeImportRequest) -> ExtractedMedia:
    validate_public_url(req.page_url)
    hdrs: dict[str, str] = {
        "User-Agent": (req.user_agent or _DESKTOP_UA).strip(),
        "Referer": req.page_url,
    }
    if req.cookie and req.cookie.strip():
        hdrs["Cookie"] = req.cookie.strip()

    stream_dicts = [{"url": u.strip()} for u in req.streams if u and u.strip()]
    return build_uge_extracted_media(
        page_url=req.page_url,
        title=req.title,
        streams=stream_dicts,
        base_headers=hdrs,
        engine="uge_browser_extension",
    )


async def sniff_webpage_media(
    url: str,
    cookies: dict[str, str] | None = None,
    wait_ms: int = 3500,
    mobile: bool = False,
) -> ExtractedMedia:
    """Headless Playwright User-Guided Extraction (UGE) media stream sniffer."""
    validate_public_url(url)
    from playwright.async_api import async_playwright

    platform = detect_platform(url)
    cookie_str = get_cookie(platform, cookies)
    ua = _MOBILE_UA if mobile else _DESKTOP_UA

    captured: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    cover_token: str | None = None
    page_title = ""
    final_url = url

    def _record(candidate_url: str, content_type: str = "", req_headers: dict[str, str] | None = None, size: int | None = None) -> None:
        if not candidate_url or not candidate_url.startswith(("http://", "https://")):
            return
        if candidate_url in seen_urls or _IGNORE_RE.search(candidate_url):
            return
        ct = (content_type or "").lower()
        is_media_ct = (
            ct.startswith(("video/", "audio/"))
            or "mpegurl" in ct
            or "dash+xml" in ct
        )
        if is_media_ct or _MEDIA_URL_RE.search(candidate_url):
            # Ignore tiny tracking pixels (< 8 KB) unless HLS manifest
            if size is not None and size < 8192 and "mpegurl" not in ct and ".m3u8" not in candidate_url.lower():
                return
            seen_urls.add(candidate_url)
            captured.append(
                {
                    "url": candidate_url,
                    "content_type": ct,
                    "headers": dict(req_headers or {}),
                    "size": size,
                }
            )

    async with async_playwright() as p:
        pw_proxy = playwright_proxy_config()
        launch_kw: dict[str, Any] = {"headless": True, "channel": "chromium", "args": ["--no-sandbox"]}
        if pw_proxy:
            launch_kw["proxy"] = pw_proxy
        browser = await p.chromium.launch(**launch_kw)
        try:
            context = await browser.new_context(
                user_agent=ua,
                viewport={"width": 390, "height": 844} if mobile else {"width": 1280, "height": 760},
                is_mobile=mobile,
                has_touch=mobile,
            )
            if cookie_str:
                ck_list = build_playwright_cookies(cookie_str, platform, url)
                if ck_list:
                    await context.add_cookies(ck_list)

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
                try:
                    ct = resp.headers.get("content-type", "")
                    cl_raw = resp.headers.get("content-length")
                    cl = int(cl_raw) if cl_raw and cl_raw.isdigit() else None
                    req_hdrs = await resp.request.all_headers()
                    _record(resp.url, ct, req_hdrs, cl)
                except Exception:
                    pass

            page.on("response", _on_response)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=16000)
            except Exception:
                if ssrf_blocked:
                    raise ValueError(ssrf_blocked[0])
                raise
            if ssrf_blocked:
                raise ValueError(ssrf_blocked[0])
            final_url = page.url or url
            validate_public_url(final_url)

            # Attempt gentle play trigger on HTML5 video elements to provoke lazy stream requests
            try:
                await page.evaluate(
                    """() => {
                        document.querySelectorAll('video').forEach(v => {
                            v.muted = true;
                            const p = v.play();
                            if (p && p.catch) p.catch(() => {});
                        });
                    }"""
                )
            except Exception:
                pass

            await page.wait_for_timeout(wait_ms)
            page_title = await page.title()

            # Inspect DOM <video>/<audio>/<source> & og:video meta tags
            dom_urls = await page.evaluate(
                """() => {
                    const out = [];
                    document.querySelectorAll('video, audio, video source, audio source').forEach(el => {
                        const u = el.currentSrc || el.src;
                        if (u && u.startsWith('http')) out.push(u);
                    });
                    document.querySelectorAll('meta[property="og:video"], meta[property="og:video:url"], meta[property="og:video:secure_url"]').forEach(m => {
                        if (m.content && m.content.startsWith('http')) out.push(m.content);
                    });
                    return out;
                }"""
            )
            for du in dom_urls or []:
                _record(str(du), "video/mp4", {"Referer": final_url, "User-Agent": ua})

            # Capture preview screenshot so user can visually verify what UGE loaded
            try:
                fd, shot_path = tempfile.mkstemp(prefix="omnidown_uge_shot_", suffix=".jpg")
                os.close(fd)
                await page.screenshot(path=shot_path, type="jpeg", quality=72)
                cover_token = register_proxy_token(
                    f"localfile://{shot_path}",
                    headers={},
                    filename="uge_preview.jpg",
                    content_type="image/jpeg",
                )
            except Exception:
                pass
        finally:
            await browser.close()

    base_hdrs = {"User-Agent": ua, "Referer": final_url}
    if cookie_str:
        base_hdrs["Cookie"] = cookie_str

    return build_uge_extracted_media(
        page_url=final_url,
        title=page_title,
        streams=captured,
        base_headers=base_hdrs,
        cover_token=cover_token,
        engine="uge_playwright_sniffer",
    )

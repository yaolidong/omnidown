from __future__ import annotations

import asyncio
import html as html_lib
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from curl_cffi.requests import AsyncSession

from app.cookies import get_cookie
from app.extract_errors import ClassifiedExtractError, classify_extract_error
from app.extractors.member_identity import member_id
from app.extractors.page_state import decode_state
from app.extractors.universal_ytdlp import extract_with_ytdlp
from app.models import ExtractedMedia, GalleryImage, MediaVariant
from app.proxy import register_proxy_token, register_task_media
from app.sanitizer import (
    PLATFORM_LABELS,
    get_outbound_proxy,
    safe_session_get,
    sanitize_filename,
    validate_public_url,
)

_WEIXIN_DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_WEIXIN_REFERER = "https://mp.weixin.qq.com/"
_WEIXIN_COOKIE_DOMAINS = ("mp.weixin.qq.com", "weixin.qq.com")

WEIXIN_CHANNELS_UNSUPPORTED = (
    "微信视频号受微信端到端加密流保护，无法通过公开链接匿名下载"
)
WEIXIN_ARTICLE_CHANNELS_ONLY = (
    "该公众号文章仅内嵌了微信视频号卡片，受加密流保护，无法通过文章链接直接下载"
)
WEIXIN_CAPTCHA = "微信公众号触发了环境验证，暂时无法解析"
WEIXIN_GONE = "微信公众号文章已被删除或无法查看"

_CHANNELS_HOSTS = ("channels.weixin.qq.com", "finder.video.qq.com")
_MP_VID_RE = re.compile(r"\bwxv_\d{12,24}\b")
_QQ_IFRAME_VID_RE = re.compile(
    r"https?://v\.qq\.com/(?:iframe/(?:player|preview|txp_player)\.html|txp/iframe/player\.html|x/(?:page|cover)/)[^\"'<> \n]*?[?&]vid=([A-Za-z0-9]{8,20})",
    re.IGNORECASE,
)
_VOICE_TAG_RE = re.compile(r"<mpvoice\b([^>]*)>", re.IGNORECASE)
_VOICE_ID_RE = re.compile(r'voice_encode_fileid\s*=\s*["\']([A-Za-z0-9_\-=+/]+)["\']')
_VOICE_NAME_RE = re.compile(r'name\s*=\s*["\']([^"\']+)["\']')
_IMG_TAG_RE = re.compile(r"<img\b([^>]*)>", re.IGNORECASE)
_ATTR_DATA_SRC_RE = re.compile(r'\bdata-src\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_ATTR_SRC_RE = re.compile(r'\bsrc\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_ATTR_WIDTH_RE = re.compile(r'\bdata-w\s*=\s*["\']?(\d+)', re.IGNORECASE)
_ATTR_RATIO_RE = re.compile(r'\bdata-ratio\s*=\s*["\']?([0-9.]+)', re.IGNORECASE)
_MPVIDEO_URL_RE = re.compile(
    r"https?:(?:/|\\/)*(?:/|\\/)mpvideo\.qpic\.cn[^\"'<>\s)]+",
    re.IGNORECASE,
)
_FINDER_MARKERS = (
    "mp-common-videosnap",
    "data-finder-feed-id",
    "finder_feed_id",
    "js_wx_follow_nickname",
    "wx_channels_video",
)
_CAPTCHA_MARKERS = (
    "wappoc_appmsgcaptcha",
    "环境异常",
    "完成验证后即可继续访问",
    "访问过于频繁",
)
_GONE_MARKERS = (
    "该内容已被发布者删除",
    "此内容因违规无法查看",
    "该公众号已迁移",
    "此内容已被投诉且经审核涉嫌侵权",
    "内容已被作者删除",
    "此账号已被屏蔽",
)


def is_weixin_channels_url(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if any(host == d or host.endswith("." + d) for d in _CHANNELS_HOSTS):
        return True
    if host.endswith("weixin.qq.com") and any(
        seg in parts.path.lower() for seg in ("/finder/", "/channels/", "/web/pages/feed")
    ):
        return True
    return False


def _unescape_wx_str(raw: str) -> str:
    if not raw:
        return ""
    text = raw.strip()
    # WeChat JS strings frequently use \x26amp; / \x26 / \x27 / \x22 / \/
    text = re.sub(
        r"\\x([0-9a-fA-F]{2})",
        lambda m: chr(int(m.group(1), 16)),
        text,
    )
    text = text.replace(r"\/", "/")
    text = html_lib.unescape(text)
    # Sometimes WeChat double-encodes &amp;amp;
    if "&amp;" in text:
        text = html_lib.unescape(text)
    return text.strip()


def _normalize_url(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = _unescape_wx_str(str(raw))
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    elif cleaned.startswith("http://"):
        cleaned = "https://" + cleaned[len("http://") :]
    return cleaned if cleaned.startswith("https://") else None


def _extract_meta(html: str, prop: str) -> str | None:
    patterns = (
        rf'<meta[^>]+property=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']*)["\']',
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+property=["\']{re.escape(prop)}["\']',
        rf'<meta[^>]+name=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']*)["\']',
    )
    for pat in patterns:
        m = re.search(pat, html, re.IGNORECASE)
        if m and m.group(1).strip():
            return _unescape_wx_str(m.group(1))
    return None


def _extract_js_var(html: str, var_name: str) -> str | None:
    patterns = (
        rf'\bvar\s+{re.escape(var_name)}\s*=\s*(?:JsDecode\(\s*)?["\']([^"\']+)["\']',
        rf'\b{re.escape(var_name)}\s*[:=]\s*["\']([^"\']+)["\']',
    )
    for pat in patterns:
        m = re.search(pat, html)
        if m and m.group(1).strip():
            val = _unescape_wx_str(m.group(1))
            if val:
                return val
    return None


def _extract_article_context(html: str, url: str) -> dict[str, str]:
    qs = parse_qs(urlsplit(url).query)
    biz = (qs.get("__biz") or [""])[0] or (_extract_js_var(html, "biz") or "")
    mid = (qs.get("mid") or qs.get("appmsgid") or [""])[0] or (_extract_js_var(html, "mid") or "")
    idx = (qs.get("idx") or [""])[0] or (_extract_js_var(html, "idx") or "")
    title = (
        _extract_js_var(html, "msg_title")
        or _extract_meta(html, "og:title")
        or _extract_meta(html, "twitter:title")
        or ""
    )
    if not title:
        m_title = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
        if m_title:
            title = _unescape_wx_str(re.sub(r"\s+", " ", m_title.group(1)))
    author = (
        _extract_js_var(html, "nickname")
        or _extract_js_var(html, "profile_nickname")
        or _extract_meta(html, "og:article:author")
        or ""
    )
    if not author:
        m_author = re.search(r'id=["\']js_name["\'][^>]*>(.*?)</a>', html, re.IGNORECASE | re.DOTALL)
        if m_author:
            author = _unescape_wx_str(re.sub(r"<[^>]+>", "", m_author.group(1)))
    cover = _normalize_url(
        _extract_js_var(html, "msg_cdn_url")
        or _extract_meta(html, "og:image")
        or _extract_meta(html, "twitter:image")
    )
    return {
        "biz": biz.strip(),
        "mid": mid.strip(),
        "idx": idx.strip() or "1",
        "title": title.strip(),
        "author": author.strip(),
        "cover": cover or "",
    }


def _extract_balanced_bracket(text: str, start: int) -> str | None:
    if start < 0 or start >= len(text) or text[start] not in "[{":
        return None
    open_ch = text[start]
    close_ch = "]" if open_ch == "[" else "}"
    depth = 0
    in_str: str | None = None
    escaped = False
    for pos in range(start, len(text)):
        ch = text[pos]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
        elif ch in ('"', "'"):
            in_str = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start : pos + 1]
    return None


def _decode_wx_js_block(raw: str) -> Any:
    """Decode WeChat SSR JS objects/arrays that mix single quotes, \\x26 escapes, and unquoted keys."""
    if not raw:
        return None
    # Fast path for standard JSON or JS literal
    wrapped = raw if raw.startswith("{") else f'{{"items":{raw}}}'
    fast = decode_state(wrapped)
    if fast is not None:
        return fast if raw.startswith("{") else fast.get("items")

    # Normalize WeChat JS syntax: JsDecode('...'), single-quoted strings, unquoted keys, * 1 numeric coercions
    cleaned = re.sub(r"JsDecode\(\s*(['\"])(.*?)\1\s*\)", lambda m: json.dumps(_unescape_wx_str(m.group(2))), raw)
    cleaned = re.sub(r"\s*\*\s*1\b", "", cleaned)
    cleaned = re.sub(r"\s*\|\|\s*['\"]{2}", "", cleaned)

    # Convert single-quoted JS strings to double-quoted JSON strings safely
    out: list[str] = []
    i = 0
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        if ch == '"':
            j = i + 1
            while j < n:
                if cleaned[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cleaned[j] == '"':
                    j += 1
                    break
                j += 1
            out.append(cleaned[i:j])
            i = j
        elif ch == "'":
            j = i + 1
            buf: list[str] = []
            while j < n:
                if cleaned[j] == "\\" and j + 1 < n:
                    nxt = cleaned[j + 1]
                    if nxt == "x" and j + 3 < n and re.fullmatch(r"[0-9a-fA-F]{2}", cleaned[j + 2 : j + 4]):
                        buf.append(chr(int(cleaned[j + 2 : j + 4], 16)))
                        j += 4
                        continue
                    if nxt == "'":
                        buf.append("'")
                    elif nxt == '"':
                        buf.append('"')
                    elif nxt == "/":
                        buf.append("/")
                    elif nxt == "n":
                        buf.append("\n")
                    elif nxt == "t":
                        buf.append("\t")
                    elif nxt == "\\":
                        buf.append("\\")
                    else:
                        buf.append(nxt)
                    j += 2
                    continue
                if cleaned[j] == "'":
                    j += 1
                    break
                buf.append(cleaned[j])
                j += 1
            out.append(json.dumps("".join(buf)))
            i = j
        else:
            out.append(ch)
            i += 1
    normalized = "".join(out)
    # Quote unquoted JS object keys outside strings
    normalized = re.sub(
        r'"(?:[^"\\]|\\.)*"|(?P<lead>[{,\s])(?P<key>[A-Za-z_$][\w$]*)\s*:',
        lambda m: m.group(0) if m.group(0).startswith('"') else f'{m.group("lead")}"{m.group("key")}":',
        normalized,
    )
    wrapped2 = normalized if normalized.startswith("{") else f'{{"items":{normalized}}}'
    parsed = decode_state(wrapped2)
    if parsed is None:
        return None
    return parsed if raw.startswith("{") else parsed.get("items")


def _quality_label(width: int | None, height: int | None, wording: str = "", format_id: Any = None) -> tuple[str, str]:
    short_edge = min(width, height) if (width and height) else (height or width)
    if short_edge and short_edge >= 2160:
        q = "2160p"
    elif short_edge:
        q = f"{short_edge}p"
    elif wording:
        q = wording
    else:
        q = "HD"
    suffix = f" ({wording})" if wording and wording.lower() not in q.lower() else ""
    if not suffix and format_id:
        suffix = f" (f{format_id})"
    return q, f"{q} MP4{suffix}"


def _extract_ssr_video_groups(html: str) -> dict[str, list[dict[str, Any]]]:
    """Extract embedded native mpvideo stream groups keyed by video ID from WeChat SSR HTML."""
    groups: dict[str, list[dict[str, Any]]] = {}
    seen_urls: set[str] = set()

    def _add_stream(vid: str, item: dict[str, Any]) -> None:
        raw_url = item.get("url") or item.get("video_url") or item.get("play_url")
        url = _normalize_url(raw_url)
        if not url or url in seen_urls:
            return
        seen_urls.add(url)
        width = _to_int(item.get("width"))
        height = _to_int(item.get("height"))
        filesize = _to_int(item.get("filesize") or item.get("file_size"))
        duration_ms = _to_int(item.get("duration_ms"))
        duration_sec = None
        if duration_ms:
            duration_sec = round(duration_ms / 1000.0, 2)
        elif _to_int(item.get("duration")):
            duration_sec = float(_to_int(item.get("duration")) or 0)
        entry = {
            "url": url,
            "width": width,
            "height": height,
            "filesize": filesize,
            "duration": duration_sec,
            "format_id": item.get("format_id"),
            "wording": str(item.get("video_quality_wording") or "").strip(),
            "title": _unescape_wx_str(str(item.get("title") or "")),
            "cover": _normalize_url(item.get("cover") or item.get("cover_url")),
        }
        groups.setdefault(vid, []).append(entry)

    # 1. Inspect known WeChat SSR containers: videoPageInfos / __mpVideoTransInfo / mp_video_trans_info
    container_patterns = (
        r"window\.__mpVideoTransInfo\s*=\s*",
        r"var\s+videoPageInfos\s*=\s*",
        r"video_page_infos\s*[:=]\s*",
        r"mp_video_trans_info\s*[:=]\s*",
    )
    fallback_idx = 0
    for pat in container_patterns:
        for m in re.finditer(pat, html):
            block = _extract_balanced_bracket(html, m.end())
            if not block:
                continue
            decoded = _decode_wx_js_block(block)
            if not decoded:
                continue
            items = decoded if isinstance(decoded, list) else [decoded]
            for obj in items:
                if not isinstance(obj, dict):
                    continue
                vid = str(obj.get("video_id") or obj.get("vid") or "").strip()
                trans_list = obj.get("mp_video_trans_info") or obj.get("url_info")
                if isinstance(trans_list, list) and trans_list:
                    key = vid or f"ssr_{fallback_idx}"
                    fallback_idx += 1
                    for stream in trans_list:
                        if isinstance(stream, dict):
                            merged = {
                                **stream,
                                "title": stream.get("title") or obj.get("title") or "",
                                "cover": stream.get("cover") or obj.get("cover_url") or obj.get("cover"),
                            }
                            _add_stream(key, merged)
                elif obj.get("url"):
                    key = vid or f"ssr_{fallback_idx}"
                    _add_stream(key, obj)

    # 2. Direct regex fallback for inline mpvideo.qpic.cn URLs when JS syntax is heavily obfuscated
    if not groups:
        seen_raw: set[str] = set()
        for m in _MPVIDEO_URL_RE.finditer(html):
            url = _normalize_url(m.group(0))
            if not url or url in seen_raw:
                continue
            seen_raw.add(url)
            vid_qs = (parse_qs(urlsplit(url).query).get("vid") or [""])[0]
            key = vid_qs or "ssr_direct"
            _add_stream(key, {"url": url})

    return groups


def _to_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = int(float(str(val).strip()))
        return parsed if parsed > 0 else None
    except (TypeError, ValueError):
        return None


def _extract_mp_vids(html: str, url: str) -> list[str]:
    vids: list[str] = []
    qs_vid = (parse_qs(urlsplit(url).query).get("vid") or [""])[0].strip()
    if qs_vid.startswith("wxv_"):
        vids.append(qs_vid)
    for m in _MP_VID_RE.finditer(html):
        vid = m.group(0)
        if vid not in vids:
            vids.append(vid)
    return vids


def _extract_qq_vids(html: str) -> list[str]:
    vids: list[str] = []
    for m in _QQ_IFRAME_VID_RE.finditer(html):
        vid = m.group(1)
        if vid and vid not in vids:
            vids.append(vid)
    return vids


def _extract_voices(html: str) -> list[tuple[str, str]]:
    voices: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in _VOICE_TAG_RE.finditer(html):
        attrs = m.group(1)
        id_m = _VOICE_ID_RE.search(attrs)
        if not id_m:
            continue
        vid = id_m.group(1).strip()
        if not vid or vid in seen:
            continue
        seen.add(vid)
        name_m = _VOICE_NAME_RE.search(attrs)
        name = _unescape_wx_str(name_m.group(1)) if name_m else f"公众号语音_{len(voices) + 1}"
        voices.append((vid, name))
    return voices


def _extract_article_images(html: str) -> list[str]:
    body_match = re.search(
        r'id=["\']js_content["\'][^>]*>(.*?)(?:<div[^>]+id=["\'](?:js_tags|js_pc_qr_code|content_bottom_area)["\']|</section>\s*</div>\s*</div>)',
        html,
        re.IGNORECASE | re.DOTALL,
    )
    scope = body_match.group(1) if body_match else html
    images: list[str] = []
    seen: set[str] = set()
    for m in _IMG_TAG_RE.finditer(scope):
        attrs = m.group(1)
        url_m = _ATTR_DATA_SRC_RE.search(attrs) or _ATTR_SRC_RE.search(attrs)
        if not url_m:
            continue
        img_url = _normalize_url(url_m.group(1))
        if not img_url or "mmbiz.qpic.cn" not in urlsplit(img_url).netloc.lower():
            continue
        # Skip tiny decorative icons/spacers
        w_m = _ATTR_WIDTH_RE.search(attrs)
        if w_m and int(w_m.group(1)) < 120:
            continue
        if img_url not in seen:
            seen.add(img_url)
            images.append(img_url)
    return images


def _sort_streams(streams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def _rank(s: dict[str, Any]) -> tuple[int, int, int]:
        w = s.get("width") or 0
        h = s.get("height") or 0
        short_edge = min(w, h) if (w and h) else max(w, h)
        return (short_edge, s.get("filesize") or 0, _to_int(s.get("format_id")) or 0)

    return sorted(streams, key=_rank, reverse=True)


async def _fetch_mp_video_play_url(
    session: AsyncSession,
    vid: str,
    *,
    biz: str,
    mid: str,
    idx: str,
    headers: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    params: dict[str, str] = {
        "action": "get_mp_video_play_url",
        "preview": "0",
        "vid": vid,
    }
    if biz:
        params["__biz"] = biz
    if mid:
        params["mid"] = mid
    if idx:
        params["idx"] = idx
    api_url = f"https://mp.weixin.qq.com/mp/videoplayer?{urlencode(params)}"
    resp = await safe_session_get(
        session,
        api_url,
        headers=headers,
        allowed_cookie_domains=_WEIXIN_COOKIE_DOMAINS,
        validator=validate_public_url,
        timeout=15,
    )
    if resp.status_code >= 400:
        return [], {}
    try:
        payload = resp.json()
    except Exception:
        return [], {}
    if not isinstance(payload, dict):
        return [], {}
    url_info = payload.get("url_info") or []
    if not isinstance(url_info, list):
        return [], {}
    meta = {
        "title": _unescape_wx_str(str(payload.get("title") or "")),
        "cover": _normalize_url(payload.get("cover")) or "",
    }
    streams: list[dict[str, Any]] = []
    for item in url_info:
        if not isinstance(item, dict):
            continue
        stream_url = _normalize_url(item.get("url"))
        if not stream_url:
            continue
        dur_ms = _to_int(item.get("duration_ms"))
        streams.append(
            {
                "url": stream_url,
                "width": _to_int(item.get("width")),
                "height": _to_int(item.get("height")),
                "filesize": _to_int(item.get("filesize")),
                "duration": round(dur_ms / 1000.0, 2) if dur_ms else None,
                "format_id": item.get("format_id"),
                "wording": str(item.get("video_quality_wording") or "").strip(),
                "title": meta["title"],
                "cover": meta["cover"],
            }
        )
    return streams, meta


def build_media_from_weixin_article(
    *,
    source_url: str,
    resolved_url: str,
    context: dict[str, str],
    video_groups: dict[str, list[dict[str, Any]]],
    voices: list[tuple[str, str]] | None = None,
    images: list[str] | None = None,
    extra_variants: list[MediaVariant] | None = None,
    engine: str = "weixin_mp_article",
) -> ExtractedMedia | None:
    task_id = uuid.uuid4().hex[:16]
    title = context.get("title") or ""
    author = context.get("author") or "微信公众号"
    cover_raw = context.get("cover") or None

    # Fill title/cover from first video metadata if article meta is sparse
    for streams in video_groups.values():
        for s in streams:
            if not title and s.get("title"):
                title = s["title"]
            if not cover_raw and s.get("cover"):
                cover_raw = s["cover"]
    title = title or f"微信公众号内容_{task_id[:8]}"
    safe_base = sanitize_filename(f"{author}_{title[:40]}")
    stream_headers = {
        "User-Agent": _WEIXIN_DESKTOP_UA,
        "Referer": _WEIXIN_REFERER,
    }

    variants: list[MediaVariant] = []
    gallery: list[GalleryImage] = []
    audio_extract_url: str | None = None
    duration_seconds: float | None = None
    multi_video = len(video_groups) > 1

    for v_idx, (vid_key, raw_streams) in enumerate(video_groups.items(), start=1):
        ordered = _sort_streams(raw_streams)
        if not ordered:
            continue
        vid_member = member_id("video", f"weixin:{vid_key}", vid_key) if multi_video else None
        for s_idx, s in enumerate(ordered):
            q, base_label = _quality_label(
                s.get("width"),
                s.get("height"),
                s.get("wording", ""),
                s.get("format_id"),
            )
            label = f"视频 {v_idx} · {base_label}" if multi_video else base_label
            fname = (
                f"{safe_base}_v{v_idx:02d}_{q}.mp4"
                if multi_video
                else f"{safe_base}_{q}.mp4"
            )
            if duration_seconds is None and s.get("duration"):
                duration_seconds = float(s["duration"])
            vtok = register_proxy_token(
                s["url"],
                headers=stream_headers,
                filename=fname,
                content_type="video/mp4",
                meta_title=title,
                meta_author=author,
                meta_description=(context.get("desc") or context.get("description") or title or "")[:2000] or None,
                cover_target_url=cover_raw,
                duration_seconds=s.get("duration") or duration_seconds,
                platform="weixin",
                source_page_url=source_url,
            )
            variants.append(
                MediaVariant(
                    member_id=vid_member,
                    id=f"wx_v{v_idx}_{s_idx}",
                    label=label,
                    format="mp4",
                    quality=q,
                    width=s.get("width"),
                    height=s.get("height"),
                    filesize=s.get("filesize"),
                    download_url=f"/api/v1/stream?token={vtok}",
                )
            )
            if audio_extract_url is None:
                audio_extract_url = f"/api/v1/audio?token={vtok}"

    for extra in extra_variants or ():
        variants.append(extra)

    for a_idx, (voice_id, voice_name) in enumerate(voices or (), start=1):
        voice_url = f"https://res.wx.qq.com/voice/getvoice?mediaid={voice_id}"
        atok = register_proxy_token(
            voice_url,
            headers=stream_headers,
            filename=f"{sanitize_filename(voice_name or f'{safe_base}_audio_{a_idx}')}.mp3",
            content_type="audio/mpeg",
            meta_title=voice_name or title,
            meta_author=author,
            cover_target_url=cover_raw,
            platform="weixin",
            source_page_url=source_url,
        )
        variants.append(
            MediaVariant(
                member_id=member_id("audio", voice_url, voice_id),
                id=f"wx_voice_{a_idx}",
                label=f"公众号音频 · {voice_name[:30]} (MP3)",
                format="mp3",
                quality="Audio",
                is_audio_only=True,
                download_url=f"/api/v1/stream?token={atok}",
            )
        )

    cover_url: str | None = None
    if cover_raw:
        ctok = register_proxy_token(
            cover_raw,
            headers=stream_headers,
            filename=f"{safe_base}_cover.jpg",
            content_type="image/jpeg",
        )
        cover_url = f"/api/v1/thumb?token={ctok}"

    # Expose article images as gallery when no video streams exist
    has_video = any(not v.is_audio_only for v in variants)
    if not has_video and images:
        for idx, img_url in enumerate(images, start=1):
            ptok = register_proxy_token(
                img_url,
                headers=stream_headers,
                filename=f"{safe_base}_{idx:02d}.jpg",
                content_type="image/jpeg",
                platform="weixin",
                source_page_url=source_url,
            )
            gallery.append(
                GalleryImage(
                    member_id=member_id("image", img_url),
                    index=idx,
                    preview_url=f"/api/v1/thumb?token={ptok}",
                    download_url=f"/api/v1/stream?token={ptok}",
                )
            )
            if cover_url is None:
                cover_url = f"/api/v1/thumb?token={ptok}"

    if not variants and not gallery:
        return None

    if has_video:
        media_kind = "video"
    elif variants and all(v.is_audio_only for v in variants) and not gallery:
        media_kind = "audio"
    else:
        media_kind = "gallery"

    media = ExtractedMedia(
        task_id=task_id,
        platform="weixin",
        platform_label=PLATFORM_LABELS["weixin"],
        source_url=source_url,
        resolved_url=resolved_url,
        title=title,
        author=author,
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
            "video_count": len(video_groups),
            "voice_count": len(voices or ()),
            "image_count": len(gallery),
        },
    )
    register_task_media(media)
    return media


def parse_weixin_article_html(
    html: str,
    source_url: str,
    resolved_url: str,
    *,
    extra_video_groups: dict[str, list[dict[str, Any]]] | None = None,
    extra_variants: list[MediaVariant] | None = None,
) -> ExtractedMedia | None:
    context = _extract_article_context(html, resolved_url)
    video_groups = _extract_ssr_video_groups(html)
    for vid, streams in (extra_video_groups or {}).items():
        if streams:
            bucket = video_groups.setdefault(vid, [])
            for s in streams:
                if not any(existing["url"] == s["url"] for existing in bucket):
                    bucket.append(s)
    voices = _extract_voices(html)
    images = _extract_article_images(html)
    return build_media_from_weixin_article(
        source_url=source_url,
        resolved_url=resolved_url,
        context=context,
        video_groups=video_groups,
        voices=voices,
        images=images,
        extra_variants=extra_variants,
    )


async def extract_weixin(url: str, cookies: dict[str, str] | None = None) -> ExtractedMedia:
    validate_public_url(url)
    if is_weixin_channels_url(url):
        raise ClassifiedExtractError(WEIXIN_CHANNELS_UNSUPPORTED, url)

    cookie = get_cookie("weixin", cookies)
    headers: dict[str, str] = {
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": _WEIXIN_REFERER,
    }
    if cookie:
        headers["Cookie"] = cookie

    proxy = get_outbound_proxy()
    session_kw: dict[str, Any] = {"impersonate": "chrome"}
    if proxy:
        session_kw["proxy"] = proxy

    parts = urlsplit(url)
    qs = parse_qs(parts.query)
    direct_vid = (qs.get("vid") or [""])[0].strip()

    async with AsyncSession(**session_kw) as session:
        # Direct /mp/videoplayer link with wxv_ vid
        if parts.path.rstrip("/") == "/mp/videoplayer" and direct_vid.startswith("wxv_"):
            streams, meta = await _fetch_mp_video_play_url(
                session,
                direct_vid,
                biz=(qs.get("__biz") or [""])[0],
                mid=(qs.get("mid") or [""])[0],
                idx=(qs.get("idx") or ["1"])[0],
                headers=headers,
            )
            if streams:
                media = build_media_from_weixin_article(
                    source_url=url,
                    resolved_url=url,
                    context={"title": meta.get("title", ""), "author": "微信公众号", "cover": meta.get("cover", "")},
                    video_groups={direct_vid: streams},
                    engine="weixin_mp_videoplayer",
                )
                if media:
                    return media

        resp = await safe_session_get(
            session,
            url,
            headers=headers,
            allowed_cookie_domains=_WEIXIN_COOKIE_DOMAINS,
            validator=validate_public_url,
            timeout=18,
        )
        resolved_url = str(resp.url)
        validate_public_url(resolved_url)
        if is_weixin_channels_url(resolved_url):
            raise ClassifiedExtractError(WEIXIN_CHANNELS_UNSUPPORTED, resolved_url)
        if resp.status_code >= 400:
            error, _ = classify_extract_error("weixin", f"HTTP {resp.status_code}", resolved_url)
            raise ClassifiedExtractError(error, resolved_url)

        html = resp.text or ""
        if any(marker in html for marker in _CAPTCHA_MARKERS):
            raise ClassifiedExtractError(WEIXIN_CAPTCHA, resolved_url)
        if any(marker in html for marker in _GONE_MARKERS):
            raise ClassifiedExtractError(WEIXIN_GONE, resolved_url)

        context = _extract_article_context(html, resolved_url)
        video_groups = _extract_ssr_video_groups(html)
        mp_vids = _extract_mp_vids(html, resolved_url)

        # Fetch missing wxv_ play URLs via official mp/videoplayer JSON endpoint
        missing_vids = [vid for vid in mp_vids if vid not in video_groups]
        if missing_vids:
            tasks = [
                _fetch_mp_video_play_url(
                    session,
                    vid,
                    biz=context["biz"],
                    mid=context["mid"],
                    idx=context["idx"],
                    headers=headers,
                )
                for vid in missing_vids[:12]
            ]
            fetched = await asyncio.gather(*tasks, return_exceptions=True)
            for vid, res in zip(missing_vids[:12], fetched):
                if isinstance(res, Exception):
                    continue
                streams, meta = res
                if streams:
                    video_groups[vid] = streams
                    if not context["title"] and meta.get("title"):
                        context["title"] = meta["title"]
                    if not context["cover"] and meta.get("cover"):
                        context["cover"] = meta["cover"]

    # Resolve embedded Tencent Video (v.qq.com) iframes if present
    extra_variants: list[MediaVariant] = []
    qq_vids = _extract_qq_vids(html)
    for q_idx, qvid in enumerate(qq_vids[:4], start=1):
        try:
            qq_media = await extract_with_ytdlp(
                f"https://v.qq.com/x/page/{qvid}.html",
                platform="universal",
                cookies=cookies,
            )
            for v in qq_media.variants:
                extra_variants.append(
                    v.model_copy(
                        update={
                            "id": f"wx_qq_{q_idx}_{v.id}",
                            "label": f"腾讯视频 · {v.label}",
                        }
                    )
                )
        except Exception:
            continue

    voices = _extract_voices(html)
    images = _extract_article_images(html)
    has_finder_card = any(marker in html for marker in _FINDER_MARKERS)

    # If the article embeds a WeChat Channels card with no downloadable video/audio,
    # surface that exact explanation instead of silently returning decorative images.
    if not video_groups and not extra_variants and not voices and has_finder_card:
        raise ClassifiedExtractError(WEIXIN_ARTICLE_CHANNELS_ONLY, resolved_url)

    media = build_media_from_weixin_article(
        source_url=url,
        resolved_url=resolved_url,
        context=context,
        video_groups=video_groups,
        voices=voices,
        images=images,
        extra_variants=extra_variants,
        engine="weixin_mp_article",
    )
    if media:
        return media

    raise ClassifiedExtractError("该微信公众号文章中未找到可下载的视频、音频或高清配图", resolved_url)

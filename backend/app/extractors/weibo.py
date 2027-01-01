from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from app.extractors.member_identity import member_id
from app.cookies import get_cookie
from app.extractors.universal_ytdlp import extract_with_ytdlp
from app.models import ExtractedMedia, GalleryImage, MediaVariant
from app.proxy import _extract_token_from_url, register_proxy_token, register_task_media
from app.sanitizer import (
    PLATFORM_LABELS,
    build_safe_async_client,
    sanitize_filename,
    validate_public_url,
)
from app.storage import is_archived

_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)
_DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

_FID_RE = re.compile(r"(1034:[0-9a-fA-F]{16,40})")
_DETAIL_ID_RE = re.compile(r"/(?:detail|status)/([A-Za-z0-9]+)")
_USER_BID_RE = re.compile(r"weibo\.com/\d+/([A-Za-z0-9]+)")


def extract_weibo_refs(url: str) -> tuple[str | None, str | None]:
    """Return (status_id_or_bid, tv_fid) from a Weibo URL."""
    fid: str | None = None
    m_fid = _FID_RE.search(url)
    if m_fid:
        fid = m_fid.group(1)
    else:
        qs = parse_qs(urlparse(url).query)
        if qs.get("fid"):
            fid = qs["fid"][0]

    m_det = _DETAIL_ID_RE.search(url)
    if m_det:
        return m_det.group(1), fid
    m_bid = _USER_BID_RE.search(url)
    if m_bid and m_bid.group(1).lower() not in ("profile", "home", "tv"):
        return m_bid.group(1), fid
    return None, fid


def _clean_html_text(raw: str) -> str:
    no_tags = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", no_tags).strip()


def parse_weibo_mobile_status(
    payload: dict[str, Any],
    source_url: str,
    resolved_url: str,
) -> ExtractedMedia | None:
    """Parse m.weibo.cn/statuses/show or render_data status JSON into multi-bitrate video or gallery."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return None

    mid = str(data.get("id") or data.get("mid") or uuid.uuid4().hex[:12])
    user = data.get("user") or {}
    author = str(user.get("screen_name") or "微博博主").strip()
    raw_text = _clean_html_text(str(data.get("text") or data.get("raw_text") or ""))
    page_info = data.get("page_info") if isinstance(data.get("page_info"), dict) else {}
    fallback_title = str(page_info.get("content2") or page_info.get("page_title") or f"微博作品 {mid}").strip()
    title = (raw_text or fallback_title)[:90]

    task_id = uuid.uuid4().hex[:16]
    safe_base = sanitize_filename(f"{author}_{title[:40]}")
    cdn_headers = {
        "User-Agent": _MOBILE_UA,
        "Referer": "https://m.weibo.cn/",
    }

    variants: list[MediaVariant] = []
    gallery: list[GalleryImage] = []
    seen_urls: set[str] = set()
    duration_seconds: float | None = None

    page_pic_early = page_info.get("page_pic")
    raw_cover_early = str(
        page_pic_early.get("url") if isinstance(page_pic_early, dict) else (page_pic_early or "")
    ).strip()
    cover_for_tokens = raw_cover_early if raw_cover_early.startswith("http") else None
    wb_desc = (raw_text or fallback_title or "")[:2000] or None

    media_info = page_info.get("media_info") if isinstance(page_info.get("media_info"), dict) else {}
    if media_info:
        if isinstance(media_info.get("duration"), (int, float)):
            duration_seconds = round(float(media_info["duration"]), 2)

        # 1. Rich multi-bitrate playback_list (4K / 2K / 1080p / 720p)
        for item in media_info.get("playback_list") or []:
            if not isinstance(item, dict):
                continue
            pinfo = item.get("play_info") if isinstance(item.get("play_info"), dict) else item
            u = str(pinfo.get("url") or "").strip()
            if not u.startswith("http") or u in seen_urls:
                continue
            seen_urls.add(u)
            h = pinfo.get("height") if isinstance(pinfo.get("height"), int) else None
            w = pinfo.get("width") if isinstance(pinfo.get("width"), int) else None
            q = str(pinfo.get("quality_desc") or (f"{h}p" if h else "HD")).strip()
            mime = str(pinfo.get("mime") or "video/mp4")
            if "audio" in mime:
                atok = register_proxy_token(
                    u,
                    headers=cdn_headers,
                    filename=f"{safe_base}.m4a",
                    content_type="audio/mp4",
                    meta_title=title,
                    meta_author=author,
                    platform="weibo",
                    source_page_url=source_url,
                )
                variants.append(
                    MediaVariant(
                        id=f"wb_aud_{len(variants) + 1}",
                        label="微博原生音频 M4A",
                        format="m4a",
                        quality="Audio",
                        is_audio_only=True,
                        download_url=f"/api/v1/stream?token={atok}",
                    )
                )
                continue

            tok = register_proxy_token(
                u,
                headers=cdn_headers,
                filename=f"{safe_base}_{q}.mp4",
                content_type="video/mp4",
                meta_title=title,
                meta_author=author,
                meta_description=wb_desc,
                cover_target_url=cover_for_tokens,
                duration_seconds=duration_seconds,
                platform="weibo",
                source_page_url=source_url,
            )
            variants.append(
                MediaVariant(
                    id=f"wb_pb_{len(variants) + 1}",
                    label=f"{q} 无水印 MP4",
                    format="mp4",
                    quality=q,
                    width=w,
                    height=h,
                    filesize=pinfo.get("size") if isinstance(pinfo.get("size"), int) else None,
                    bitrate=pinfo.get("bitrate") if isinstance(pinfo.get("bitrate"), int) else None,
                    download_url=f"/api/v1/stream?token={tok}",
                )
            )

        # 2. Classic stream_url_hd / mp4_720p_mp4 fields
        urls_dict = page_info.get("urls") if isinstance(page_info.get("urls"), dict) else {}
        for label_key, u_val in list(urls_dict.items()) + [
            ("720p", media_info.get("mp4_720p_mp4")),
            ("HD", media_info.get("mp4_hd_mp4")),
            ("HD", media_info.get("stream_url_hd")),
            ("SD", media_info.get("stream_url")),
        ]:
            u = str(u_val or "").strip()
            if not u.startswith("http") or u in seen_urls:
                continue
            seen_urls.add(u)
            tok = register_proxy_token(
                u,
                headers=cdn_headers,
                filename=f"{safe_base}_{label_key}.mp4",
                content_type="video/mp4",
                meta_title=title,
                meta_author=author,
                meta_description=wb_desc,
                cover_target_url=cover_for_tokens,
                duration_seconds=duration_seconds,
                platform="weibo",
                source_page_url=source_url,
            )
            variants.append(
                MediaVariant(
                    id=f"wb_st_{len(variants) + 1}",
                    label=f"{label_key} 无水印 MP4",
                    format="mp4",
                    quality=str(label_key),
                    download_url=f"/api/v1/stream?token={tok}",
                )
            )

    # 3. Multi-Photo Gallery & LivePhoto support
    pics = data.get("pics")
    if isinstance(pics, list) and pics:
        for idx, pic in enumerate(pics, start=1):
            if not isinstance(pic, dict):
                continue
            large = pic.get("large") if isinstance(pic.get("large"), dict) else {}
            orig_u = str(large.get("url") or pic.get("url") or "").strip()
            prev_u = str(pic.get("url") or orig_u).strip()
            if not orig_u.startswith("http"):
                continue
            ptok = register_proxy_token(
                prev_u, headers=cdn_headers, filename=f"{safe_base}_{idx:02d}_thumb.jpg", content_type="image/jpeg"
            )
            dtok = register_proxy_token(
                orig_u,
                headers=cdn_headers,
                filename=f"{safe_base}_{idx:02d}.jpg",
                content_type="image/jpeg",
                platform="weibo",
                source_page_url=source_url,
            )
            live_url: str | None = None
            raw_live = str(pic.get("videoSrc") or "").strip()
            if raw_live.startswith("http"):
                ltok = register_proxy_token(
                    raw_live,
                    headers=cdn_headers,
                    filename=f"{safe_base}_{idx:02d}_live.mp4",
                    content_type="video/mp4",
                    platform="weibo",
                    source_page_url=source_url,
                )
                live_url = f"/api/v1/stream?token={ltok}"

            gallery.append(
                GalleryImage(
                    member_id=member_id("image", orig_u, pic.get("pid")),
                    index=idx,
                    preview_url=f"/api/v1/thumb?token={ptok}",
                    download_url=f"/api/v1/stream?token={dtok}",
                    live_video_url=live_url,
                )
            )

    if not variants and not gallery:
        return None

    page_pic = page_info.get("page_pic")
    raw_cover = (
        str(page_pic.get("url") if isinstance(page_pic, dict) else (page_pic or "")).strip()
    )
    cover_url: str | None = None
    if raw_cover.startswith("http"):
        ctok = register_proxy_token(
            raw_cover, headers=cdn_headers, filename=f"{safe_base}_cover.jpg", content_type="image/jpeg"
        )
        cover_url = f"/api/v1/thumb?token={ctok}"
    elif gallery:
        cover_url = gallery[0].preview_url

    first_vid_tok = next(
        (_extract_token_from_url(v.download_url) for v in variants if not v.is_audio_only),
        None,
    )
    media_kind = "gallery" if (gallery and not variants) else "video"
    media = ExtractedMedia(
        task_id=task_id,
        platform="weibo",
        platform_label=PLATFORM_LABELS["weibo"],
        source_url=source_url,
        resolved_url=resolved_url,
        title=title,
        author=author,
        cover_url=cover_url,
        duration_seconds=duration_seconds,
        media_kind=media_kind,
        variants=variants,
        gallery=gallery,
        audio_extract_url=f"/api/v1/audio?token={first_vid_tok}" if first_vid_tok else None,
        gif_convert_url=f"/api/v1/gif?token={first_vid_tok}" if first_vid_tok else None,
        zip_download_url=f"/api/v1/zip?task_id={task_id}" if gallery else None,
        already_downloaded=is_archived("weibo", source_url, mid),
        extractor_engine="weibo_mobile_api",
        created_at=datetime.now(timezone.utc).isoformat(),
        raw_metadata={"mid": mid},
    )
    register_task_media(media)
    return media


async def _fetch_weibo_tv_component(fid: str, source_url: str, cookie_str: str | None) -> ExtractedMedia | None:
    api_url = f"https://weibo.com/tv/api/component?page=/tv/show/{fid}"
    headers = {
        "User-Agent": _DESKTOP_UA,
        "Referer": f"https://weibo.com/tv/show/{fid}",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }
    if cookie_str:
        headers["Cookie"] = cookie_str
    form_data = {"data": json.dumps({"Component_Play_Playinfo": {"oid": fid}})}
    try:
        async with build_safe_async_client(timeout=12.0) as client:
            resp = await client.post(api_url, headers=headers, data=form_data)
            if resp.status_code != 200:
                return None
            payload = resp.json()
    except Exception:
        return None

    comp = ((payload.get("data") or {}).get("Component_Play_Playinfo")) or {}
    urls_map = comp.get("urls")
    if not isinstance(urls_map, dict) or not urls_map:
        return None

    author = str(comp.get("author") or "微博视频").strip()
    title = _clean_html_text(str(comp.get("title") or comp.get("text") or f"微博视频 {fid}"))[:90]
    dur = float(comp["duration"]) if isinstance(comp.get("duration"), (int, float)) else None
    safe_base = sanitize_filename(f"{author}_{title[:40]}")
    cdn_headers = {"User-Agent": _DESKTOP_UA, "Referer": "https://weibo.com/"}

    tv_desc = _clean_html_text(str(comp.get("text") or comp.get("title") or ""))[:2000] or None
    tv_cover_raw = str(comp.get("cover_image") or "").strip()
    if tv_cover_raw.startswith("//"):
        tv_cover_raw = f"https:{tv_cover_raw}"
    tv_cover = tv_cover_raw if tv_cover_raw.startswith("http") else None

    variants: list[MediaVariant] = []
    for q_label, raw_u in urls_map.items():
        u = str(raw_u or "").strip()
        if u.startswith("//"):
            u = f"https:{u}"
        if not u.startswith("http"):
            continue
        tok = register_proxy_token(
            u,
            headers=cdn_headers,
            filename=f"{safe_base}_{q_label}.mp4",
            content_type="video/mp4",
            meta_title=title,
            meta_author=author,
            meta_description=tv_desc,
            cover_target_url=tv_cover,
            duration_seconds=dur,
            platform="weibo",
            source_page_url=source_url,
        )
        variants.append(
            MediaVariant(
                id=f"wb_tv_{len(variants) + 1}",
                label=f"{q_label} MP4",
                format="mp4",
                quality=str(q_label),
                download_url=f"/api/v1/stream?token={tok}",
            )
        )

    if not variants:
        return None

    raw_cover = str(comp.get("cover_image") or "").strip()
    if raw_cover.startswith("//"):
        raw_cover = f"https:{raw_cover}"
    cover_url = None
    if raw_cover.startswith("http"):
        ctok = register_proxy_token(
            raw_cover, headers=cdn_headers, filename=f"{safe_base}_cover.jpg", content_type="image/jpeg"
        )
        cover_url = f"/api/v1/thumb?token={ctok}"

    first_tok = _extract_token_from_url(variants[0].download_url)
    task_id = uuid.uuid4().hex[:16]
    media = ExtractedMedia(
        task_id=task_id,
        platform="weibo",
        platform_label=PLATFORM_LABELS["weibo"],
        source_url=source_url,
        resolved_url=f"https://weibo.com/tv/show/{fid}",
        title=title,
        author=author,
        cover_url=cover_url,
        duration_seconds=dur,
        media_kind="video",
        variants=variants,
        audio_extract_url=f"/api/v1/audio?token={first_tok}" if first_tok else None,
        gif_convert_url=f"/api/v1/gif?token={first_tok}" if first_tok else None,
        already_downloaded=is_archived("weibo", source_url, fid),
        extractor_engine="weibo_tv_component",
        created_at=datetime.now(timezone.utc).isoformat(),
        raw_metadata={"fid": fid},
    )
    register_task_media(media)
    return media


async def extract_weibo(url: str, cookies: dict[str, str] | None = None) -> ExtractedMedia:
    validate_public_url(url)
    cookie_str = get_cookie("weibo", cookies)
    resolved_url = url
    status_id, fid = extract_weibo_refs(url)

    if not status_id and not fid:
        async with build_safe_async_client(timeout=10.0) as client:
            resp = await client.get(url, headers={"User-Agent": _MOBILE_UA})
            resolved_url = str(resp.url)
            validate_public_url(resolved_url)
            status_id, fid = extract_weibo_refs(resolved_url)

    if status_id:
        hdrs = {
            "User-Agent": _MOBILE_UA,
            "Referer": f"https://m.weibo.cn/detail/{status_id}",
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
        }
        if cookie_str:
            hdrs["Cookie"] = cookie_str
        try:
            async with build_safe_async_client(timeout=12.0) as client:
                resp = await client.get(f"https://m.weibo.cn/statuses/show?id={status_id}", headers=hdrs)
                if resp.status_code == 200:
                    parsed = parse_weibo_mobile_status(resp.json(), url, resolved_url)
                    if parsed:
                        return parsed
        except Exception:
            pass

    if fid:
        tv_media = await _fetch_weibo_tv_component(fid, url, cookie_str)
        if tv_media:
            return tv_media

    try:
        return await extract_with_ytdlp(resolved_url, platform="weibo", cookies=cookies)
    except Exception as exc:
        raise RuntimeError(
            f"微博作品解析失败（如遇访客限制，请在设置中导入微博 Cookie 或使用浏览器扩展）：{exc}"
        ) from exc

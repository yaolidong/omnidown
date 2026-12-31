from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from app.extractors.member_identity import member_id
from app.cookies import get_cookie
from app.extractors.universal_ytdlp import extract_with_ytdlp
from app.models import ExtractedMedia, GalleryImage, MediaVariant
from app.proxy import register_proxy_token, register_task_media
from app.sanitizer import (
    PLATFORM_LABELS,
    build_safe_async_client,
    sanitize_filename,
    validate_public_url,
)
from app.storage import is_archived

_DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)
_PHOTO_ID_RE = re.compile(r"/(?:short-video|photo|fw/photo)/([A-Za-z0-9_-]{8,32})")


def extract_kuaishou_photo_id(url: str) -> str | None:
    m = _PHOTO_ID_RE.search(url)
    if m:
        return m.group(1)
    q = re.search(r"[?&]photoId=([A-Za-z0-9_-]{8,32})", url)
    return q.group(1) if q else None


def _extract_balanced_json(html: str, marker: str) -> dict[str, Any] | None:
    idx = html.find(marker)
    if idx < 0:
        return None
    start = html.find("{", idx + len(marker))
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for pos in range(start, min(len(html), start + 1_500_000)):
        ch = html[pos]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                raw = html[start : pos + 1]
                raw = re.sub(r"\bundefined\b", "null", raw)
                try:
                    obj = json.loads(raw)
                    return obj if isinstance(obj, dict) else None
                except json.JSONDecodeError:
                    return None
    return None


def _is_hls_url(url: str) -> bool:
    path = urlparse(url.strip()).path.lower()
    return path.endswith(".m3u8") or path.endswith(".m3u")


def _normalize_cdn_url(u: str, domain_host: str = "") -> str:
    u = u.strip()
    if u.startswith("//"):
        return f"https:{u}"
    if u.startswith("/"):
        host = domain_host.lstrip("/") or "txmov2.a.kwimgs.com"
        if not host.startswith("http"):
            host = f"https://{host}"
        return f"{host.rstrip('/')}{u}"
    return u


def parse_kuaishou_page_data(
    html_or_state: str | dict[str, Any],
    source_url: str,
    resolved_url: str,
) -> ExtractedMedia | None:
    """Parse Kuaishou __APOLLO_STATE__ or INIT_STATE into watermark-free video or gallery."""
    state: dict[str, Any] | None = None
    if isinstance(html_or_state, dict):
        state = html_or_state
    else:
        for marker in ("window.__APOLLO_STATE__", "window.INIT_STATE", "window.__INITIAL_STATE__"):
            state = _extract_balanced_json(html_or_state, marker)
            if state:
                break

    if not state:
        return None

    # Search for VisionVideoDetailPhoto / photo node inside Apollo cache or INIT_STATE
    photo_node: dict[str, Any] | None = None
    author_name = "快手创作者"
    atlas_node: dict[str, Any] | None = None

    def _walk(node: Any) -> None:
        nonlocal photo_node, author_name, atlas_node
        if isinstance(node, dict):
            if (
                photo_node is None
                and any(k in node for k in ("photoUrl", "mainMvUrls", "photoH265Url", "manifest"))
                and ("caption" in node or "duration" in node or "id" in node)
            ):
                photo_node = node
            if atlas_node is None and isinstance(node.get("list"), list) and "cdn" in node:
                atlas_node = node
            if author_name == "快手创作者" and isinstance(node.get("name"), str):
                tname = str(node.get("__typename") or "")
                if "Author" in tname or "user" in tname.lower() or "headerUrl" in node:
                    author_name = node["name"].strip() or author_name
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for el in node:
                _walk(el)

    _walk(state)
    if not photo_node and not atlas_node:
        return None

    pnode = photo_node or {}
    photo_id = str(pnode.get("id") or extract_kuaishou_photo_id(resolved_url) or uuid.uuid4().hex[:12])
    title = str(pnode.get("caption") or pnode.get("title") or f"快手作品 {photo_id}").strip()
    title = (title.splitlines()[0] if title else f"快手作品 {photo_id}")[:90]
    if isinstance(pnode.get("userName"), str) and pnode["userName"].strip():
        author_name = pnode["userName"].strip()

    duration_ms = pnode.get("duration")
    duration_seconds = (
        round(float(duration_ms) / 1000.0, 2)
        if isinstance(duration_ms, (int, float)) and duration_ms > 200
        else (float(duration_ms) if isinstance(duration_ms, (int, float)) else None)
    )

    task_id = uuid.uuid4().hex[:16]
    safe_base = sanitize_filename(f"{author_name}_{title[:40]}")
    headers = {"User-Agent": _DESKTOP_UA, "Referer": "https://www.kuaishou.com/"}

    direct_variants: list[MediaVariant] = []
    hls_variants: list[MediaVariant] = []
    gallery: list[GalleryImage] = []
    seen_urls: set[str] = set()

    # 1. Multi-bitrate adaptationSet representations (1080p / 720p clean streams)
    manifest = pnode.get("manifest") or pnode.get("videoResource") or {}
    if isinstance(manifest, dict):
        adapt_set = manifest.get("adaptationSet") or ((manifest.get("h264") or {}).get("adaptationSet")) or []
        if isinstance(adapt_set, list):
            for aset in adapt_set:
                reps = aset.get("representation") if isinstance(aset, dict) else None
                if not isinstance(reps, list):
                    continue
                reps_sorted = sorted(
                    [r for r in reps if isinstance(r, dict)],
                    key=lambda r: (r.get("height") or 0, r.get("avgBitrate") or 0),
                    reverse=True,
                )
                for r in reps_sorted:
                    u = str(r.get("url") or "").strip()
                    if not u.startswith("http") or u in seen_urls:
                        continue
                    seen_urls.add(u)
                    hls = _is_hls_url(u)
                    h = r.get("height")
                    w = r.get("width")
                    q = f"{h}p" if h else (str(r.get("qualityLabel") or "HD"))
                    tok = register_proxy_token(
                        u,
                        headers=headers,
                        filename=f"{safe_base}_{q}.mp4",
                        content_type="video/mp4",
                        is_hls=hls,
                        meta_title=title,
                        meta_author=author_name,
                        duration_seconds=duration_seconds,
                        platform="kuaishou",
                        source_page_url=source_url,
                    )
                    bucket = hls_variants if hls else direct_variants
                    bucket.append(
                        MediaVariant(
                            id=f"ks_rep_{len(direct_variants) + len(hls_variants) + 1}",
                            label=f"{q} 无水印 {'HLS' if hls else 'MP4'}",
                            format="mp4",
                            quality=q,
                            width=w,
                            height=h,
                            bitrate=r.get("avgBitrate"),
                            download_url=f"/api/v1/stream?token={tok}",
                        )
                    )

    # 2. Direct photoUrl / photoH265Url / mainMvUrls
    for key, tag_label in (
        ("photoUrl", "无水印原画 MP4"),
        ("photoH265Url", "无水印 H.265 MP4"),
    ):
        raw_u = str(pnode.get(key) or "").strip()
        if raw_u.startswith("http") and raw_u not in seen_urls:
            seen_urls.add(raw_u)
            hls = _is_hls_url(raw_u)
            h = pnode.get("height") if isinstance(pnode.get("height"), int) else None
            w = pnode.get("width") if isinstance(pnode.get("width"), int) else None
            q = f"{h}p" if h else "HD"
            tok = register_proxy_token(
                raw_u,
                headers=headers,
                filename=f"{safe_base}_{q}.mp4",
                content_type="video/mp4",
                is_hls=hls,
                meta_title=title,
                meta_author=author_name,
                duration_seconds=duration_seconds,
                platform="kuaishou",
                source_page_url=source_url,
            )
            bucket = hls_variants if hls else direct_variants
            bucket.append(
                MediaVariant(
                    id=f"ks_{key}",
                    label=f"{q} {tag_label}",
                    format="mp4",
                    quality=q,
                    width=w,
                    height=h,
                    vcodec="hevc" if "265" in key else "h264",
                    download_url=f"/api/v1/stream?token={tok}",
                )
            )

    for mv in pnode.get("mainMvUrls") or []:
        if isinstance(mv, dict):
            u = str(mv.get("url") or "").strip()
            if u.startswith("http") and u not in seen_urls:
                seen_urls.add(u)
                hls = _is_hls_url(u)
                h = pnode.get("height") if isinstance(pnode.get("height"), int) else None
                w = pnode.get("width") if isinstance(pnode.get("width"), int) else None
                q = f"{h}p" if h else "HD"
                tok = register_proxy_token(
                    u,
                    headers=headers,
                    filename=f"{safe_base}_{q}.mp4",
                    content_type="video/mp4",
                    is_hls=hls,
                    meta_title=title,
                    meta_author=author_name,
                    duration_seconds=duration_seconds,
                    platform="kuaishou",
                    source_page_url=source_url,
                )
                bucket = hls_variants if hls else direct_variants
                bucket.append(
                    MediaVariant(
                        id=f"ks_mv_{len(direct_variants) + len(hls_variants) + 1}",
                        label=f"{q} 高清无水印 MP4" if not hls else f"{q} 无水印 HLS",
                        format="mp4",
                        quality=q,
                        width=w,
                        height=h,
                        download_url=f"/api/v1/stream?token={tok}",
                    )
                )

    variants = direct_variants + hls_variants

    # 3. Atlas image gallery notes
    if atlas_node:
        cdns = atlas_node.get("cdn") or []
        cdn_host = str(cdns[0]) if isinstance(cdns, list) and cdns else "tx2.a.kwimgs.com"
        for idx, rel_path in enumerate(atlas_node.get("list") or [], start=1):
            full_img = _normalize_cdn_url(str(rel_path), cdn_host)
            if full_img.startswith("http"):
                ptok = register_proxy_token(
                    full_img,
                    headers=headers,
                    filename=f"{safe_base}_{idx:02d}.jpg",
                    content_type="image/jpeg",
                    platform="kuaishou",
                    source_page_url=source_url,
                )
                gallery.append(
                    GalleryImage(
                        member_id=member_id("image", full_img),
                        index=idx,
                        preview_url=f"/api/v1/thumb?token={ptok}",
                        download_url=f"/api/v1/stream?token={ptok}",
                    )
                )

    if not variants and not gallery:
        return None

    raw_cover = str(pnode.get("coverUrl") or "").strip()
    if not raw_cover and isinstance(pnode.get("coverUrls"), list) and pnode["coverUrls"]:
        first_c = pnode["coverUrls"][0]
        raw_cover = str(first_c.get("url") if isinstance(first_c, dict) else first_c).strip()

    cover_url: str | None = None
    if raw_cover.startswith("http"):
        ctok = register_proxy_token(
            raw_cover, headers=headers, filename=f"{safe_base}_cover.jpg", content_type="image/jpeg"
        )
        cover_url = f"/api/v1/thumb?token={ctok}"
    elif gallery:
        cover_url = gallery[0].preview_url

    first_vtok = None
    if variants:
        from app.proxy import _extract_token_from_url

        first_vtok = _extract_token_from_url(variants[0].download_url)

    media_kind = "gallery" if (gallery and not variants) else "video"
    media = ExtractedMedia(
        task_id=task_id,
        platform="kuaishou",
        platform_label=PLATFORM_LABELS["kuaishou"],
        source_url=source_url,
        resolved_url=resolved_url,
        title=title,
        author=author_name,
        cover_url=cover_url,
        duration_seconds=duration_seconds,
        media_kind=media_kind,
        variants=variants,
        gallery=gallery,
        audio_extract_url=f"/api/v1/audio?token={first_vtok}" if first_vtok else None,
        gif_convert_url=f"/api/v1/gif?token={first_vtok}" if first_vtok else None,
        zip_download_url=f"/api/v1/zip?task_id={task_id}" if gallery else None,
        already_downloaded=is_archived("kuaishou", source_url, photo_id),
        extractor_engine="kuaishou_apollo_state",
        created_at=datetime.now(timezone.utc).isoformat(),
        raw_metadata={"photo_id": photo_id},
    )
    register_task_media(media)
    return media


async def extract_kuaishou(url: str, cookies: dict[str, str] | None = None) -> ExtractedMedia:
    validate_public_url(url)
    cookie_str = get_cookie("kuaishou", cookies)
    resolved_url = url
    last_failure = ""

    for ua in (_DESKTOP_UA, _MOBILE_UA):
        hdrs = {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        if cookie_str:
            hdrs["Cookie"] = cookie_str
        try:
            async with build_safe_async_client(timeout=14.0) as client:
                resp = await client.get(resolved_url, headers=hdrs)
                resolved_url = str(resp.url)
                validate_public_url(resolved_url)
                if resp.status_code < 400 and resp.text:
                    parsed = parse_kuaishou_page_data(resp.text, url, resolved_url)
                    if parsed:
                        return parsed
                    last_failure = "页面没有作品"
                else:
                    last_failure = f"HTTP {resp.status_code}"
        except ValueError:
            raise
        except Exception as exc:
            last_failure = str(exc) or last_failure

    # Fallback to yt-dlp
    try:
        return await extract_with_ytdlp(resolved_url, platform="kuaishou", cookies=cookies)
    except Exception as exc:
        from app.extract_errors import classify_extract_error, prefer_extract_failure

        detail = prefer_extract_failure("kuaishou", str(exc), last_failure)
        error, _hint = classify_extract_error("kuaishou", detail, resolved_url)
        from app.extract_errors import ClassifiedExtractError

        raise ClassifiedExtractError(error, resolved_url) from exc

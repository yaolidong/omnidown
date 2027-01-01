from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.extractors.page_state import detail_nodes, page_state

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
_PHOTO_ID_RE = re.compile(r"/(?:short-video|photo|fw/photo)/([A-Za-z0-9_-]+)/?$")


def extract_kuaishou_photo_id(url: str) -> str | None:
    parts = urlparse(url)
    match = _PHOTO_ID_RE.search(parts.path)
    if match:
        return match.group(1)
    return parse_qs(parts.query).get("photoId", [None])[0]


def _select_photo(state: dict[str, Any], target: str | None) -> tuple[dict[str, Any], str] | None:
    candidates = []
    authors = []
    # Only these detail slots can identify a photo without a public ID.
    slots = [state, state.get("photo"), state.get("photoInfo")]
    for parent in ("page", "visionVideoDetail", "photoInfo"):
        if isinstance(state.get(parent), dict):
            slots.append(state[parent].get("photo"))
    for key, node in detail_nodes(state):
        if key.startswith(("Author:", "VisionVideoDetailAuthor:")) or key == "author":
            if node.get("name"):
                authors.append(str(node["name"]))
        cache_id = key.split(":", 1)[1] if key.startswith(("Photo:", "VisionVideoDetailPhoto:")) else ""
        public_id = str(node.get("photoId") or "")
        # Mobile INIT_STATE uses a numeric internal photoId. The public ID is
        # the exact photoId parameter in this photo's own share_info string.
        share = node.get('share_info')
        if isinstance(share, str) and share:
            shared_ids = parse_qs(share, keep_blank_values=True).get('photoId')
            if shared_ids is not None:
                if len(shared_ids) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]+', shared_ids[0]):
                    continue
                if public_id and not public_id.isdecimal() and public_id != shared_ids[0]:
                    continue
                public_id = shared_ids[0]
        internal_id = str(node.get("id") or "")
        primary = any(node is slot for slot in slots) or key.startswith("VisionVideoDetailPhoto:")
        if not (primary or cache_id or public_id or (target and internal_id == target)):
            continue
        if not any(k in node for k in ("photoUrl", "photoH265Url", "mainMvUrls", "manifest", "videoResource", "atlas")):
            continue
        # The mobile detail slot can carry only an internal id. A public
        # photoId, when present, is stronger evidence than that internal id.
        if target and public_id and public_id != target:
            continue
        exact = target and target in (public_id, cache_id, internal_id)
        if target and not exact:
            if not primary or any(value.startswith("3x") for value in (internal_id, cache_id)):
                continue
        candidates.append((bool(exact), node))
    if any(exact for exact, _ in candidates):
        candidates = [pair for pair in candidates if pair[0]]
    if len(candidates) != 1:
        return None
    photo = candidates[0][1]
    author = (photo.get("author") or {}).get("name")
    return photo, author or (authors[0] if len(authors) == 1 else "\u5FEB\u624B\u521B\u4F5C\u8005")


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
    target = extract_kuaishou_photo_id(source_url) or extract_kuaishou_photo_id(resolved_url)
    if isinstance(html_or_state, dict):
        selected = _select_photo(html_or_state, target)
    else:
        selected = None
        for marker in ("window.__APOLLO_STATE__", "window.INIT_STATE", "window.__INITIAL_STATE__"):
            state = page_state(html_or_state, marker)
            if state:
                selected = _select_photo(state, target)
                if selected:
                    break
    if not selected:
        return None
    pnode, author_name = selected
    atlas_node = pnode.get("atlas")
    photo_id = str(target or pnode.get("photoId") or pnode.get("id") or uuid.uuid4().hex[:12])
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

    ks_desc = str(pnode.get("caption") or pnode.get("title") or "").strip()[:2000] or None
    ks_cover_early = str(pnode.get("coverUrl") or "").strip()
    if not ks_cover_early and isinstance(pnode.get("coverUrls"), list) and pnode["coverUrls"]:
        fc = pnode["coverUrls"][0]
        ks_cover_early = str(fc.get("url") if isinstance(fc, dict) else fc).strip()
    ks_cover = ks_cover_early if ks_cover_early.startswith("http") else None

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
                        meta_description=ks_desc,
                        cover_target_url=ks_cover,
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
                meta_description=ks_desc,
                cover_target_url=ks_cover,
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
                    meta_description=ks_desc,
                    cover_target_url=ks_cover,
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
            if not isinstance(rel_path, str) or not rel_path.strip():
                continue
            if not rel_path.startswith(("/", "http://", "https://")):
                rel_path = "/" + rel_path
            full_img = _normalize_cdn_url(rel_path, cdn_host)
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
                    # A missing post can still embed playable recommendations.
                    if re.search(r">\s*找不到该作品(?:，为你推荐了热门作品)?\s*<", resp.text):
                        last_failure = "快手作品不存在或链接已失效"
                        continue
                    parsed = parse_kuaishou_page_data(resp.text, url, resolved_url)
                    if parsed:
                        return parsed
                    if not last_failure:
                        last_failure = "页面没有作品"
                else:
                    last_failure = f"HTTP {resp.status_code}"
        except ValueError:
            raise
        except Exception as exc:
            last_failure = str(exc) or last_failure

    if last_failure == "快手作品不存在或链接已失效":
        from app.extract_errors import ClassifiedExtractError

        raise ClassifiedExtractError(last_failure, resolved_url)

    # Fallback to yt-dlp
    try:
        return await extract_with_ytdlp(resolved_url, platform="kuaishou", cookies=cookies)
    except Exception as exc:
        from app.extract_errors import classify_extract_error, prefer_extract_failure

        detail = prefer_extract_failure("kuaishou", str(exc), last_failure)
        error, _hint = classify_extract_error("kuaishou", detail, resolved_url)
        from app.extract_errors import ClassifiedExtractError

        raise ClassifiedExtractError(error, resolved_url) from exc

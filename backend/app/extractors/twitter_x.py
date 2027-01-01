from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

from app.extractors.member_identity import member_id
from app.extractors.universal_ytdlp import extract_with_ytdlp
from app.models import ExtractedMedia, GalleryImage, MediaVariant
from app.proxy import register_proxy_token, register_task_media
from app.sanitizer import (
    PLATFORM_LABELS,
    build_safe_async_client,
    sanitize_filename,
    validate_public_url,
)

_STATUS_RE = re.compile(r"/(?:([^/?#]+)/)?status(?:es)?/(\d+)")
_VIDEO_INDEX_RE = re.compile(r"/status(?:es)?/\d+/video/(\d+)")
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


def parse_tweet_ref(url: str) -> tuple[str | None, str | None]:
    m = _STATUS_RE.search(url)
    if not m:
        return None, None
    user, status_id = m.group(1), m.group(2)
    if user and user.lower() == "i":
        user = "Twitter"
    return user, status_id


def parse_tweet_video_index(url: str) -> int | None:
    m = _VIDEO_INDEX_RE.search(url)
    if not m:
        return None
    idx = int(m.group(1))
    return idx if idx >= 1 else None


def build_media_from_vxtwitter(
    data: dict[str, Any],
    *,
    source_url: str,
    resolved_url: str,
) -> ExtractedMedia:
    task_id = uuid.uuid4().hex[:16]
    text = (data.get("text") or "").strip()
    user_name = (data.get("user_name") or "X User").strip()
    user_handle = (data.get("user_screen_name") or "").strip() or None
    tweet_id = str(data.get("tweetID") or task_id)
    clip_idx = parse_tweet_video_index(source_url) or parse_tweet_video_index(resolved_url)
    base_title = (text.splitlines()[0] if text else f"X Post {tweet_id}")[:82]
    title = f"[视频 #{clip_idx}] {base_title}" if clip_idx else base_title
    safe_suffix = f"_clip{clip_idx}" if clip_idx else ""
    safe_base = sanitize_filename(f"{user_handle or user_name}_{tweet_id}{safe_suffix}")
    headers = {"User-Agent": _UA, "Referer": "https://x.com/"}

    media_extended = list(data.get("media_extended") or [])
    if clip_idx is not None:
        # X uses /video/N for the Nth media item, which may follow photos.
        media_items = [it for it in media_extended if isinstance(it, dict)]
        if clip_idx > len(media_items) or not media_items[clip_idx - 1].get("url"):
            raise ValueError(f"X 视频 #{clip_idx} 不存在")
        chosen = media_items[clip_idx - 1]
        if str(chosen.get("type") or "").lower() not in ("video", "gif"):
            raise ValueError(f"X 第 {clip_idx} 项不是视频")
        media_extended = [chosen]

    variants: list[MediaVariant] = []
    gallery: list[GalleryImage] = []
    cover_url: str | None = None
    audio_extract_url: str | None = None
    gif_convert_url: str | None = None
    duration_seconds: float | None = None

    vid_idx = 0
    img_idx = 0
    for item in media_extended:
        if not isinstance(item, dict):
            continue
        mtype = str(item.get("type") or "").lower()
        murl = str(item.get("url") or "").strip()
        thumb = str(item.get("thumbnail_url") or murl).strip()
        size = item.get("size") or {}
        width = size.get("width")
        height = size.get("height")
        if mtype in ("video", "gif"):
            vid_idx += 1
            millis = item.get("duration_millis")
            clip_duration = round(float(millis) / 1000.0, 2) if millis else None
            if vid_idx == 1:
                duration_seconds = clip_duration
            label_prefix = "GIF 动图 (MP4)" if mtype == "gif" else (f"高清 MP4 #{vid_idx}" if vid_idx > 1 else "高清 MP4")
            q = f"{height}p" if height else "HD"
            vtok = register_proxy_token(
                murl,
                headers=headers,
                filename=f"{safe_base}_{vid_idx}.mp4",
                content_type="video/mp4",
                meta_title=title,
                meta_author=user_name,
                meta_description=(text or "")[:2000] or None,
                cover_target_url=thumb if thumb.startswith("http") else None,
                duration_seconds=clip_duration,
                platform="twitter_x",
                source_page_url=source_url,
            )
            variants.append(
                MediaVariant(
                    member_id=member_id("video", murl, item.get("media_id") or item.get("id_str") or item.get("id")),
                    id=f"x_vx_{vid_idx}",
                    label=f"{q} {label_prefix}",
                    format="mp4",
                    quality=q,
                    width=width,
                    height=height,
                    is_gif_source=(mtype == "gif"),
                    download_url=f"/api/v1/stream?token={vtok}",
                )
            )
            if gif_convert_url is None:
                gif_convert_url = f"/api/v1/gif?token={vtok}"
            if audio_extract_url is None and mtype == "video":
                audio_extract_url = f"/api/v1/audio?token={vtok}"
            if cover_url is None and thumb.startswith("http"):
                ctok = register_proxy_token(
                    thumb, headers=headers, filename=f"{safe_base}_cover.jpg", content_type="image/jpeg"
                )
                cover_url = f"/api/v1/thumb?token={ctok}"
        elif mtype == "image" and murl.startswith("http"):
            img_idx += 1
            orig_url = murl
            if "pbs.twimg.com/media/" in orig_url and "name=" not in orig_url:
                sep = "&" if "?" in orig_url else "?"
                orig_url = f"{orig_url}{sep}name=orig"
            ptok = register_proxy_token(
                murl, headers=headers, filename=f"{safe_base}_{img_idx:02d}.jpg", content_type="image/jpeg"
            )
            dtok = register_proxy_token(
                orig_url,
                headers=headers,
                filename=f"{safe_base}_{img_idx:02d}.jpg",
                content_type="image/jpeg",
                platform="twitter_x",
                source_page_url=source_url,
            )
            gallery.append(
                GalleryImage(
                    member_id=member_id("image", murl, item.get("id_str") or item.get("id")),
                    index=img_idx,
                    preview_url=f"/api/v1/thumb?token={ptok}",
                    download_url=f"/api/v1/stream?token={dtok}",
                )
            )
            if cover_url is None:
                cover_url = f"/api/v1/thumb?token={ptok}"

    from app.storage import is_archived

    media_kind = "video" if variants else "gallery"
    media = ExtractedMedia(
        task_id=task_id,
        platform="twitter_x",
        platform_label=PLATFORM_LABELS["twitter_x"],
        source_url=source_url,
        resolved_url=resolved_url,
        title=title,
        author=user_name,
        author_handle=f"@{user_handle}" if user_handle else None,
        cover_url=cover_url,
        duration_seconds=duration_seconds,
        media_kind=media_kind,
        variants=variants,
        gallery=gallery,
        audio_extract_url=audio_extract_url,
        gif_convert_url=gif_convert_url,
        zip_download_url=f"/api/v1/zip?task_id={task_id}" if gallery else None,
        already_downloaded=is_archived("twitter_x", source_url),
        extractor_engine="twitter_vxtwitter",
        created_at=datetime.now(timezone.utc).isoformat(),
        raw_metadata={
            "tweet_id": tweet_id,
            "likes": data.get("likes"),
            "retweets": data.get("retweets"),
            "replies": data.get("replies"),
            "text": text[:600],
        },
    )
    register_task_media(media)
    return media


async def _fetch_vxtwitter(user: str | None, status_id: str, source_url: str, resolved_url: str) -> ExtractedMedia | None:
    api_headers = {"User-Agent": "OmniDown/1.0 (+https://github.com/yaolidong/omnidown)", "Accept": "application/json"}
    async with build_safe_async_client(timeout=12.0) as client:
        api_url = f"https://api.vxtwitter.com/{user or 'Twitter'}/status/{status_id}"
        try:
            resp = await client.get(api_url, headers=api_headers)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("media_extended"):
                    return build_media_from_vxtwitter(data, source_url=source_url, resolved_url=resolved_url)
        except Exception:
            pass

        # Fallback: fxtwitter public JSON endpoint
        fx_url = f"https://api.fxtwitter.com/{user or 'Twitter'}/status/{status_id}"
        try:
            resp = await client.get(fx_url, headers=api_headers)
            if resp.status_code == 200:
                payload = resp.json()
                tweet = payload.get("tweet") or {}
                media_block = tweet.get("media") or {}
                all_media = media_block.get("all") or []
                if all_media:
                    mapped = {
                        "tweetID": tweet.get("id") or status_id,
                        "text": tweet.get("text") or "",
                        "user_name": (tweet.get("author") or {}).get("name") or "X User",
                        "user_screen_name": (tweet.get("author") or {}).get("screen_name") or user,
                        "likes": tweet.get("likes"),
                        "retweets": tweet.get("retweets"),
                        "replies": tweet.get("replies"),
                        "media_extended": [
                            {
                                "type": "image" if m.get("type") == "photo" else m.get("type"),
                                "id": m.get("id"),
                                "url": m.get("url"),
                                "thumbnail_url": m.get("thumbnail_url") or m.get("url"),
                                "size": {"width": m.get("width"), "height": m.get("height")},
                                "duration_millis": int((m.get("duration") or 0) * 1000) if m.get("duration") else None,
                            }
                            for m in all_media
                            if isinstance(m, dict) and m.get("url")
                        ],
                    }
                    if mapped["media_extended"]:
                        return build_media_from_vxtwitter(mapped, source_url=source_url, resolved_url=resolved_url)
        except Exception:
            pass
    return None


async def extract_twitter_x(url: str, cookies: dict[str, str] | None = None) -> ExtractedMedia:
    validate_public_url(url)
    resolved_url = url
    user, status_id = parse_tweet_ref(url)

    # Expand t.co short links
    if not status_id:
        async with build_safe_async_client(timeout=10.0) as client:
            resp = await client.head(url, headers={"User-Agent": _UA})
            resolved_url = str(resp.url)
            validate_public_url(resolved_url)
            user, status_id = parse_tweet_ref(resolved_url)

    vx_media: ExtractedMedia | None = None
    ytdlp_media: ExtractedMedia | None = None
    vx_err: Exception | None = None
    ytdlp_err: Exception | None = None

    async def _run_vx():
        if not status_id:
            return None
        return await _fetch_vxtwitter(user, status_id, url, resolved_url)

    async def _run_ytdlp():
        return await extract_with_ytdlp(resolved_url, platform="twitter_x", cookies=cookies)

    results = await asyncio.gather(_run_vx(), _run_ytdlp(), return_exceptions=True)
    if isinstance(results[0], ExtractedMedia):
        vx_media = results[0]
    elif isinstance(results[0], Exception):
        vx_err = results[0]

    if isinstance(results[1], ExtractedMedia):
        ytdlp_media = results[1]
    elif isinstance(results[1], Exception):
        ytdlp_err = results[1]

    clip_idx = parse_tweet_video_index(url) or parse_tweet_video_index(resolved_url)
    if clip_idx is not None and vx_media:
        return vx_media

    if clip_idx and clip_idx > 1 and not (ytdlp_media and ytdlp_media.raw_metadata.get("selected_clip") == clip_idx):
        raise ValueError(f"无法确认 X 视频 #{clip_idx}")

    # Prefer yt-dlp multi-bitrate if it yields richer video options, merged with vxtwitter metadata/gallery/extra clips!
    if ytdlp_media and vx_media:
        if len(ytdlp_media.variants) >= len(vx_media.variants) and ytdlp_media.variants:
            # Only append VX siblings when yt-dlp supplied qualities of a single clip.
            if vx_media.variants and ytdlp_media.raw_metadata.get("clip_count", 1) == 1:
                for variant in ytdlp_media.variants:
                    variant.member_id = vx_media.variants[0].member_id
                ytdlp_media.variants.extend(vx_media.variants[1:])
            if not ytdlp_media.gallery and vx_media.gallery:
                ytdlp_media.gallery = vx_media.gallery
                ytdlp_media.zip_download_url = vx_media.zip_download_url
            if not ytdlp_media.cover_url and vx_media.cover_url:
                ytdlp_media.cover_url = vx_media.cover_url
            ytdlp_media.extractor_engine = "twitter_dual_ytdlp+vx"
            register_task_media(ytdlp_media)
            return ytdlp_media
        return vx_media

    if vx_media:
        return vx_media
    if ytdlp_media:
        return ytdlp_media

    raise RuntimeError(
        f"X / Twitter 解析失败（私密/年龄限制推文请在设置中添加 X Cookie）：vx={vx_err}, yt-dlp={ytdlp_err}"
    )

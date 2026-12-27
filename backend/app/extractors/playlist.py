from __future__ import annotations

import asyncio
import os
from typing import Any
from urllib.parse import urlparse

import httpx
import yt_dlp

from app.cookies import get_cookie, write_netscape_cookie_tempfile
from app.extractors.twitter_x import parse_tweet_ref
from app.models import PlaylistEntryItem, PlaylistInspectResponse
from app.sanitizer import detect_platform, validate_public_url


def _normalize_entry_url(entry: dict[str, Any], parent_url: str, extractor_key: str) -> str:
    raw_url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
    if raw_url.startswith(("http://", "https://")):
        return raw_url
    vid_id = str(entry.get("id") or raw_url).strip()
    ek = extractor_key.lower()
    if "youtube" in ek and vid_id:
        return f"https://www.youtube.com/watch?v={vid_id}"
    if "bilibili" in ek and vid_id:
        if vid_id.startswith("BV"):
            return f"https://www.bilibili.com/video/{vid_id}"
        return parent_url
    return parent_url


def _inspect_sync(url: str, cookie_file: str | None, limit: int) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,
        "extract_flat": "in_playlist",
        "playlistend": limit,
        "skip_download": True,
        "geo_bypass": True,
        "socket_timeout": 18,
    }
    if cookie_file:
        opts["cookiefile"] = cookie_file
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("无法读取播放列表或合集信息")
        return info


async def _inspect_twitter_multi(url: str) -> PlaylistInspectResponse | None:
    user, status_id = parse_tweet_ref(url)
    if not status_id:
        return None
    api_headers = {
        "User-Agent": "OmniDown/2.0 (+https://github.com/yaolidong/omnidown)",
        "Accept": "application/json",
    }
    data: dict[str, Any] | None = None
    async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
        try:
            resp = await client.get(
                f"https://api.vxtwitter.com/{user or 'Twitter'}/status/{status_id}",
                headers=api_headers,
            )
            if resp.status_code == 200:
                data = resp.json()
        except Exception:
            data = None

        if not data or not data.get("media_extended"):
            try:
                fx_resp = await client.get(
                    f"https://api.fxtwitter.com/{user or 'Twitter'}/status/{status_id}",
                    headers=api_headers,
                )
                if fx_resp.status_code == 200:
                    tweet = (fx_resp.json() or {}).get("tweet") or {}
                    all_media = ((tweet.get("media") or {}).get("all")) or []
                    data = {
                        "user_name": (tweet.get("author") or {}).get("name") or user or "X User",
                        "text": tweet.get("text") or "",
                        "media_extended": [
                            {
                                "type": m.get("type"),
                                "url": m.get("url"),
                                "thumbnail_url": m.get("thumbnail_url") or m.get("url"),
                                "duration_millis": int((m.get("duration") or 0) * 1000) if m.get("duration") else None,
                            }
                            for m in all_media
                            if isinstance(m, dict)
                        ],
                    }
            except Exception:
                data = None

    if not data:
        return None

    media_ext = [
        m for m in (data.get("media_extended") or []) if isinstance(m, dict) and m.get("type") in ("video", "gif")
    ]
    if len(media_ext) <= 1:
        return None

    author = (data.get("user_name") or user or "X User").strip()
    base_title = ((data.get("text") or "").strip().splitlines() or [f"X Post {status_id}"])[0][:70]
    entries = []
    for idx, m in enumerate(media_ext, start=1):
        dur = round(float(m["duration_millis"]) / 1000.0, 2) if m.get("duration_millis") else None
        entries.append(
            PlaylistEntryItem(
                index=idx,
                id=f"{status_id}_{idx}",
                title=f"[视频 #{idx}] {base_title}",
                url=f"https://x.com/{user or 'i'}/status/{status_id}/video/{idx}",
                duration_seconds=dur,
                thumbnail=m.get("thumbnail_url"),
                uploader=author,
            )
        )
    return PlaylistInspectResponse(
        is_playlist=True,
        playlist_title=base_title,
        uploader=author,
        total_count=len(entries),
        entries=entries,
    )


async def inspect_playlist(
    url: str,
    cookies: dict[str, str] | None = None,
    limit: int = 50,
) -> PlaylistInspectResponse:
    validate_public_url(url)
    platform = detect_platform(url)

    if platform == "twitter_x":
        tw_res = await _inspect_twitter_multi(url)
        if tw_res is not None:
            return tw_res

    cookie_header = get_cookie(platform, cookies) or get_cookie("universal", cookies)
    cookie_file: str | None = None
    try:
        if cookie_header:
            host = urlparse(url).hostname or "example.com"
            parts = host.split(".")
            domain = ".".join(parts[-2:]) if len(parts) >= 2 else host
            cookie_file = write_netscape_cookie_tempfile(cookie_header, domain)

        info = await asyncio.to_thread(_inspect_sync, url, cookie_file, limit)
    finally:
        if cookie_file and os.path.exists(cookie_file):
            try:
                os.unlink(cookie_file)
            except OSError:
                pass

    raw_entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
    extractor_key = str(info.get("extractor_key") or info.get("ie_key") or "")
    playlist_title = (info.get("title") or "播放列表 / 多P合集").strip()
    uploader = (info.get("uploader") or info.get("channel") or "").strip() or None

    if len(raw_entries) <= 1:
        single = raw_entries[0] if raw_entries else info
        item_url = _normalize_entry_url(single, url, extractor_key)
        return PlaylistInspectResponse(
            is_playlist=False,
            playlist_title=playlist_title,
            uploader=uploader,
            total_count=1,
            entries=[
                PlaylistEntryItem(
                    index=1,
                    id=str(single.get("id") or "1"),
                    title=(single.get("title") or playlist_title).strip(),
                    url=item_url,
                    duration_seconds=float(single["duration"]) if single.get("duration") else None,
                    thumbnail=single.get("thumbnail"),
                    uploader=uploader,
                )
            ],
        )

    entries: list[PlaylistEntryItem] = []
    for idx, e in enumerate(raw_entries[:limit], start=1):
        e_url = _normalize_entry_url(e, url, extractor_key)
        thumbs = e.get("thumbnails") or []
        thumb = e.get("thumbnail") or (thumbs[-1].get("url") if thumbs and isinstance(thumbs[-1], dict) else None)
        entries.append(
            PlaylistEntryItem(
                index=idx,
                id=str(e.get("id") or idx),
                title=(e.get("title") or f"第 {idx} 集").strip(),
                url=e_url,
                duration_seconds=float(e["duration"]) if e.get("duration") else None,
                thumbnail=thumb,
                uploader=(e.get("uploader") or e.get("channel") or uploader),
            )
        )

    total = int(info.get("playlist_count") or len(entries))
    return PlaylistInspectResponse(
        is_playlist=True,
        playlist_title=playlist_title,
        uploader=uploader,
        total_count=total,
        entries=entries,
    )

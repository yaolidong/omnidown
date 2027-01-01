from __future__ import annotations

import asyncio
import os
import re
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
import yt_dlp

from app.binaries import resolve_deno
from app.cookies import (
    build_playwright_cookies,
    cookie_domains_for,
    get_cookie,
    write_netscape_cookie_tempfile,
)
from app.extractors.twitter_x import parse_tweet_ref
from app.models import PlaylistEntryItem, PlaylistInspectResponse
from app.sanitizer import (
    build_safe_async_client,
    detect_platform,
    get_explicit_proxy,
    is_xhs_profile,
    validate_public_url,
)
from app.storage import is_archived
from app.uge_browser import uge_browser

_PROFILE_PATTERNS = {
    'douyin': r'/(?:user|collection)/[A-Za-z0-9_-]+',
    'kuaishou': r'/profile/[A-Za-z0-9_-]+',
    'weibo': r'/(?:u/\d+|n/[^/]+)',
    'bilibili': r'/\d+(?:/(?:video|upload/video))?',
    'youtube': r'/(?:@[^/]+|(?:channel|c|user)/[^/]+)(?:/(?:videos|shorts|streams|playlists|featured))?',
}
_WORK_PATHS = {
    'douyin': r'/(?:video|note)/(\d{15,22})',
    'kuaishou': r'/short-video/([A-Za-z0-9_-]{8,32})',
    'xiaohongshu': r'/(?:explore|discovery/item|item)/([0-9a-fA-F]{16,32})',
    'bilibili': r'/video/(BV[0-9A-Za-z]{10})',
}
_WEIBO_UID_RE = re.compile(r'/u/(\d+)/?$')


def is_creator_profile_url(url: str) -> bool:
    parts = urlparse(url)
    platform = detect_platform(url)
    if platform == 'xiaohongshu':
        return is_xhs_profile(url)
    if platform == 'bilibili' and parts.hostname != 'space.bilibili.com':
        return False
    route = _PROFILE_PATTERNS.get(platform)
    return bool(route and re.fullmatch(route, parts.path.rstrip('/'), re.I))


def bilibili_part(query: str) -> int | None:
    """Missing p and p=1 are identical. Reject ambiguous links before deduplication."""
    params = parse_qs(query, keep_blank_values=True)
    if ';' in query or any(k != 'p' and re.fullmatch(r'p(?:\[.*\])?', k.strip(), re.I) for k in params):
        return None
    values = params.get('p', ['1'])
    if len(values) != 1 or not re.fullmatch(r'[0-9]{1,8}', values[0]):
        return None
    return int(values[0]) or None


def _profile_work(profile: str, href: str) -> tuple[str, str] | None:
    """Match a work by platform and complete path, never by a substring of a query."""
    site = detect_platform(profile)
    pattern = _WORK_PATHS.get(site)
    if not pattern or not href or '\\' in href:
        return None
    try:
        parts = urlparse(urljoin(profile, href))
        if (parts.scheme not in ('http', 'https') or parts.username is not None
                or parts.port not in (None, 443 if parts.scheme == 'https' else 80)
                or parts.params or detect_platform(parts.geturl()) != site):
            return None
    except ValueError:
        return None
    path = parts.path.rstrip('/')
    match = re.fullmatch(pattern, path)
    if site == 'xiaohongshu' and not match:
        owner = urlparse(profile).path.rstrip('/')
        match = re.fullmatch(re.escape(owner) + r'/([0-9a-fA-F]{16,32})', path)
        if path == owner:
            query = parse_qs(parts.query)
            ids = set(query.get('note_id', []) + query.get('noteId', []))
            if len(ids) == 1:
                match = re.fullmatch(r'([0-9a-fA-F]{16,32})', ids.pop())
    if not match:
        return None
    return match[1], parts._replace(fragment='').geturl()


def _apply_archive_flags(
    resp: PlaylistInspectResponse,
    *,
    skip_downloaded: bool = False,
) -> PlaylistInspectResponse:
    archived_cnt = 0
    filtered: list[PlaylistEntryItem] = []
    for item in resp.entries:
        plat = detect_platform(item.url)
        done = is_archived(plat, item.url, item.id) or is_archived(plat, item.url, None)
        item.already_downloaded = done
        if done:
            archived_cnt += 1
            if skip_downloaded:
                continue
        filtered.append(item)

    for new_idx, it in enumerate(filtered, start=1):
        it.index = new_idx

    resp.skipped_archived_count = archived_cnt
    resp.entries = filtered
    return resp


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
    deno_bin = resolve_deno()
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,
        "extract_flat": "in_playlist",
        "playlistend": limit,
        "skip_download": True,
        "geo_bypass": True,
        "socket_timeout": 18,
        "js_runtimes": {
            "deno": {"path": deno_bin} if deno_bin else {},
            "node": {},
        },
    }
    if cookie_file:
        opts["cookiefile"] = cookie_file
    proxy = get_explicit_proxy()
    if proxy:
        opts["proxy"] = proxy
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("无法读取播放列表或主页合集信息")
        return info


async def _inspect_twitter_multi(url: str) -> PlaylistInspectResponse | None:
    user, status_id = parse_tweet_ref(url)
    if not status_id:
        return None
    api_headers = {
        "User-Agent": "OmniDown/3.0 (+https://github.com/yaolidong/omnidown)",
        "Accept": "application/json",
    }
    data: dict[str, Any] | None = None
    async with build_safe_async_client(timeout=10.0) as client:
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

    media_all = [m for m in (data.get("media_extended") or []) if isinstance(m, dict)]
    # /video/N is the Nth media item on X, not the Nth video.
    videos = [
        (position, m)
        for position, m in enumerate(media_all, start=1)
        if str(m.get("type") or "").lower() in ("video", "gif")
    ]
    if len(videos) <= 1:
        return None

    author = (data.get("user_name") or user or "X User").strip()
    base_title = ((data.get("text") or "").strip().splitlines() or [f"X Post {status_id}"])[0][:70]
    entries = []
    for idx, (position, m) in enumerate(videos, start=1):
        dur = round(float(m["duration_millis"]) / 1000.0, 2) if m.get("duration_millis") else None
        entries.append(
            PlaylistEntryItem(
                index=idx,
                id=f"{status_id}_{position}",
                title=f"[视频 #{idx}] {base_title}",
                url=f"https://x.com/{user or 'i'}/status/{status_id}/video/{position}",
                duration_seconds=dur,
                thumbnail=m.get("thumbnail_url"),
                uploader=author,
            )
        )
    return PlaylistInspectResponse(
        is_playlist=True,
        source_kind="multi_video",
        playlist_title=base_title,
        uploader=author,
        total_count=len(entries),
        entries=entries,
    )


async def _inspect_weibo_user_profile(url: str, cookie_str: str | None, limit: int) -> PlaylistInspectResponse | None:
    m = _WEIBO_UID_RE.fullmatch(urlparse(url).path)
    if not m:
        return None
    uid = m.group(1)
    hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
        ),
        "Referer": f"https://m.weibo.cn/u/{uid}",
        "Accept": "application/json",
    }
    if cookie_str:
        hdrs["Cookie"] = cookie_str

    try:
        async with build_safe_async_client(timeout=12.0) as client:
            idx_resp = await client.get(
                f"https://m.weibo.cn/api/container/getIndex?type=uid&value={uid}",
                headers=hdrs,
            )
            if idx_resp.status_code != 200:
                return None
            idx_data = (idx_resp.json() or {}).get("data") or {}
            user_info = idx_data.get("userInfo") or {}
            author = str(user_info.get("screen_name") or f"微博用户 {uid}")
            tabs = ((idx_data.get("tabsInfo") or {}).get("tabs")) or []
            weibo_cid = next(
                (str(t.get("containerid")) for t in tabs if isinstance(t, dict) and t.get("tab_type") == "weibo"),
                f"107603{uid}",
            )

            feed_resp = await client.get(
                f"https://m.weibo.cn/api/container/getIndex?type=uid&value={uid}&containerid={weibo_cid}",
                headers=hdrs,
            )
            if feed_resp.status_code != 200:
                return None
            cards = ((feed_resp.json() or {}).get("data") or {}).get("cards") or []
    except Exception:
        return None

    entries: list[PlaylistEntryItem] = []
    for card in cards:
        if not isinstance(card, dict):
            continue
        mblog = card.get("mblog")
        if not isinstance(mblog, dict):
            continue
        pinfo = mblog.get("page_info") if isinstance(mblog.get("page_info"), dict) else {}
        pics = mblog.get("pics") if isinstance(mblog.get("pics"), list) else []
        has_video = bool((pinfo.get("media_info") or {}).get("stream_url") or pinfo.get("type") == "video")
        if not has_video and not pics:
            continue
        mid = str(mblog.get("id") or mblog.get("mid") or "")
        if not mid:
            continue
        clean_t = re.sub(r"<[^>]+>", " ", str(mblog.get("text") or "")).strip()
        clean_t = re.sub(r"\s+", " ", clean_t)[:72] or f"微博作品 {mid}"
        kind_tag = "[视频]" if has_video else f"[图集 {len(pics)}P]"
        entries.append(
            PlaylistEntryItem(
                index=len(entries) + 1,
                id=mid,
                title=f"{kind_tag} {clean_t}",
                url=f"https://m.weibo.cn/detail/{mid}",
                uploader=author,
            )
        )
        if len(entries) >= limit:
            break

    if not entries:
        return None
    return PlaylistInspectResponse(
        is_playlist=True,
        source_kind="profile",
        playlist_title=f"{author} 的微博媒体主页",
        uploader=author,
        total_count=len(entries),
        entries=entries,
    )


async def _scrape_cn_profile_links_playwright(
    url: str,
    cookie_str: str | None,
    limit: int,
) -> PlaylistInspectResponse | None:
    """Headless Playwright fallback to collect work cards from Douyin / Xiaohongshu / Kuaishou creator profiles."""
    platform = detect_platform(url)
    if platform not in _WORK_PATHS or not is_creator_profile_url(url):
        return None

    ua = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )
    async with uge_browser() as browser:
        context = await browser.new_context(service_workers="block", user_agent=ua, viewport={"width": 1366, "height": 900})
        if cookie_str:
            cks = build_playwright_cookies(cookie_str, platform, url)
            if cks:
                await context.add_cookies(cks)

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
            await page.goto(url, wait_until="domcontentloaded", timeout=18000)
        except Exception:
            if ssrf_blocked:
                raise ValueError(ssrf_blocked[0])
            raise
        if ssrf_blocked:
            raise ValueError(ssrf_blocked[0])
        await page.wait_for_timeout(3000)
        # Scroll once to trigger lazy grid rendering
        await page.evaluate("window.scrollBy(0, 900)")
        await page.wait_for_timeout(1200)

        final_url = getattr(page, 'url', None) or url
        if (detect_platform(final_url) != platform
                or urlparse(final_url).path.rstrip('/') != urlparse(url).path.rstrip('/')
                or not is_creator_profile_url(final_url)):
            return None
        page_title = (await page.title()) or "博主主页作品集"
        raw_links = await page.evaluate(
            """() => {
                const items = [];
                document.querySelectorAll('a[href]').forEach(a => {
                    if (a.closest('nav, aside, footer, [role="navigation"], [role="complementary"], [hidden], [aria-hidden="true"]')) return;
                    const href = a.href || '';
                    const txt = (a.innerText || a.getAttribute('title') || '').trim();
                    const img = a.querySelector('img');
                    const thumb = img ? (img.currentSrc || img.src || '') : '';
                    items.push({ href, title: txt, thumb });
                });
                return items;
            }"""
        )

    by_id: dict[str, PlaylistEntryItem] = {}
    for row in raw_links or []:
        if not isinstance(row, dict):
            continue
        candidate = _profile_work(final_url, str(row.get('href') or '').strip())
        if candidate is None:
            continue
        work_id, full_url = candidate
        identity = work_id
        if platform == 'bilibili':
            part = bilibili_part(urlparse(full_url).query)
            if part is None:
                continue
            identity = f'{work_id}:p{part}'
        previous = by_id.get(identity)
        if previous:
            # The image and text cards can link to the same note. Keep a signed
            # share if it appears later, without reordering the author's works.
            if (platform == 'xiaohongshu' and parse_qs(urlparse(full_url).query).get('xsec_token')
                    and not parse_qs(urlparse(previous.url).query).get('xsec_token')):
                previous.url = full_url
            continue
        if len(by_id) >= limit:
            continue
        idx = len(by_id) + 1
        title = re.sub(r'\s+', ' ', str(row.get('title') or '')).strip()
        by_id[identity] = PlaylistEntryItem(
            index=idx, id=work_id, title=title[:72] or f'主页作品 #{idx}',
            url=full_url, thumbnail=str(row.get('thumb') or '') or None,
        )
    entries = list(by_id.values())
    if not entries:
        return None

    return PlaylistInspectResponse(
        is_playlist=True,
        source_kind="profile",
        playlist_title=page_title[:80],
        uploader=None,
        total_count=len(entries),
        entries=entries,
    )


async def inspect_playlist(
    url: str,
    cookies: dict[str, str] | None = None,
    limit: int = 50,
    skip_downloaded: bool = False,
    *,
    anonymous: bool = False,
) -> PlaylistInspectResponse:
    validate_public_url(url)
    platform = detect_platform(url)
    is_profile = is_creator_profile_url(url)

    if platform == "twitter_x":
        tw_res = await _inspect_twitter_multi(url)
        if tw_res is not None:
            return _apply_archive_flags(tw_res, skip_downloaded=skip_downloaded)

    cookie_header = None if anonymous else get_cookie(platform, cookies)

    if platform == "weibo" and _WEIBO_UID_RE.fullmatch(urlparse(url).path):
        wb_prof = await _inspect_weibo_user_profile(url, cookie_header, limit)
        if wb_prof is not None:
            return _apply_archive_flags(wb_prof, skip_downloaded=skip_downloaded)

    cookie_file: str | None = None
    info: dict[str, Any] | None = None
    ytdlp_err: Exception | None = None
    try:
        if cookie_header:
            cookie_file = write_netscape_cookie_tempfile(
                cookie_header, cookie_domains_for(platform, url)
            )

        info = await asyncio.to_thread(_inspect_sync, url, cookie_file, limit)
    except Exception as exc:
        ytdlp_err = exc
    finally:
        if cookie_file and os.path.exists(cookie_file):
            try:
                os.unlink(cookie_file)
            except OSError:
                pass

    if info is None or (is_profile and not info.get("entries")):
        if is_profile:
            pw_res = await _scrape_cn_profile_links_playwright(url, cookie_header, limit)
            if pw_res is not None:
                return _apply_archive_flags(pw_res, skip_downloaded=skip_downloaded)
        if ytdlp_err is not None:
            raise RuntimeError(
                f"主页/合集解析失败（抖音/小红书博主主页建议先同步登录 Cookie）：{ytdlp_err}"
            ) from ytdlp_err

    assert info is not None
    raw_entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
    extractor_key = str(info.get("extractor_key") or info.get("ie_key") or "")
    playlist_title = (info.get("title") or "播放列表 / 博主主页").strip()
    uploader = (info.get("uploader") or info.get("channel") or "").strip() or None

    if len(raw_entries) <= 1:
        single = raw_entries[0] if raw_entries else info
        item_url = _normalize_entry_url(single, url, extractor_key)
        res = PlaylistInspectResponse(
            is_playlist=False,
            source_kind="single",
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
        return _apply_archive_flags(res, skip_downloaded=skip_downloaded)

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
    res = PlaylistInspectResponse(
        is_playlist=True,
        source_kind="profile" if is_profile else "playlist",
        playlist_title=playlist_title,
        uploader=uploader,
        total_count=total,
        entries=entries,
    )
    return _apply_archive_flags(res, skip_downloaded=skip_downloaded)

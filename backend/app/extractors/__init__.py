from __future__ import annotations

from app.extractors.douyin import extract_douyin
from app.extractors.kuaishou import extract_kuaishou
from app.extractors.twitter_x import extract_twitter_x
from app.extractors.uge_sniffer import sniff_webpage_media
from app.extractors.universal_ytdlp import extract_with_ytdlp
from app.extractors.weibo import extract_weibo
from app.extractors.weixin import extract_weixin
from app.extractors.xiaohongshu import extract_xiaohongshu
from app.models import ExtractedMedia, PlatformType
from app.proxy import _extract_token_from_url
from app.storage import archived_outputs, is_archived


async def dispatch_extract(
    url: str,
    platform: PlatformType,
    cookies: dict[str, str] | None = None,
    *,
    auto_uge_fallback: bool = True,
) -> ExtractedMedia:
    """Route a URL to its dedicated platform extractor with yt-dlp and optional UGE cascade fallback."""
    if platform == "douyin":
        media = await extract_douyin(url, cookies=cookies)
    elif platform == "xiaohongshu":
        media = await extract_xiaohongshu(url, cookies=cookies)
    elif platform == "kuaishou":
        media = await extract_kuaishou(url, cookies=cookies)
    elif platform == "weibo":
        media = await extract_weibo(url, cookies=cookies)
    elif platform == "twitter_x":
        media = await extract_twitter_x(url, cookies=cookies)
    elif platform == "weixin":
        media = await extract_weixin(url, cookies=cookies)
    else:
        try:
            media = await extract_with_ytdlp(url, platform=platform, cookies=cookies)
        except Exception as ytdlp_exc:
            if not auto_uge_fallback or platform != "universal":
                raise
            try:
                media = await sniff_webpage_media(url, cookies=cookies)
            except Exception:
                raise ytdlp_exc from None

    # Use the same source that /archive/mark receives, including resolved fallback links.
    media.archived_outputs = archived_outputs(media.platform, media.source_url)
    media.already_downloaded = media.already_downloaded or bool(media.archived_outputs) or is_archived(platform, url)
    if media.gif_convert_url is None and media.media_kind == "video" and media.variants:
        first_vtok = next(
            (_extract_token_from_url(v.download_url) for v in media.variants if not v.is_audio_only),
            None,
        )
        if first_vtok:
            media.gif_convert_url = f"/api/v1/gif?token={first_vtok}"
    return media

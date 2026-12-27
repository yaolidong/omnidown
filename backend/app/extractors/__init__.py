from __future__ import annotations

from app.extractors.douyin import extract_douyin
from app.extractors.twitter_x import extract_twitter_x
from app.extractors.universal_ytdlp import extract_with_ytdlp
from app.extractors.xiaohongshu import extract_xiaohongshu
from app.models import ExtractedMedia, PlatformType


async def dispatch_extract(
    url: str,
    platform: PlatformType,
    cookies: dict[str, str] | None = None,
) -> ExtractedMedia:
    """Route a URL to its dedicated platform extractor with yt-dlp fallback."""
    if platform == "douyin":
        return await extract_douyin(url, cookies=cookies)
    if platform == "xiaohongshu":
        return await extract_xiaohongshu(url, cookies=cookies)
    if platform == "twitter_x":
        return await extract_twitter_x(url, cookies=cookies)
    return await extract_with_ytdlp(url, platform="universal", cookies=cookies)

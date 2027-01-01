import json
from types import SimpleNamespace

import pytest

from app.extract_errors import ClassifiedExtractError, classify_extract_error
from app.extractors import douyin as dy
from app.proxy import _extract_token_from_url, store


async def test_douyin_filter_list_returns_exact_reason_without_playwright(monkeypatch):
    payload = {
        "loaderData": {
            "video_(id)/page": {
                "videoInfoRes": {
                    "item_list": [],
                    "filter_list": [
                        {
                            "aweme_id": "6950251282489675042",
                            "filter_reason": "music_deleted_video",
                            "notice": "",
                            "detail_msg": "",
                        }
                    ],
                }
            }
        }
    }
    html = f"<script>window._ROUTER_DATA = {json.dumps(payload)}</script>"
    pw_called = False
    ytdlp_called = False

    async def fake_get(session, url, **kwargs):
        return SimpleNamespace(url=url, status_code=200, text=html)

    async def fail_pw(*args, **kwargs):
        nonlocal pw_called
        pw_called = True
        raise AssertionError("Playwright should not run when filter_list marks work unavailable")

    async def fail_ytdlp(*args, **kwargs):
        nonlocal ytdlp_called
        ytdlp_called = True
        raise AssertionError("yt-dlp should not run when filter_list marks work unavailable")

    monkeypatch.setattr(dy, "validate_public_url", lambda u: u)
    monkeypatch.setattr(dy, "safe_session_get", fake_get)
    monkeypatch.setattr(dy, "_tier2_playwright", fail_pw)
    monkeypatch.setattr(dy, "extract_with_ytdlp", fail_ytdlp)

    with pytest.raises(ClassifiedExtractError) as exc:
        await dy.extract_douyin("https://www.douyin.com/video/6950251282489675042")

    assert not pw_called
    assert not ytdlp_called
    msg, hint = classify_extract_error("douyin", str(exc.value))
    assert "原声音乐已下架" in msg
    assert "抖音作品" in msg
    assert hint


def test_douyin_registers_fallback_cdn_urls():
    aweme = {
        "aweme_id": "7712805665609092367",
        "desc": "多CDN测试",
        "author": {"nickname": "测试号"},
        "video": {
            "width": 1080,
            "height": 1920,
            "duration": 10000,
            "play_addr": {
                "uri": "v0d00fg_demo",
                "url_list": [
                    "https://v1.douyinvod.com/playwm/?video_id=1",
                    "https://v2.douyinvod.com/playwm/?video_id=1",
                ],
            },
        },
    }
    media = dy.build_media_from_aweme(
        aweme,
        source_url="https://www.douyin.com/video/7712805665609092367",
        resolved_url="https://www.iesdouyin.com/share/video/7712805665609092367/",
        engine="douyin_router_data",
    )
    tok = _extract_token_from_url(media.variants[0].download_url)
    entry = store.get(tok)
    assert entry is not None
    assert entry.target_url == "https://v1.douyinvod.com/play/?video_id=1"
    assert "https://v2.douyinvod.com/play/?video_id=1" in entry.fallback_urls
    assert any("aweme.snssdk.com" in u for u in entry.fallback_urls)

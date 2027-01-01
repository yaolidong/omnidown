import json

import httpx
from fastapi.testclient import TestClient

from app import proxy
from app.extractors.xiaohongshu import parse_xhs_initial_state
from app.main import app
from app.proxy import _extract_token_from_url, register_proxy_token, store


def test_proxy_stream_fails_over_to_backup_cdn(monkeypatch):
    payload_bytes = b"\x00\x00\x00\x18ftypmp42" + b"A" * 2048
    attempted = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempted.append(str(request.url))
        if request.url.host == "cdn1.example.com":
            return httpx.Response(403, text="Forbidden")
        if request.url.host == "cdn2.example.com":
            return httpx.Response(200, headers={"Content-Type": "text/html"}, text="<html>error</html>")
        if request.url.host == "cdn3.example.com":
            return httpx.Response(
                200,
                headers={"Content-Type": "video/mp4", "Content-Length": str(len(payload_bytes))},
                content=payload_bytes,
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    def fake_client_for(self, url, timeout):
        return httpx.AsyncClient(transport=transport, timeout=timeout)

    monkeypatch.setattr(proxy, "validate_public_url", lambda u: u)
    monkeypatch.setattr(proxy.ProxyEntry, "client_for", fake_client_for)

    tok = register_proxy_token(
        "https://cdn1.example.com/video.mp4",
        fallback_urls=[
            "https://cdn2.example.com/video.mp4",
            "https://cdn3.example.com/video.mp4",
        ],
        filename="demo.mp4",
        content_type="video/mp4",
    )

    with TestClient(app) as client:
        resp = client.get(f"/api/v1/stream?token={tok}")
    assert resp.status_code == 200
    assert resp.content == payload_bytes
    assert attempted == [
        "https://cdn1.example.com/video.mp4",
        "https://cdn2.example.com/video.mp4",
        "https://cdn3.example.com/video.mp4",
    ]


def test_xhs_media_v2_extracts_4k_origin_subtitles_and_fallbacks():
    media_v2 = {
        "video": {
            "width": 2160,
            "height": 3840,
            "duration": 95,
            "opaque1": {"raw_size_byte": "103896712"},
            "subtitles": {
                "en-US": [{"url": "https://sns-subtitle-s1.xhscdn.com/en.srt", "language": "en-US"}],
                "zh-CN": [{"url": "https://sns-subtitle-s1.xhscdn.com/zh.srt", "language": "zh-CN"}],
                "source": [{"url": "https://sns-subtitle-s1.xhscdn.com/src.srt", "language": "zh-CN"}],
            },
        }
    }
    state = {
        "note": {
            "noteDetailMap": {
                "6a939a740000000029037d1d": {
                    "note": {
                        "noteId": "6a939a740000000029037d1d",
                        "type": "video",
                        "title": "4K 实测视频",
                        "user": {"nickname": "作者甲"},
                        "video": {
                            "consumer": {"originVideoKey": "pre_post/demo_4k.mp4"},
                            "mediaV2": json.dumps(media_v2),
                            "media": {
                                "stream": {
                                    "h264": [
                                        {
                                            "masterUrl": "https://sns-video-v3.xhscdn.com/main.mp4",
                                            "backupUrls": ["https://sns-video-v2.xhscdn.com/backup.mp4"],
                                            "width": 720,
                                            "height": 1280,
                                            "size": 1234567,
                                            "duration": 95000,
                                        }
                                    ]
                                }
                            },
                        },
                        "imageList": [{"urlDefault": "https://sns-webpic-qc.xhscdn.com/cover.jpg"}],
                    }
                }
            }
        }
    }
    url = "https://www.xiaohongshu.com/explore/6a939a740000000029037d1d"
    media = parse_xhs_initial_state(state, url, url)
    assert media is not None
    assert media.variants[0].id == "xhs_origin"
    assert "4K" in media.variants[0].label
    assert media.variants[0].filesize == 103896712
    assert media.variants[0].width == 2160
    assert media.variants[0].height == 3840

    orig_entry = store.get(_extract_token_from_url(media.variants[0].download_url))
    assert orig_entry.target_url == "https://sns-video-bd.xhscdn.com/pre_post/demo_4k.mp4"
    assert "https://sns-video-hw.xhscdn.com/pre_post/demo_4k.mp4" in orig_entry.fallback_urls
    assert "https://sns-video-al.xhscdn.com/pre_post/demo_4k.mp4" in orig_entry.fallback_urls

    h264_entry = store.get(_extract_token_from_url(media.variants[1].download_url))
    assert h264_entry.fallback_urls == ["https://sns-video-v2.xhscdn.com/backup.mp4"]

    # Subtitles deduplicated (source zh-CN merged with zh-CN)
    assert [s.lang for s in media.subtitles] == ["en-US", "zh-CN"]

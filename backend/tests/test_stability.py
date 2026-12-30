"""Network-independent delivery regressions, including desktop and browser handoff."""
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.accelerator import concurrent_hls_prefetch_ts
from app.extractors.universal_ytdlp import _build_variants_from_info
from app.main import app
from app.models import ExtractedMedia, GalleryImage
from app.proxy import register_proxy_token, register_task_media
from app.sanitizer import build_safe_async_client
from app.security import reset_rate_limiter_for_tests
from app.storage import build_archive_key, count_archived, is_archived, reset_db_connection_for_tests

client = TestClient(app)
BASE = "https://93.184.216.34"
SOURCE = "https://x.com/test/status/1234567890000000001"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(tmp_path))
    reset_db_connection_for_tests()
    reset_rate_limiter_for_tests()
    yield
    reset_db_connection_for_tests()
    reset_rate_limiter_for_tests()


def upstream(handler):
    def build(**kw):
        return build_safe_async_client(transport=httpx.MockTransport(handler), **kw)
    return build


@pytest.mark.parametrize("status", [403, 206, 200])
def test_only_confirmed_delivery_is_archived(status):
    tok = register_proxy_token(BASE + "/clip.mp4", platform="twitter_x", source_page_url=SOURCE)
    def serve(request):
        headers = {"content-type": "video/mp4"}
        if status == 206:
            headers["content-range"] = "bytes 0-4/12"
        return httpx.Response(status, headers=headers,
                              stream=httpx.ByteStream(b"media"))
    with patch("app.proxy.build_safe_async_client", upstream(serve)):
        r = client.get("/api/v1/stream", params={"token": tok},
                       headers={"Range": "bytes=0-4"} if status == 206 else {})
    assert r.status_code == status
    assert not is_archived("twitter_x", SOURCE)
    if status == 200:
        for _ in range(2):
            assert client.post("/api/v1/archive/mark", json={
                "platform": "twitter_x", "source_url": SOURCE
            }).status_code == 200
        assert count_archived() == 1 and is_archived("twitter_x", SOURCE)


@pytest.mark.parametrize("missing", [1, 2])
def test_incomplete_gallery_never_claims_success(missing):
    tokens = [register_proxy_token(f"{BASE}/{i}.jpg") for i in range(2)]
    media = ExtractedMedia(task_id="zipmissing", platform="xiaohongshu", platform_label="XHS",
        source_url="https://www.xiaohongshu.com/explore/0123456789abcdef",
        resolved_url=BASE, title="test", author="demo", media_kind="gallery",
        gallery=[GalleryImage(index=i + 1, preview_url="", download_url=f"/api/v1/stream?token={tok}")
                 for i, tok in enumerate(tokens)], extractor_engine="sample", created_at="test")
    register_task_media(media)
    def serve(request):
        ok = int(request.url.path[1]) >= missing
        return httpx.Response(200 if ok else 403, content=b"jpeg", headers={"content-type": "image/jpeg"})
    with patch("app.proxy.build_safe_async_client", upstream(serve)):
        r = client.get("/api/v1/zip", params={"task_id": media.task_id})
    assert r.status_code == 502
    assert r.headers.get("X-OmniDown-Error") == "expired"
    assert f"{2 - missing}/2" in r.json()["detail"]
    assert count_archived() == 0


def test_bilibili_part_is_part_of_identity_even_with_generic_id():
    base = "https://www.bilibili.com/video/BV1xx411c7mD"
    for key in [None, "BV1xx411c7mD"]:
        first = build_archive_key("universal", base, key)
        assert first == build_archive_key("universal", base + "?p=1", key)
        assert first != build_archive_key("universal", base + "?p=2", key)
        assert first != build_archive_key("universal", base + "?p=3", key)


@pytest.mark.parametrize("tag", ["#EXT-X-BYTERANGE:20@0", "#EXT-X-DISCONTINUITY",
                                '#EXT-X-MAP:URI="init",BYTERANGE="5@0"'])
async def test_complex_playlists_defer_to_ffmpeg(tag, tmp_path):
    manifest = f"#EXTM3U\n#EXTINF:2,\n{tag}\nvod.ts\n#EXT-X-ENDLIST\n"
    def serve(request):
        return httpx.Response(200, text=manifest if request.url.path.endswith("m3u8") else "all segments")
    with patch("app.accelerator.build_safe_async_client", upstream(serve)):
        result = await concurrent_hls_prefetch_ts(BASE + "/test.m3u8", {}, str(tmp_path))
    assert result is None


def test_dash_lists_intermediate_resolutions_and_matches_audio():
    formats = [dict(url=f"{BASE}/{h}", height=h, format_id=str(h), ext="mp4",
                    vcodec="avc1", acodec="mp4a" if h == 360 else "none")
               for h in [720, 360, 2160, 1080, 720]]
    formats.append(dict(url=BASE + "/audio", vcodec="none", acodec="aac", ext="m4a"))
    variants, _ = _build_variants_from_info({"formats": formats}, safe_base="clip", default_headers={})
    assert [v.height for v in variants if not v.is_audio_only] == [2160, 1080, 720, 360]
    assert variants[-1].is_audio_only


def test_polling_never_spends_creation_budget(monkeypatch):
    monkeypatch.setenv("OMNIDOWN_RATE_LIMIT_PER_MIN", "5")
    for i in range(12):
        assert client.get(f"/api/v1/jobs/absent{i % 2}").status_code == 404
    results = [client.post("/api/v1/extract", json={"text": "plain"}).status_code for _ in range(6)]
    assert results == [400] * 5 + [429]

import io
import zipfile
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import ExtractedMedia, GalleryImage
from app.proxy import register_proxy_token, register_task_media

client = TestClient(app)


def test_health_endpoint():
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["ffmpeg_available"] is True
    assert data["yt_dlp_version"].split(".")[0].isdigit()
    assert len(data["supported_platforms"]) == 9
    ids = {p["id"] for p in data["supported_platforms"]}
    assert {"bilibili", "youtube", "weixin"}.issubset(ids)


def test_cookie_settings_lifecycle():
    # Set
    resp = client.post(
        "/api/v1/settings/cookies",
        json={"platform": "douyin", "cookie": "sessionid=super_secret_value_123456; ttwid=abc"},
    )
    assert resp.status_code == 200
    status = resp.json()["cookies"]["douyin"]
    assert status["configured"] is True
    assert "super_secret_value" not in status["preview"]

    # GET never exposes raw cookie
    get_resp = client.get("/api/v1/settings/cookies")
    assert get_resp.status_code == 200
    assert "super_secret_value" not in get_resp.text

    # Delete
    del_resp = client.delete("/api/v1/settings/cookies/douyin")
    assert del_resp.status_code == 200
    assert del_resp.json()["cookies"]["douyin"]["configured"] is False


def test_extract_rejects_empty_url_text():
    resp = client.post("/api/v1/extract", json={"text": "just plain text without any link"})
    assert resp.status_code == 400


def test_extract_blocks_ssrf_url():
    resp = client.post("/api/v1/extract", json={"text": "http://169.254.169.254/latest/meta-data/"})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["items"]) == 0
    assert len(data["errors"]) == 1


def test_clients_info_endpoint():
    resp = client.get("/api/v1/clients/info")
    assert resp.status_code == 200
    data = resp.json()
    assert "android" in data and "macos" in data and "windows" in data and "pwa" in data


def test_static_web_shell_served():
    resp = client.get("/")
    assert resp.status_code == 200
    assert "OmniDown" in resp.text
    assert "manifest.webmanifest" in resp.text


@pytest.mark.live
def test_live_x_extraction_and_stream_range():
    """Live smoke test against a verified public X video tweet."""
    url = "https://x.com/CTVJLaidlaw/status/1600649710662213632"
    resp = client.post("/api/v1/extract", json={"text": url})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["items"]) == 1, f"Expected 1 extracted item, got errors: {data['errors']}"
    item = data["items"][0]
    assert item["platform"] == "twitter_x"
    assert len(item["variants"]) >= 1
    stream_url = item["variants"][0]["download_url"]
    sresp = client.get(stream_url, headers={"Range": "bytes=0-1023"})
    assert sresp.status_code in (200, 206)
    assert len(sresp.content) > 0


def test_zip_packager_builds_valid_archive():
    tok = register_proxy_token(
        "https://example.com/fake1.jpg",
        headers={},
        filename="img1.jpg",
        content_type="image/jpeg",
    )
    media = ExtractedMedia(
        task_id="testziptask123",
        platform="xiaohongshu",
        platform_label="小红书",
        source_url="https://www.xiaohongshu.com/explore/123",
        resolved_url="https://www.xiaohongshu.com/explore/123",
        title="测试打包图集",
        author="Author",
        media_kind="gallery",
        gallery=[
            GalleryImage(
                index=1,
                preview_url=f"/api/v1/thumb?token={tok}",
                download_url=f"/api/v1/stream?token={tok}",
            )
        ],
        zip_download_url="/api/v1/zip?task_id=testziptask123",
        extractor_engine="test",
        created_at="2026-12-27T00:00:00Z",
    )
    register_task_media(media)

    from PIL import Image
    image = io.BytesIO()
    Image.new('RGB', (16, 16)).save(image, 'JPEG')
    fake_resp = httpx.Response(
        200,
        content=image.getvalue(),
        headers={"content-type": "image/jpeg"},
    )

    async def _mock_get(self, url, headers=None):
        return fake_resp

    with patch("app.proxy.validate_public_url", side_effect=lambda u, **kw: u), patch.object(
        httpx.AsyncClient, "get", new=_mock_get
    ):
        zresp = client.get("/api/v1/zip?task_id=testziptask123")
        assert zresp.status_code == 200
        assert zresp.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(zresp.content)) as zf:
            names = zf.namelist()
            assert "metadata.json" in names
            assert "01_image.jpg" in names

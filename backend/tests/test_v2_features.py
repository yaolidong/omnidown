from __future__ import annotations

import asyncio
import io
import json
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.main import APP_VERSION, _apply_h264_flag, app
from app.models import ExtractedMedia, MediaVariant
from app.proxy import _extract_token_from_url, register_proxy_token, store, vtt_to_srt
from app.sanitizer import apply_naming_template

client = TestClient(app)


def test_naming_template_variables_and_path_traversal_guard():
    rendered = apply_naming_template(
        "{platform}/{author}/{date}_{title}_{quality}",
        platform="抖音",
        author="极客实验室",
        title="索尼A7S3 夜景测试:第一期?",
        quality="1080p",
        date="2026-12-27",
        ext="mp4",
        allow_subdirs=True,
    )
    assert rendered == "抖音/极客实验室/2026-12-27_索尼A7S3 夜景测试_第一期_1080p.mp4"

    # Path traversal segments must be stripped when allow_subdirs=True
    safe_rel = apply_naming_template(
        "../../etc/./../{author}/{title}",
        author="Alice",
        title="DemoClip",
        ext=".MP4",
        allow_subdirs=True,
    )
    assert ".." not in safe_rel
    assert safe_rel == "etc/Alice/DemoClip.mp4"

    # Flattened basename when allow_subdirs=False
    flat = apply_naming_template(
        "{platform}/{author}/{title}",
        platform="X / Twitter",
        author="NASA",
        title="Artemis Launch",
        ext="mp3",
        allow_subdirs=False,
    )
    assert "/" not in flat
    assert flat.endswith(".mp3")
    assert "NASA" in flat and "Artemis Launch" in flat


def test_vtt_to_srt_conversion_and_subtitle_endpoint():
    sample_vtt = """WEBVTT
Kind: captions
Language: zh-CN

NOTE This comment block should be ignored

STYLE
::cue { color: yellow; }

00:01.250 --> 00:03.800 align:start position:0%
<c.colorE5E5E5>第一句测试字幕</c>

cue-2
00:00:04.000 --> 00:00:06.500
第二句 <b>双行</b>
<00:00:05.000>字幕内容
"""
    srt = vtt_to_srt(sample_vtt)
    assert "WEBVTT" not in srt
    assert "NOTE" not in srt
    assert "STYLE" not in srt
    assert "1\n00:00:01,250 --> 00:00:03,800\n第一句测试字幕" in srt
    assert "2\n00:00:04,000 --> 00:00:06,500\n第二句 双行\n字幕内容" in srt

    tok = register_proxy_token(
        "https://example.com/captions.vtt",
        headers={},
        filename="demo_sub.vtt",
        content_type="text/vtt",
    )
    fake_resp = httpx.Response(200, text=sample_vtt, headers={"content-type": "text/vtt"})

    async def _mock_get(self, url, headers=None):
        return fake_resp

    with patch("app.proxy.validate_public_url", side_effect=lambda u, **kw: u), patch.object(
        httpx.AsyncClient, "get", new=_mock_get
    ):
        resp = client.get(f"/api/v1/subtitle?token={tok}&format=srt&filename=MyVideo.zh")
        assert resp.status_code == 200
        assert "application/x-subrip" in resp.headers["content-type"]
        assert "MyVideo.zh.srt" in resp.headers["content-disposition"]
        assert "00:00:01,250 --> 00:00:03,800" in resp.text


def _generate_sample_video(out_path: Path, vcodec: str = "libx264") -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=1.2:size=160x120:rate=10",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1.2",
        "-c:v",
        vcodec,
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        str(out_path),
    ]
    subprocess.run(cmd, check=True)


def test_mp3_extraction_embeds_id3_tags_and_cover_art(tmp_path: Path):
    sample_mp4 = tmp_path / "input.mp4"
    _generate_sample_video(sample_mp4, vcodec="libx264")

    # Build a real RGB cover image in memory
    img_buf = io.BytesIO()
    Image.new("RGB", (240, 240), color=(32, 118, 255)).save(img_buf, format="PNG")
    cover_bytes = img_buf.getvalue()

    tok = register_proxy_token(
        str(sample_mp4),
        headers={},
        filename="demo_song.mp4",
        content_type="video/mp4",
        meta_title="测试歌曲标题",
        meta_author="测试艺术家",
        cover_target_url="https://example.com/cover.png",
        duration_seconds=1.2,
    )

    fake_cover_resp = httpx.Response(200, content=cover_bytes, headers={"content-type": "image/png"})

    async def _mock_get(self, url, headers=None):
        return fake_cover_resp

    with patch("app.proxy.validate_public_url", side_effect=lambda u, **kw: u), patch.object(
        httpx.AsyncClient, "get", new=_mock_get
    ):
        resp = client.get(f"/api/v1/audio?token={tok}&filename=CustomTrackName")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "audio/mpeg"
        assert "CustomTrackName.mp3" in resp.headers["content-disposition"]

    out_mp3 = tmp_path / "output.mp3"
    out_mp3.write_bytes(resp.content)
    probe = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(out_mp3)],
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(probe.stdout)
    tags = info["format"]["tags"]
    assert tags.get("title") == "测试歌曲标题"
    assert tags.get("artist") == "测试艺术家"
    assert tags.get("album") == "OmniDown"
    codecs = {s["codec_name"] for s in info["streams"]}
    assert "mp3" in codecs
    assert "mjpeg" in codecs
    pic_streams = [s for s in info["streams"] if s["codec_name"] == "mjpeg"]
    assert pic_streams[0]["disposition"]["attached_pic"] == 1


def test_async_ffmpeg_h264_transcode_job_lifecycle(tmp_path: Path):
    # Create an MPEG-4 Part 2 video (non-H.264) to force real libx264 transcoding
    non_h264_mp4 = tmp_path / "legacy_mpeg4.mp4"
    _generate_sample_video(non_h264_mp4, vcodec="mpeg4")

    tok = register_proxy_token(
        str(non_h264_mp4),
        headers={},
        filename="legacy_mpeg4.mp4",
        content_type="video/mp4",
        duration_seconds=1.2,
    )

    async def _exercise_job() -> bytes:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            create_resp = await ac.post(
                "/api/v1/jobs",
                json={"token": tok, "mode": "h264_mp4", "filename": "ConvertedH264"},
            )
            assert create_resp.status_code == 200
            job_id = create_resp.json()["job_id"]

            final_status = None
            for _ in range(80):
                await asyncio.sleep(0.1)
                st_resp = await ac.get(f"/api/v1/jobs/{job_id}")
                assert st_resp.status_code == 200
                st_data = st_resp.json()
                if st_data["status"] in ("completed", "failed"):
                    final_status = st_data
                    break

            assert final_status is not None, "Async FFmpeg job did not finish in time"
            assert final_status["status"] == "completed", f"Job failed: {final_status}"
            assert final_status["progress_pct"] == 100
            assert final_status["download_url"] == f"/api/v1/jobs/{job_id}/download"

            dl_resp = await ac.get(final_status["download_url"])
            assert dl_resp.status_code == 200
            assert "ConvertedH264.mp4" in dl_resp.headers["content-disposition"]
            return dl_resp.content

    with patch("app.proxy.validate_public_url", side_effect=lambda u, **kw: u):
        mp4_bytes = asyncio.run(_exercise_job())

    converted_path = tmp_path / "converted_h264.mp4"
    converted_path.write_bytes(mp4_bytes)
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(converted_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.strip() == "h264"


def test_uge_import_and_force_h264_flag(sample_public_dns):
    resp = client.post(
        "/api/v1/uge/import",
        json={
            "page_url": "https://www.dailymotion.com/video/x84sh87",
            "title": "UGE 导入测试视频",
            "streams": [
                "https://cdn.dailymotion.com/stream/master.m3u8?auth=1",
                "https://cdn.dailymotion.com/stream/direct_1080.mp4",
                "https://cdn.dailymotion.com/stream/bgm.mp3",
            ],
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["extractor_engine"] == "uge_browser_extension"
    assert len(data["variants"]) == 3
    assert data["variants"][0]["quality"] == "HLS"
    hls_tok = _extract_token_from_url(data["variants"][0]["download_url"])
    assert hls_tok is not None and store.get(hls_tok).is_hls is True
    assert data["variants"][2]["is_audio_only"] is True
    assert data["audio_extract_url"] is not None

    media_obj = ExtractedMedia(**data)
    flagged = _apply_h264_flag(media_obj, True)
    assert "h264=true" in flagged.variants[0].download_url
    assert "h264=true" in flagged.variants[1].download_url
    assert "h264=true" not in flagged.variants[2].download_url


def test_browser_extension_zip_and_clients_v2_info():
    info_resp = client.get("/api/v1/clients/info")
    assert info_resp.status_code == 200
    info = info_resp.json()
    assert info["version"] == APP_VERSION
    assert info["browser_extension"]["ready"] is True
    assert info["browser_extension"]["download_url"] == "/api/v1/clients/browser-extension.zip"

    ext_resp = client.get("/api/v1/clients/browser-extension.zip")
    assert ext_resp.status_code == 200
    assert ext_resp.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(ext_resp.content)) as zf:
        names = set(zf.namelist())
        assert "omnidown-extension/manifest.json" in names
        assert "omnidown-extension/background.js" in names
        assert "omnidown-extension/popup.js" in names
        manifest = json.loads(zf.read("omnidown-extension/manifest.json").decode("utf-8"))
        assert manifest["manifest_version"] == 3


@pytest.mark.live
def test_live_playlist_inspect_and_second_clip_extract_on_multi_video_tweet():
    tweet_url = "https://x.com/CTVJLaidlaw/status/1600649710662213632"
    resp = client.post("/api/v1/playlist/inspect", json={"url": tweet_url})
    assert resp.status_code == 200
    data = resp.json()
    assert data["is_playlist"] is True
    assert data["total_count"] == 2
    assert len(data["entries"]) == 2
    assert data["entries"][1]["url"].endswith("/video/2")

    # Verify extracting the 2nd episode specifically targets clip #2
    ext_resp = client.post("/api/v1/extract", json={"text": data["entries"][1]["url"]})
    assert ext_resp.status_code == 200
    items = ext_resp.json()["items"]
    assert len(items) == 1
    assert items[0]["title"].startswith("[视频 #2]")


def test_uge_localfile_screenshot_thumbnail_proxy(tmp_path: Path):
    shot = tmp_path / "uge_shot.jpg"
    Image.new("RGB", (120, 80), color=(20, 40, 80)).save(shot, format="JPEG")
    tok = register_proxy_token(
        f"localfile://{shot}",
        headers={},
        filename="uge_preview.jpg",
        content_type="image/jpeg",
    )
    resp = client.get(f"/api/v1/thumb?token={tok}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.content.startswith(b"\xff\xd8")


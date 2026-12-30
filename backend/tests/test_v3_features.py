from __future__ import annotations

import asyncio
import hashlib
import http.cookiejar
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

from app.accelerator import concurrent_hls_prefetch_ts, parse_time_to_seconds
from app.binaries import resolve_ffmpeg
from app.extractors.kuaishou import extract_kuaishou_photo_id, parse_kuaishou_page_data
from app.extractors.playlist import is_creator_profile_url
from app.extractors.weibo import extract_weibo_refs, parse_weibo_mobile_status
from app.main import app
from app.models import SponsorSegment
from app.proxy import _probe_streams_info, register_proxy_token, store
from app.sanitizer import detect_platform
from app.security import reset_rate_limiter_for_tests
from app.sponsorblock import compute_keep_intervals, extract_sponsorblock_target
from app.storage import (
    clear_archive,
    is_archived,
    mark_archived,
    reset_db_connection_for_tests,
)
from app.updater import hot_update_ytdlp

client = TestClient(app)


def _generate_sample_video(out_path: Path, duration: float = 3.0) -> None:
    cmd = [
        resolve_ffmpeg() or "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size=200x120:rate=12",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        str(out_path),
    ]
    subprocess.run(cmd, check=True)


# --- Phase 1 (v2.1): Embedded FFmpeg, Hot-Updater, SQLite Persistence, API Key & Rate Limit ---


def test_embedded_ffmpeg_resolver_and_ffprobe_less_fallback(tmp_path: Path):
    ff_bin = resolve_ffmpeg()
    assert ff_bin is not None and Path(ff_bin).is_file()

    vid = tmp_path / "probe_test.mp4"
    _generate_sample_video(vid, duration=1.0)

    # Simulate a bare macOS/Windows PC without ffprobe installed
    with patch("app.proxy.resolve_ffprobe", return_value=None):
        vcodec, has_audio = asyncio.run(_probe_streams_info(str(vid), {}))
        assert vcodec == "h264"
        assert has_audio is True


def test_ytdlp_sha256_wheel_hot_updater(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(tmp_path))

    # Build a valid pure-Python wheel archive in memory
    wheel_buf = io.BytesIO()
    with zipfile.ZipFile(wheel_buf, mode="w") as zf:
        zf.writestr("yt_dlp/__init__.py", "from . import version\n")
        zf.writestr("yt_dlp/version.py", '__version__ = "2099.12.31"\n')
    wheel_bytes = wheel_buf.getvalue()
    valid_sha = hashlib.sha256(wheel_bytes).hexdigest()

    async def _run_tampered():
        meta_bad = {
            "current_version": "2026.12.12",
            "latest_version": "2099.12.31",
            "update_available": True,
            "wheel_url": "https://files.pythonhosted.org/fake/yt_dlp-2099.12.31-py3-none-any.whl",
            "sha256": "0" * 64,
        }
        async def _mock_get(self, url, **kw):
            return httpx.Response(200, content=wheel_bytes, request=httpx.Request("GET", str(url)))

        with patch("app.updater.check_latest_ytdlp_pypi", return_value=meta_bad), patch.object(
            httpx.AsyncClient, "get", new=_mock_get
        ):
            with pytest.raises(RuntimeError, match="SHA256"):
                await hot_update_ytdlp(force=True)

    asyncio.run(_run_tampered())

    async def _run_valid():
        meta_ok = {
            "current_version": "2026.12.12",
            "latest_version": "2099.12.31",
            "update_available": True,
            "wheel_url": "https://files.pythonhosted.org/fake/yt_dlp-2099.12.31-py3-none-any.whl",
            "sha256": valid_sha,
        }

        async def _mock_get(self, url, **kw):
            return httpx.Response(200, content=wheel_bytes, request=httpx.Request("GET", str(url)))

        with patch("app.updater.check_latest_ytdlp_pypi", return_value=meta_ok), patch.object(
            httpx.AsyncClient, "get", new=_mock_get
        ), patch("app.updater._reload_ytdlp_modules", return_value="2099.12.31"):
            res = await hot_update_ytdlp(force=True)
            assert res["updated"] is True
            assert res["current_version"] == "2099.12.31"
            assert (tmp_path / "plugins" / "yt_dlp" / "version.py").is_file()

    asyncio.run(_run_valid())


def test_sqlite_token_survival_and_incremental_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(tmp_path))
    reset_db_connection_for_tests()
    try:
        tok = register_proxy_token(
            "https://video.twimg.com/ext_tw_video/demo.mp4",
            headers={"Referer": "https://x.com/"},
            filename="survive_restart.mp4",
        )
        # Clear in-memory cache to simulate uvicorn worker restart
        with store._lock:
            store._entries.pop(tok, None)

        restored = store.get(tok)
        assert restored is not None
        assert restored.filename == "survive_restart.mp4"

        clear_archive()
        mark_archived(
            platform="douyin",
            source_url="https://www.douyin.com/video/7456789012345678901? share=1",
            title="增量归档作品",
            author="测试号",
        )
        assert is_archived("douyin", "https://www.iesdouyin.com/share/video/7456789012345678901/") is True

        arch_resp = client.get("/api/v1/archive")
        assert arch_resp.status_code == 200
        assert arch_resp.json()["count"] == 1
    finally:
        monkeypatch.delenv("OMNIDOWN_DATA_DIR", raising=False)
        reset_db_connection_for_tests()


def test_api_key_auth_and_rate_limiter_middleware(monkeypatch: pytest.MonkeyPatch):
    reset_rate_limiter_for_tests()
    monkeypatch.setenv("OMNIDOWN_API_KEY", "omnidown-secret-2026")
    monkeypatch.setenv("OMNIDOWN_RATE_LIMIT_PER_MIN", "5")
    try:
        # Health remains accessible and informs client that auth is required
        h = client.get("/api/v1/health")
        assert h.status_code == 200
        assert h.json()["auth_required"] is True

        # Protected endpoint rejects missing/bad key
        unauth = client.get("/api/v1/settings/cookies")
        assert unauth.status_code == 401

        # Protected endpoint accepts X-OmniDown-Key header
        ok = client.get("/api/v1/settings/cookies", headers={"X-OmniDown-Key": "omnidown-secret-2026"})
        assert ok.status_code == 200

        # Rate limiter triggers 429 after 5 heavy requests
        statuses = []
        for _ in range(6):
            r = client.post(
                "/api/v1/extract",
                headers={"X-OmniDown-Key": "omnidown-secret-2026"},
                json={"text": "plain text without link"},
            )
            statuses.append(r.status_code)
        assert 429 in statuses
    finally:
        monkeypatch.delenv("OMNIDOWN_API_KEY", raising=False)
        monkeypatch.delenv("OMNIDOWN_RATE_LIMIT_PER_MIN", raising=False)
        reset_rate_limiter_for_tests()


# --- Phase 2 (v2.2): Clipping, Audio Matrix, True GIF, Soft-Subtitle Mux, SponsorBlock, Concurrent HLS ---


def test_timecode_parser_and_sponsorblock_intervals():
    assert parse_time_to_seconds("01:30.5") == 90.5
    assert parse_time_to_seconds("1:00:05") == 3605.0
    with pytest.raises(ValueError):
        parse_time_to_seconds("-10; rm -rf /")

    assert extract_sponsorblock_target("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == ("youtube", "dQw4w9WgXcQ")
    assert extract_sponsorblock_target("https://www.bilibili.com/video/BV1xx411c7mD/") == ("bilibili", "BV1xx411c7mD")

    segs = [
        SponsorSegment(category="intro", start_seconds=0.0, end_seconds=5.0),
        SponsorSegment(category="sponsor", start_seconds=20.0, end_seconds=35.0),
    ]
    intervals = compute_keep_intervals(60.0, segs)
    assert intervals == [(5.0, 20.0), (35.0, 60.0)]


def test_audio_flac_wav_and_true_gif_palette_conversion(tmp_path: Path):
    vid = tmp_path / "src.mp4"
    _generate_sample_video(vid, duration=1.4)

    img_buf = io.BytesIO()
    Image.new("RGB", (180, 180), color=(240, 130, 40)).save(img_buf, format="JPEG")
    cover_bytes = img_buf.getvalue()

    tok = register_proxy_token(
        str(vid),
        headers={},
        filename="clip.mp4",
        content_type="video/mp4",
        meta_title="无损测试曲",
        meta_author="OmniArtist",
        cover_target_url="https://example.com/cover.jpg",
        duration_seconds=1.4,
    )
    fake_cover = httpx.Response(200, content=cover_bytes, headers={"content-type": "image/jpeg"})

    async def _mock_get(self, url, headers=None):
        return fake_cover

    with patch("app.proxy.validate_public_url", side_effect=lambda u, **kw: u), patch.object(
        httpx.AsyncClient, "get", new=_mock_get
    ):
        # 1. Lossless FLAC with embedded cover art
        flac_resp = client.get(f"/api/v1/audio?token={tok}&format=flac&start_time=00:00&end_time=00:01")
        assert flac_resp.status_code == 200
        assert flac_resp.headers["content-type"] == "audio/flac"
        assert flac_resp.content.startswith(b"fLaC")

        # 2. Lossless WAV
        wav_resp = client.get(f"/api/v1/audio?token={tok}&format=wav")
        assert wav_resp.status_code == 200
        assert wav_resp.content.startswith(b"RIFF")

        # 3. True Palette Animated GIF
        gif_resp = client.get(f"/api/v1/gif?token={tok}&start_time=0&end_time=1&width=240&fps=10")
        assert gif_resp.status_code == 200
        assert gif_resp.headers["content-type"] == "image/gif"
        im = Image.open(io.BytesIO(gif_resp.content))
        assert im.format == "GIF"
        assert getattr(im, "is_animated", False) is True


def test_clipping_soft_subtitle_mux_mute_and_sponsorblock_cut_jobs(tmp_path: Path):
    vid = tmp_path / "long.mp4"
    _generate_sample_video(vid, duration=3.2)

    vtok = register_proxy_token(
        str(vid),
        headers={},
        filename="long.mp4",
        content_type="video/mp4",
        duration_seconds=3.2,
    )
    stok = register_proxy_token(
        "https://example.com/sub.vtt",
        headers={},
        filename="sub.vtt",
        content_type="text/vtt",
        subtitle_lang="zho",
    )
    async def _mock_fetch_srt(_entry):
        return ("1\n00:00:00,100 --> 00:00:01,200\n内封软字幕验证\n\n"
                "2\n00:00:01,300 --> 00:00:01,700\nad only\n\n"
                "3\n00:00:02,400 --> 00:00:02,900\nafter\n")

    async def _run_jobs() -> tuple[bytes, bytes]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            # Job A: Clip 0.5s -> 2.0s + Soft-Mux Subtitle
            r1 = await ac.post(
                "/api/v1/jobs",
                json={
                    "token": vtok,
                    "mode": "h264_mp4",
                    "start_time": "00:00.5",
                    "end_time": "00:02.0",
                    "subtitle_token": stok,
                    "use_aria2": False,
                },
            )
            assert r1.status_code == 200
            jid1 = r1.json()["job_id"]
            for _ in range(80):
                await asyncio.sleep(0.1)
                st1 = (await ac.get(f"/api/v1/jobs/{jid1}")).json()
                if st1["status"] in ("completed", "failed"):
                    assert st1["status"] == "completed", st1
                    b1 = (await ac.get(st1["download_url"])).content
                    break
            else:
                raise AssertionError("Clip+Sub job timed out")

            # Job B: SponsorBlock middle ad cut [1.0s, 2.2s] + Mute Video
            r2 = await ac.post(
                "/api/v1/jobs",
                json={
                    "token": vtok,
                    "mode": "mute_mp4",
                    "subtitle_token": stok,
                    "remove_sponsor": True,
                    "sponsor_segments": [{"category": "sponsor", "start_seconds": 1.0, "end_seconds": 2.2}],
                    "use_aria2": False,
                },
            )
            assert r2.status_code == 200
            jid2 = r2.json()["job_id"]
            for _ in range(80):
                await asyncio.sleep(0.1)
                st2 = (await ac.get(f"/api/v1/jobs/{jid2}")).json()
                if st2["status"] in ("completed", "failed"):
                    assert st2["status"] == "completed", st2
                    b2 = (await ac.get(st2["download_url"])).content
                    break
            else:
                raise AssertionError("SponsorBlock+Mute job timed out")
            return b1, b2

    with patch("app.proxy.validate_public_url", side_effect=lambda u, **kw: u), patch(
        "app.proxy._fetch_subtitle_srt_text", new=_mock_fetch_srt
    ):
        with patch("app.proxy.resolve_ffprobe", return_value=None), patch(
            "app.media_validation.resolve_ffprobe", return_value=None
        ):
            clip_bytes, sb_mute_bytes = asyncio.run(_run_jobs())

    clip_out = tmp_path / "clip_sub.mp4"
    clip_out.write_bytes(clip_bytes)
    p1 = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(clip_out)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    codecs1 = {s["codec_name"] for s in p1["streams"]}
    assert "h264" in codecs1
    assert "mov_text" in codecs1
    dur1 = float(p1["format"]["duration"])
    assert 1.1 <= dur1 <= 1.9

    sb_out = tmp_path / "sb_muted.mp4"
    sb_out.write_bytes(sb_mute_bytes)
    p2 = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(sb_out)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    stream_types2 = {s["codec_type"] for s in p2["streams"]}
    assert "video" in stream_types2
    assert "audio" not in stream_types2
    dur2 = float(p2["format"]["duration"])
    assert 1.6 <= dur2 <= 2.4
    assert "subtitle" in stream_types2
    def subtitles(path):
        return subprocess.check_output([
            "ffmpeg", "-v", "error", "-i", str(path), "-map", "0:s:0", "-f", "srt", "-"
        ], text=True)
    result = subtitles(sb_out)
    assert "00:00:01,200 --> 00:00:01,700\nafter" in result
    assert "ad only" not in result
    assert "00:00:00,100 --> 00:00:01,000\n内封软字幕验证" in result
    assert "00:00:00,000 --> 00:00:00,700\n内封软字幕验证" in subtitles(clip_out)


def test_concurrent_hls_prefetch_joins_segments_and_blocks_ssrf(tmp_path: Path):
    manifest = "#EXTM3U\n#EXTINF:2.0,\nseg1.ts\n#EXTINF:2.0,\nseg2.ts\n#EXT-X-ENDLIST\n"
    def origin(request):
        if request.url.path.endswith("bad.m3u8"):
            return httpx.Response(200, text=manifest.replace("seg2.ts", "http://127.0.0.1/private.ts"))
        if request.url.path.endswith(".m3u8"):
            return httpx.Response(200, text=manifest)
        assert request.url.host == "93.184.216.34"
        return httpx.Response(200, content=b"TS_PART_ONE_" if request.url.path.endswith("seg1.ts") else b"TS_PART_TWO")

    with patch("app.accelerator.build_safe_async_client",
               side_effect=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(origin), **kw)):
        joined = asyncio.run(concurrent_hls_prefetch_ts("https://93.184.216.34/live/index.m3u8", {}, str(tmp_path)))
        assert joined is not None
        assert Path(joined).read_bytes() == b"TS_PART_ONE_TS_PART_TWO"
        blocked = asyncio.run(concurrent_hls_prefetch_ts("https://93.184.216.34/bad.m3u8", {}, str(tmp_path)))
        assert blocked is None


# --- Phase 3 (v3.0): Kuaishou, Weibo, Creator Profile Incremental Filtering, Local Browser Cookies ---


def test_kuaishou_detector_and_apollo_parser():
    assert detect_platform("https://v.kuaishou.com/abc123") == "kuaishou"
    assert extract_kuaishou_photo_id("https://www.kuaishou.com/short-video/3x987654321abcd") == "3x987654321abcd"

    apollo_state = {
        "defaultClient": {
            "VisionVideoDetailAuthor:u1": {"__typename": "VisionVideoDetailAuthor", "name": "快手摄影师"},
            "VisionVideoDetailPhoto:3x987654321abcd": {
                "id": "3x987654321abcd",
                "caption": "快手无水印多码率实测",
                "duration": 18500,
                "coverUrl": "https://tx2.a.kwimgs.com/cover.jpg",
                "manifest": {
                    "adaptationSet": [
                        {
                            "representation": [
                                {"url": "https://txmov2.a.kwimgs.com/v720.mp4", "height": 720, "width": 1280, "avgBitrate": 1800000},
                                {"url": "https://txmov2.a.kwimgs.com/v1080.mp4", "height": 1080, "width": 1920, "avgBitrate": 3800000},
                            ]
                        }
                    ]
                },
            },
        }
    }
    html = f"<html><script>window.__APOLLO_STATE__ = {json.dumps(apollo_state)};</script></html>"
    media = parse_kuaishou_page_data(
        html,
        "https://v.kuaishou.com/short",
        "https://www.kuaishou.com/short-video/3x987654321abcd",
    )
    assert media is not None
    assert media.platform == "kuaishou"
    assert media.author == "快手摄影师"
    assert media.variants[0].quality == "1080p"
    assert media.duration_seconds == 18.5
    assert media.gif_convert_url is not None


def test_kuaishou_prefers_direct_mp4_over_hls_and_marks_hls_proxy_entry():
    from app.proxy import _extract_token_from_url, store

    init_state = {
        "page": {
            "photo": {
                "photoId": "3xzgftrr5zvdp7q",
                "caption": "快手 HLS 与直链共存测试",
                "userName": "真实作者",
                "duration": 22000,
                "height": 720,
                "width": 1536,
                "coverUrls": [{"url": "https://p2.a.kwimgs.com/cover.jpg"}],
                "soundTrack": {"name": "背景原声"},
                "manifest": {
                    "adaptationSet": [
                        {
                            "representation": [
                                {
                                    "url": "https://v23-vod-3.kwaicdn.com/vod-rt-remux/hls-ts/v0/enc_519_b.mp4/519_1446_hlsob.m3u8?pkey=1",
                                    "height": 720,
                                    "width": 1536,
                                    "qualityLabel": "高清",
                                    "avgBitrate": 900,
                                },
                                {
                                    "url": "https://v23-vod-3.kwaicdn.com/bs3/video-hls/519_2480_hlsfsl200hd15.m3u8?pkey=2",
                                    "height": 720,
                                    "width": 1536,
                                    "qualityLabel": "高清",
                                    "avgBitrate": 628,
                                },
                            ]
                        }
                    ]
                },
                "mainMvUrls": [
                    {
                        "cdn": "tymov2.a.kwimgs.com",
                        "url": "https://tymov2.a.kwimgs.com/upic/2026/10/21/09/direct_video.mp4?clientCacheKey=3xzgftrr5zvdp7q_b.mp4",
                    }
                ],
            }
        }
    }
    html = f"<html><script>window.INIT_STATE = {json.dumps(init_state)};</script></html>"
    media = parse_kuaishou_page_data(
        html,
        "https://www.kuaishou.com/short-video/3xzgftrr5zvdp7q",
        "https://m.gifshow.com/fw/photo/3xzgftrr5zvdp7q",
    )
    assert media is not None
    assert media.author == "真实作者"
    assert media.cover_url is not None
    assert len(media.variants) >= 2
    first_tok = _extract_token_from_url(media.variants[0].download_url)
    first_entry = store.get(first_tok)
    assert first_entry is not None
    assert first_entry.target_url.startswith("https://tymov2.a.kwimgs.com/")
    assert first_entry.is_hls is False

    hls_entries = []
    for variant in media.variants[1:]:
        tok = _extract_token_from_url(variant.download_url)
        entry = store.get(tok)
        assert entry is not None
        if ".m3u8" in entry.target_url:
            hls_entries.append(entry)
    assert hls_entries, "expected HLS fallback variants to remain available on server"
    assert all(entry.is_hls is True for entry in hls_entries)


def test_weibo_detector_and_mobile_status_video_and_livephoto():
    assert detect_platform("https://weibo.com/tv/show/1034:5012345678901234") == "weibo"
    assert extract_weibo_refs("https://weibo.com/12345/O9abcDEF") == ("O9abcDEF", None)
    assert extract_weibo_refs("https://video.weibo.com/show?fid=1034:5012345678901234") == (None, "1034:5012345678901234")

    wb_video_json = {
        "data": {
            "id": "5099887766554433",
            "text": "微博 4K 航拍大片 <a href='#'>#旅行#</a>",
            "user": {"screen_name": "航拍中国"},
            "page_info": {
                "page_pic": {"url": "https://wx1.sinaimg.cn/large/cover.jpg"},
                "media_info": {
                    "duration": 24.5,
                    "playback_list": [
                        {"play_info": {"url": "https://f.video.weibocdn.com/2160p.mp4", "quality_desc": "4K", "height": 2160, "width": 3840}},
                        {"play_info": {"url": "https://f.video.weibocdn.com/1080p.mp4", "quality_desc": "1080P", "height": 1080, "width": 1920}},
                    ],
                },
            },
        }
    }
    v_media = parse_weibo_mobile_status(wb_video_json, "https://m.weibo.cn/detail/5099887766554433", "https://m.weibo.cn/detail/5099887766554433")
    assert v_media is not None
    assert v_media.platform == "weibo"
    assert v_media.author == "航拍中国"
    assert "#旅行#" in v_media.title and "<a" not in v_media.title
    assert v_media.variants[0].quality == "4K"

    wb_gallery_json = {
        "data": {
            "id": "5099880000112233",
            "text": "微博实况九宫格",
            "user": {"screen_name": "胶片日记"},
            "pics": [
                {
                    "url": "https://wx2.sinaimg.cn/orj360/pic1.jpg",
                    "large": {"url": "https://wx2.sinaimg.cn/large/pic1_orig.jpg"},
                    "videoSrc": "https://video.weibo.com/media/live1.mp4",
                }
            ],
        }
    }
    g_media = parse_weibo_mobile_status(wb_gallery_json, "https://m.weibo.cn/detail/5099880000112233", "https://m.weibo.cn/detail/5099880000112233")
    assert g_media is not None
    assert g_media.media_kind == "gallery"
    assert len(g_media.gallery) == 1
    assert g_media.gallery[0].live_video_url is not None


def test_creator_profile_url_recognition_and_local_browser_cookie_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    assert is_creator_profile_url("https://www.douyin.com/user/MS4wLjABAAAA123456") is True
    assert is_creator_profile_url("https://www.xiaohongshu.com/user/profile/5ff12345000000000100abcd") is True
    assert is_creator_profile_url("https://weibo.com/u/1669879400") is True
    assert is_creator_profile_url("https://space.bilibili.com/946974") is True

    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(tmp_path))
    try:
        jar = http.cookiejar.CookieJar()
        for domain, cname, cval in [
            (".douyin.com", "sessionid", "dy_sess_999"),
            (".kuaishou.com", "did", "ks_did_888"),
            (".weibo.com", "SUB", "wb_sub_777"),
        ]:
            ck = http.cookiejar.Cookie(
                version=0,
                name=cname,
                value=cval,
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=True,
                domain_initial_dot=True,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
            )
            jar.set_cookie(ck)

        with patch("yt_dlp.cookies.extract_cookies_from_browser", return_value=jar):
            resp = client.post("/api/v1/settings/browser-cookies/import", json={"browser": "chrome"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["total_platforms_imported"] == 3
            assert body["cookies"]["douyin"]["configured"] is True
            assert body["cookies"]["kuaishou"]["configured"] is True
            assert body["cookies"]["weibo"]["configured"] is True
    finally:
        monkeypatch.delenv("OMNIDOWN_DATA_DIR", raising=False)

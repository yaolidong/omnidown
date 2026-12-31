"""Deterministic regressions for restart, cancellation, verification and safe resume."""
import asyncio
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app import accelerator, proxy, storage
from app.main import app
from app.models import TranscodeJobCreateRequest
from app.sanitizer import build_safe_async_client

client = TestClient(app)
PUBLIC = "https://93.184.216.34"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(proxy, "store", proxy._TokenStore())
    storage.reset_db_connection_for_tests()
    yield
    storage.reset_db_connection_for_tests()


def transport(handler):
    return lambda **kw: build_safe_async_client(transport=httpx.MockTransport(handler), **kw)


def test_range_forwarding_and_validation():
    tok = proxy.register_proxy_token(PUBLIC + "/f.mp4")
    headers = {"Range": "bytes=3-", "If-Range": '"origin-v1"'}
    seen = []
    def handle(request):
        seen.append(request.headers.get("if-range"))
        return httpx.Response(206, headers={"Content-Range": "bytes 3-5/6", "ETag": '"origin-v1"',
                                           "Content-Type": "video/mp4", "Content-Length": "3"},
                              stream=httpx.ByteStream(b"def"))
    with patch("app.proxy.build_safe_async_client", transport(handle)):
        r = client.get("/api/v1/stream", params={"token": tok}, headers=headers)
    assert seen == ['"origin-v1"']
    assert r.status_code == 206 and r.headers["etag"] == '"origin-v1"' and r.content == b"def"


@pytest.mark.parametrize(("code", "headers"), [
    (200, {"Content-Type": "text/html"}),
    (200, {"Content-Type": "application/json"}),
    (206, {"Content-Range": "bytes 1-3/9"}),
    (206, {"Content-Range": "bytes 3-5/6", "ETag": '"new"'}),
])
def test_invalid_media_never_streamed_as_a_success(code, headers):
    tok = proxy.register_proxy_token(PUBLIC + "/f.mp4")
    def serve(_):
        return httpx.Response(code, headers=headers, stream=httpx.ByteStream(b"abc"))
    with patch("app.proxy.build_safe_async_client", transport(serve)):
        r = client.get("/api/v1/stream", params={"token": tok},
                       headers={"Range": "bytes=3-", "If-Range": '"old"'})
    assert r.status_code in (416, 502)


def save_job(tmp_path):
    directory = tmp_path / "omnidown_job_sample"
    directory.mkdir()
    out = directory / "clip.mp4"
    out.write_bytes(b"12345")
    job = proxy._TranscodeJob(job_id="completed", filename=out.name, out_path=str(out),
                              tmp_dir=str(directory), status="completed", progress_pct=100)
    proxy.store.put_job(job)
    return out


def test_completed_job_restored_and_missing_or_changed_file_never_served(tmp_path):
    out = save_job(tmp_path)
    storage.reset_db_connection_for_tests()
    fresh = proxy._TokenStore()
    with patch.object(proxy, "store", fresh):
        assert client.get("/api/v1/jobs/completed/download").content == b"12345"
        out.write_bytes(b"x")
        assert client.get("/api/v1/jobs/completed/download").status_code == 404
        st = client.get("/api/v1/jobs/completed").json()
        assert st["status"] == "interrupted" and st["download_url"] is None
        out.unlink()
        assert client.get("/api/v1/jobs/completed/download").status_code == 404


def test_interrupted_job_restored_without_unattended_execution():
    job = proxy._TranscodeJob(job_id="processing", status="running", progress_pct=27)
    proxy.store.put_job(job)
    restored = proxy._TokenStore().get_job("processing")
    assert restored.status == "interrupted" and restored.progress_pct == 27


def test_outputs_cannot_be_restored_from_other_directories(tmp_path):
    private = tmp_path / "unrelated"
    private.write_bytes(b"unrelated")
    job = proxy._TranscodeJob(job_id="unknown", status="completed", filename=private.name,
                               tmp_dir=str(tmp_path), out_path=str(private))
    proxy.store.put_job(job)
    assert client.get("/api/v1/jobs/unknown/download").status_code == 404


async def test_cancel_stops_worker_and_remembers_cancellation(monkeypatch):
    token = proxy.register_proxy_token(PUBLIC + "/file.mp4")
    started, stopped = asyncio.Event(), asyncio.Event()

    async def fake_worker(job, *args):
        job.status = "running"
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(proxy, "_run_async_ffmpeg_job", fake_worker)
    req = TranscodeJobCreateRequest(token=token, request_id="a" * 32)
    j = await proxy.create_transcode_job(req)
    await asyncio.wait_for(started.wait(), 1)
    assert (await proxy.create_transcode_job(req)).job_id == j.job_id
    for _ in range(2):
        assert (await proxy.cancel_transcode_job(j.job_id)).status == "cancelled"
    await asyncio.wait_for(stopped.wait(), 1)
    assert proxy._TokenStore().get_job(j.job_id).status == "cancelled"


async def test_prefetch_retries_only_broken_segment_preserving_order(tmp_path):
    count = {}
    manifest = "#EXTM3U\n#EXTINF:1,\n1.ts\n#EXTINF:1,\n2.ts\n#EXT-X-ENDLIST\n"
    async def respond(request):
        key = request.url.path
        count[key] = count.get(key, 0) + 1
        if key.endswith(".m3u8"):
            return httpx.Response(200, text=manifest)
        if key == "/1.ts" and count[key] == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=key.encode())
    with patch("app.accelerator.build_safe_async_client", transport(respond)):
        out = await accelerator.concurrent_hls_prefetch_ts(PUBLIC + "/clip.m3u8", {}, str(tmp_path))
    assert out and Path(out).read_bytes() == b"/1.ts/2.ts"
    assert count["/1.ts"] == 2 and count["/2.ts"] == 1


async def test_invalid_output_rejected(tmp_path):
    out = tmp_path / "not-media.mp4"
    out.write_bytes(b"<html>Bad gateway</html>")
    with pytest.raises(ValueError):
        await proxy.verify_media_output(str(out), "mux_mp4", expected_duration=6, require_audio=True)


def test_active_temp_files_survive_cache_maintenance(tmp_path):
    folder = tmp_path / "omnidown_job_test"
    folder.mkdir()
    (folder / "file").write_bytes(b"working")
    os.utime(folder, (time.time() - 7200, time.time() - 7200))
    with storage.active_workspace(folder):
        storage.enforce_temp_cache_quota(0, 0)
        assert folder.is_dir()
    storage.enforce_temp_cache_quota(0, 0)
    assert not folder.exists()


def test_same_height_keeps_h264_and_hevc():
    from app.extractors.universal_ytdlp import _build_variants_from_info

    info = {
        "formats": [
            {
                "url": "https://93.184.216.34/a.mp4",
                "height": 1080,
                "vcodec": "avc1",
                "acodec": "mp4a",
                "ext": "mp4",
                "tbr": 2000,
                "protocol": "https",
            },
            {
                "url": "https://93.184.216.34/b.mp4",
                "height": 1080,
                "vcodec": "hev1",
                "acodec": "none",
                "ext": "mp4",
                "tbr": 1800,
                "protocol": "https",
            },
            {
                "url": "https://93.184.216.34/audio.m4a",
                "height": None,
                "vcodec": "none",
                "acodec": "mp4a",
                "ext": "m4a",
                "abr": 128,
                "protocol": "https",
            },
        ]
    }
    variants, _ = _build_variants_from_info(info, safe_base="clip", default_headers={})
    labels = " ".join(v.label for v in variants if not v.is_audio_only)
    assert "H.264" in labels and "HEVC" in labels


def test_same_height_same_codec_keeps_only_the_higher_bitrate():
    from app.extractors.universal_ytdlp import _build_variants_from_info

    info = {
        "formats": [
            {
                "url": "https://93.184.216.34/low.mp4",
                "height": 720,
                "vcodec": "avc1",
                "acodec": "mp4a",
                "ext": "mp4",
                "tbr": 800,
                "protocol": "https",
            },
            {
                "url": "https://93.184.216.34/high.mp4",
                "height": 720,
                "vcodec": "avc1",
                "acodec": "mp4a",
                "ext": "mp4",
                "tbr": 1600,
                "protocol": "https",
            },
        ]
    }
    variants, _ = _build_variants_from_info(info, safe_base="clip", default_headers={})
    video = [v for v in variants if not v.is_audio_only]
    assert len(video) == 1
    assert video[0].bitrate == 1600


def test_same_height_same_codec_keeps_progressive_and_mux():
    from app.extractors.universal_ytdlp import _build_variants_from_info

    info = {
        "formats": [
            {
                "url": "https://93.184.216.34/both.mp4",
                "height": 1080,
                "vcodec": "avc1",
                "acodec": "mp4a",
                "ext": "mp4",
                "tbr": 2000,
                "protocol": "https",
            },
            {
                "url": "https://93.184.216.34/video.mp4",
                "height": 1080,
                "vcodec": "avc1",
                "acodec": "none",
                "ext": "mp4",
                "tbr": 2500,
                "protocol": "https",
            },
            {
                "url": "https://93.184.216.34/audio.m4a",
                "vcodec": "none",
                "acodec": "mp4a",
                "ext": "m4a",
                "abr": 128,
                "protocol": "https",
            },
        ]
    }
    variants, _ = _build_variants_from_info(info, safe_base="clip", default_headers={})
    video = [v for v in variants if not v.is_audio_only]
    assert len(video) == 2
    assert any("音视频合并" in v.label for v in video)
    assert any("音视频合并" not in v.label for v in video)

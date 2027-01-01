"""TDD tests for hardware H.264 acceleration probing, runtime fallback, and full-pipeline multi-CDN failover."""
from __future__ import annotations

import io
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import proxy as proxy_mod
from app.binaries import resolve_ffmpeg, resolve_ffprobe
from app.main import app
from app.models import ExtractedMedia, GalleryImage
from app.proxy import register_proxy_token, register_task_media


@pytest.fixture(scope="module")
def sample_media_bytes(tmp_path_factory):
    ffmpeg_bin = resolve_ffmpeg()
    if not ffmpeg_bin:
        pytest.skip("ffmpeg unavailable")
    work = tmp_path_factory.mktemp("hw_failover")
    mp4_path = work / "sample_hevc_or_h264.mp4"
    # Use mpeg4 video + aac audio so h264_mp4 ALWAYS triggers real re-encoding!
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=24:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            "-shortest",
            str(mp4_path),
        ],
        check=True,
    )
    img_buf = io.BytesIO()
    Image.new("RGB", (120, 90), (40, 120, 200)).save(img_buf, format="JPEG", quality=88)
    return mp4_path.read_bytes(), img_buf.getvalue()


@pytest.fixture(scope="module")
def failover_server(sample_media_bytes):
    mp4_bytes, jpg_bytes = sample_media_bytes
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            hits.append(self.path)
            if self.path.startswith("/broken_403"):
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"Forbidden")
                return
            if self.path.startswith("/broken_html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"<html><body>WAF block</body></html>")
                return
            if self.path.startswith("/good.mp4"):
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(mp4_bytes)))
                self.end_headers()
                self.wfile.write(mp4_bytes)
                return
            if self.path.startswith("/good.jpg"):
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg_bytes)))
                self.end_headers()
                self.wfile.write(jpg_bytes)
                return
            self.send_response(404)
            self.end_headers()

        def do_HEAD(self):
            hits.append("HEAD:" + self.path)
            if self.path.startswith("/broken_403"):
                self.send_response(403)
                self.end_headers()
                return
            if self.path.startswith("/broken_html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                return
            if self.path.startswith("/good.mp4"):
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(mp4_bytes)))
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", hits
    finally:
        srv.shutdown()
        srv.server_close()


def test_hwaccel_env_off_and_encoder_args(monkeypatch):
    from app import hwaccel

    hwaccel.reset_hwaccel_cache_for_tests()
    monkeypatch.setenv("OMNIDOWN_HWACCEL", "off")
    info = hwaccel.detect_best_h264_encoder(force_refresh=True)
    assert info["encoder"] == "libx264"
    assert info["hardware"] is False

    assert "-c:v" in hwaccel.h264_encode_args("libx264")
    assert "h264_videotoolbox" in hwaccel.h264_encode_args("h264_videotoolbox")
    assert "h264_nvenc" in hwaccel.h264_encode_args("h264_nvenc")
    assert "h264_qsv" in hwaccel.h264_encode_args("h264_qsv")
    assert "h264_vaapi" in hwaccel.h264_encode_args("h264_vaapi")
    assert "h264_amf" in hwaccel.h264_encode_args("h264_amf")


def test_hwaccel_real_probe_runs_cleanly(monkeypatch):
    from app import hwaccel

    hwaccel.reset_hwaccel_cache_for_tests()
    monkeypatch.delenv("OMNIDOWN_HWACCEL", raising=False)
    info = hwaccel.detect_best_h264_encoder(force_refresh=True)
    assert info["encoder"] in {
        "h264_videotoolbox",
        "h264_nvenc",
        "h264_qsv",
        "h264_vaapi",
        "h264_amf",
        "libx264",
    }
    assert isinstance(info["hardware"], bool)
    assert isinstance(info["probed"], bool)


def test_hwaccel_runtime_failure_falls_back_to_libx264(monkeypatch, failover_server, tmp_path):
    from app import hwaccel

    base_url, _ = failover_server
    monkeypatch.setattr(proxy_mod, "validate_public_url", lambda u, **kw: u)
    # Force an encoder name that is guaranteed to fail at runtime in FFmpeg,
    # verifying the fallback path retries cleanly with libx264.
    monkeypatch.setattr(
        hwaccel,
        "detect_best_h264_encoder",
        lambda *a, **kw: {"encoder": "h264_nvenc", "hardware": True, "probed": True},
    )
    monkeypatch.setattr(
        proxy_mod,
        "detect_best_h264_encoder",
        lambda *a, **kw: {"encoder": "h264_nvenc", "hardware": True, "probed": True},
    )

    tok = register_proxy_token(
        f"{base_url}/good.mp4",
        filename="fallback_hw.mp4",
        content_type="video/mp4",
        duration_seconds=2.0,
    )
    client = TestClient(app)
    resp = client.get(f"/api/v1/stream?token={tok}&h264=true")
    assert resp.status_code == 200
    out_file = tmp_path / "out.mp4"
    out_file.write_bytes(resp.content)
    ffprobe = resolve_ffprobe()
    if ffprobe:
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "stream=codec_name,codec_type", "-of", "json", str(out_file)],
            capture_output=True,
            text=True,
            check=True,
        )
        streams = json.loads(probe.stdout)["streams"]
        vcodecs = [s["codec_name"] for s in streams if s["codec_type"] == "video"]
        assert "h264" in vcodecs


def test_multi_cdn_failover_across_all_processing_pipelines(monkeypatch, failover_server):
    base_url, hits = failover_server
    hits.clear()
    monkeypatch.setattr(proxy_mod, "validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.accelerator.validate_public_url", lambda u, **kw: u)

    tok = register_proxy_token(
        f"{base_url}/broken_403.mp4",
        fallback_urls=[f"{base_url}/broken_html.mp4", f"{base_url}/good.mp4"],
        filename="cdn_test.mp4",
        content_type="video/mp4",
        duration_seconds=2.0,
    )

    with TestClient(app) as client:
        # 1. H.264 transcode via /stream?h264=true
        r_h264 = client.get(f"/api/v1/stream?token={tok}&h264=true")
        assert r_h264.status_code == 200 and len(r_h264.content) > 1000

        # 2. Audio extraction via /audio
        r_aud = client.get(f"/api/v1/audio?token={tok}&format=mp3")
        assert r_aud.status_code == 200 and len(r_aud.content) > 500

        # 3. GIF conversion via /gif
        r_gif = client.get(f"/api/v1/gif?token={tok}")
        assert r_gif.status_code == 200 and r_gif.content.startswith((b"GIF87a", b"GIF89a"))

        # 4. Async transcode job via /jobs
        r_job = client.post("/api/v1/jobs", json={"token": tok, "mode": "h264_mp4", "use_aria2": False})
        assert r_job.status_code == 200
        job_id = r_job.json()["job_id"]
        final_status = None
        for _ in range(120):
            st = client.get(f"/api/v1/jobs/{job_id}").json()
            if st["status"] in ("completed", "failed"):
                final_status = st
                break
            time.sleep(0.1)
        assert final_status and final_status["status"] == "completed", final_status
        r_dl = client.get(final_status["download_url"])
        assert r_dl.status_code == 200 and len(r_dl.content) > 1000

        # 5. Gallery ZIP multi-CDN failover
        img_tok = register_proxy_token(
            f"{base_url}/broken_403.jpg",
            fallback_urls=[f"{base_url}/broken_html.jpg", f"{base_url}/good.jpg"],
            filename="img01.jpg",
            content_type="image/jpeg",
        )
        media = ExtractedMedia(
            task_id="zipfailover01",
            platform="xiaohongshu",
            platform_label="小红书",
            source_url="https://www.xiaohongshu.com/explore/abcdef0123456789abcdef01",
            resolved_url="https://www.xiaohongshu.com/explore/abcdef0123456789abcdef01",
            title="CDN图集",
            author="tester",
            media_kind="gallery",
            gallery=[
                GalleryImage(
                    index=1,
                    preview_url=f"/api/v1/thumb?token={img_tok}",
                    download_url=f"/api/v1/stream?token={img_tok}",
                )
            ],
            zip_download_url="/api/v1/zip?task_id=zipfailover01",
            extractor_engine="test",
            created_at="2027-01-01T00:00:00Z",
        )
        register_task_media(media)
        r_zip = client.get("/api/v1/zip?task_id=zipfailover01")
        assert r_zip.status_code == 200 and r_zip.content[:2] == b"PK"


def test_health_lists_weixin_and_engine_reports_hwaccel():
    client = TestClient(app)
    health = client.get("/api/v1/health").json()
    ids = [p["id"] for p in health["supported_platforms"]]
    assert "weixin" in ids
    assert "hwaccel_encoder" in health

    engine = client.get("/api/v1/system/engine").json()
    assert "hwaccel_encoder" in engine
    assert "hwaccel_available" in engine


@pytest.mark.asyncio
async def test_resolve_reachable_url_recovers_when_cdn_rejects_range(monkeypatch, sample_media_bytes):
    mp4_bytes, _ = sample_media_bytes
    monkeypatch.setattr(proxy_mod, "validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)

    class RangeStrictHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/no_range_ok.mp4":
                if self.headers.get("Range"):
                    self.send_response(416)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(mp4_bytes)))
                self.end_headers()
                self.wfile.write(mp4_bytes)
                return
            self.send_response(403)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), RangeStrictHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        entry = proxy_mod.ProxyEntry(
            target_url=f"{base}/broken.mp4",
            headers={},
            fallback_urls=[f"{base}/no_range_ok.mp4"],
            filename="strict.mp4",
            content_type="video/mp4",
        )
        chosen = await proxy_mod._resolve_reachable_url(entry)
        assert chosen == f"{base}/no_range_ok.mp4"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_prefetch_with_fallback_recovers_when_primary_fails_full_fetch(
    monkeypatch, sample_media_bytes, tmp_path
):
    mp4_bytes, _ = sample_media_bytes
    monkeypatch.setattr(proxy_mod, "validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.accelerator.validate_public_url", lambda u, **kw: u)

    class FlakyPrimaryHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/flaky.mp4":
                # Passes Range probe (bytes=0-1023) but returns 500 on full download!
                if self.headers.get("Range"):
                    self.send_response(206)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Range", f"bytes 0-1023/{len(mp4_bytes)}")
                    self.send_header("Content-Length", "1024")
                    self.end_headers()
                    self.wfile.write(mp4_bytes[:1024])
                    return
                self.send_response(500)
                self.end_headers()
                return
            if self.path == "/backup.mp4":
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(mp4_bytes)))
                self.end_headers()
                self.wfile.write(mp4_bytes)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), FlakyPrimaryHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        entry = proxy_mod.ProxyEntry(
            target_url=f"{base}/flaky.mp4",
            headers={},
            fallback_urls=[f"{base}/backup.mp4"],
            filename="flaky.mp4",
            content_type="video/mp4",
        )
        local_path, used_url = await proxy_mod._prefetch_with_fallback(
            entry,
            str(tmp_path),
            "downloaded.mp4",
            use_aria2=False,
        )
        assert used_url == f"{base}/backup.mp4"
        assert Path(local_path).read_bytes() == mp4_bytes
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_mux_or_transcode_preserves_cover_before_dropping_on_adtstoasc_failure(
    monkeypatch, sample_media_bytes, tmp_path
):
    """When -bsf:a aac_adtstoasc fails on an input, _mux_or_transcode_mp4 must retry without aac_adtstoasc
    WHILE KEEPING cover art instead of prematurely discarding attached_pic."""
    ffmpeg_bin = resolve_ffmpeg()
    ffprobe_bin = resolve_ffprobe()
    if not ffmpeg_bin or not ffprobe_bin:
        pytest.skip("ffmpeg/ffprobe unavailable")

    mp4_bytes, jpg_bytes = sample_media_bytes
    monkeypatch.setattr(proxy_mod, "validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/v.mp4":
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(mp4_bytes)))
                self.end_headers()
                self.wfile.write(mp4_bytes)
                return
            if self.path == "/cover.jpg":
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg_bytes)))
                self.end_headers()
                self.wfile.write(jpg_bytes)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    real_run = subprocess.run

    def _reject_adtstoasc(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "aac_adtstoasc" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error initializing bitstream filter: aac_adtstoasc")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(proxy_mod.subprocess, "run", _reject_adtstoasc)
    try:
        entry = proxy_mod.ProxyEntry(
            target_url=f"{base}/v.mp4",
            headers={},
            filename="keep_cover.mp4",
            content_type="video/mp4",
            meta_title="保留封面测试",
            meta_author="Omni",
            cover_target_url=f"{base}/cover.jpg",
            duration_seconds=2.0,
        )
        out_path = await proxy_mod._mux_or_transcode_mp4(entry, str(tmp_path), force_h264=False)
        probe = json.loads(
            real_run(
                [ffprobe_bin, "-v", "error", "-show_streams", "-of", "json", out_path],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        has_pic = any(s.get("disposition", {}).get("attached_pic") == 1 for s in probe.get("streams", []))
        assert has_pic is True, "Cover art should be preserved when only aac_adtstoasc failed"
    finally:
        srv.shutdown()
        srv.server_close()

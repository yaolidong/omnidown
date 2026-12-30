from __future__ import annotations

import asyncio
import hashlib
import io
import json
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.binaries import resolve_ffmpeg, resolve_ffprobe
from app.cookies import get_cookie, set_cookie, write_netscape_cookie_tempfile
from app.extractors import playlist as playlist_mod
from app.extractors import universal_ytdlp as universal_mod
from app.main import app
from app.proxy import _ffmpeg_headers_arg, register_proxy_token
from app.sanitizer import build_safe_async_client
from app.security import reset_rate_limiter_for_tests
from app.updater import hot_update_ytdlp


def _probe_json(file_path: str) -> dict:
    ffprobe = resolve_ffprobe()
    assert ffprobe is not None
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name:format=duration",
            "-of",
            "json",
            file_path,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_redirect_hop_ssrf_blocked_by_safe_async_client(sample_public_dns):
    """Verify a 302 redirect from a public URL to 127.0.0.1 / 169.254.169.254 is blocked before connecting."""

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "example.com":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/api/v1/health"})
        raise AssertionError(f"Should never have sent request to private redirect target: {request.url}")

    transport = httpx.MockTransport(_handler)

    async def _run():
        async with build_safe_async_client(transport=transport) as client:
            with pytest.raises(ValueError, match="Private or reserved IP|Localhost"):
                await client.get("https://example.com/public-video.mp4")

    asyncio.run(_run())


def test_crlf_injection_sanitized_in_ffmpeg_headers_and_cookies(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(tmp_path))
    malicious_headers = {
        "User-Agent": "Mozilla/5.0\r\nX-Injected: pwned",
        "Referer": "https://example.com/\nEvil: yes",
        "Host": "should-be-dropped.example.com",
    }
    hdr_arg = _ffmpeg_headers_arg(malicious_headers)
    assert "X-Injected:" not in hdr_arg.splitlines()[1]
    assert hdr_arg.count("\r\n") == 2
    assert "Host:" not in hdr_arg

    set_cookie("weibo", "SUB=abc123;\r\nX-Evil=1;\tSUBP=xyz")
    cleaned = get_cookie("weibo")
    assert cleaned is not None
    assert "\r" not in cleaned and "\n" not in cleaned and "\t" not in cleaned

    ck_file = write_netscape_cookie_tempfile(cleaned, "weibo.com\r\nevil.com")
    try:
        lines = Path(ck_file).read_text(encoding="utf-8").splitlines()
        assert all(ln.startswith("#") or ln.count("\t") == 6 for ln in lines)
    finally:
        Path(ck_file).unlink(missing_ok=True)


def test_localfile_thumbnail_confinement_blocks_arbitrary_files(tmp_path: Path):
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("top-secret", encoding="utf-8")
    tok = register_proxy_token(
        f"localfile://{secret_file}",
        filename="preview.jpg",
        content_type="image/jpeg",
    )
    client = TestClient(app)
    resp = client.get(f"/api/v1/thumb?token={tok}")
    assert resp.status_code == 404


def test_xff_spoofing_ignored_and_remote_sensitive_endpoints_isolated(monkeypatch):
    monkeypatch.delenv("OMNIDOWN_API_KEY", raising=False)
    monkeypatch.delenv("OMNIDOWN_TRUST_PROXY", raising=False)
    monkeypatch.setenv("OMNIDOWN_RATE_LIMIT_PER_MIN", "5")
    reset_rate_limiter_for_tests()

    client = TestClient(app)
    # Sending rotating X-Forwarded-For headers must NOT bypass per-IP rate limiting when OMNIDOWN_TRUST_PROXY is off
    codes = []
    for i in range(7):
        r = client.post(
            "/api/v1/extract",
            headers={"X-Forwarded-For": f"203.0.113.{i + 1}"},
            json={"text": "not-a-url"},
        )
        codes.append(r.status_code)
    assert 429 in codes
    reset_rate_limiter_for_tests()

    # Simulate non-loopback LAN/WAN client when OMNIDOWN_API_KEY is unset
    async def _run_remote():
        transport = httpx.ASGITransport(app=app, client=("198.51.100.42", 54321))
        async with httpx.AsyncClient(transport=transport, base_url="http://omnidown.lan") as ac:
            r_cookie = await ac.post("/api/v1/settings/browser-cookies/import", json={"browser": "chrome"})
            assert r_cookie.status_code == 403

            r_upd = await ac.post("/api/v1/system/update-ytdlp")
            assert r_upd.status_code == 403

            r_eng = await ac.get("/api/v1/system/engine")
            assert r_eng.status_code == 200
            eng_data = r_eng.json()
            # Absolute host directories must be redacted to basenames for unauthenticated remote callers
            assert "/" not in (eng_data["data_dir"] or "")
            assert eng_data["local_browsers"] == []

    asyncio.run(_run_remote())


def test_dash_split_stream_audio_extract_and_synchronized_clipping(tmp_path: Path):
    """Verify DASH split video-only + audio-only streams support both /audio extraction and synchronized /jobs clipping."""
    ffmpeg = resolve_ffmpeg()
    assert ffmpeg is not None

    video_only = tmp_path / "dash_video_only.mp4"
    audio_only = tmp_path / "dash_audio_only.m4a"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x180:rate=15",
            "-t",
            "5",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(video_only),
        ],
        check=True,
    )
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=660:duration=5",
            "-c:a",
            "aac",
            str(audio_only),
        ],
        check=True,
    )

    dash_tok = register_proxy_token(
        str(video_only),
        audio_url_for_mux=str(audio_only),
        filename="dash_sample.mp4",
        content_type="video/mp4",
        meta_title="DASH Sync Clip",
        meta_author="OmniDown Tester",
        duration_seconds=5.0,
    )

    with patch("app.proxy.validate_public_url", side_effect=lambda u, **kw: u):
        client = TestClient(app)
        # 1. Direct /api/v1/audio on a DASH video-only token must succeed using audio_url_for_mux
        aud_resp = client.get(f"/api/v1/audio?token={dash_tok}&format=mp3&start_time=00:01&end_time=00:03")
        assert aud_resp.status_code == 200
        mp3_out = tmp_path / "dash_extracted.mp3"
        mp3_out.write_bytes(aud_resp.content)
        aud_probe = _probe_json(str(mp3_out))
        assert any(s["codec_type"] == "audio" for s in aud_probe["streams"])
        assert 1.5 <= float(aud_probe["format"]["duration"]) <= 2.6

        # 2. Async /api/v1/jobs video clip (00:01 ~ 00:03) on split DASH streams must keep BOTH video & audio clipped to ~2s
        async def _poll_clip():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                cr = await ac.post(
                    "/api/v1/jobs",
                    json={
                        "token": dash_tok,
                        "mode": "h264_mp4",
                        "start_time": "00:01",
                        "end_time": "00:03",
                        "use_aria2": False,
                    },
                )
                assert cr.status_code == 200
                jid = cr.json()["job_id"]
                for _ in range(40):
                    await asyncio.sleep(0.15)
                    st = (await ac.get(f"/api/v1/jobs/{jid}")).json()
                    if st["status"] == "completed":
                        dl = await ac.get(st["download_url"])
                        assert dl.status_code == 200
                        return dl.content
                    assert st["status"] != "failed", st
                raise AssertionError("DASH clip job timed out")

        clipped_bytes = asyncio.run(_poll_clip())
        clipped_mp4 = tmp_path / "dash_clipped.mp4"
        clipped_mp4.write_bytes(clipped_bytes)
        v_probe = _probe_json(str(clipped_mp4))
        ctypes = {s["codec_type"] for s in v_probe["streams"]}
        assert "video" in ctypes and "audio" in ctypes
        assert 1.5 <= float(v_probe["format"]["duration"]) <= 2.6


def test_hot_updater_rebinds_live_extractor_modules_and_rejects_untrusted_origin(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(tmp_path))

    # 1. Untrusted wheel origin must be rejected even with valid SHA-256
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("yt_dlp/__init__.py", "from . import version\nclass YoutubeDL:\n    pass\n")
        zf.writestr("yt_dlp/version.py", '__version__ = "2099.12.31"\n')
    wheel_bytes = buf.getvalue()
    sha = hashlib.sha256(wheel_bytes).hexdigest()

    async def _mock_evil_origin(self, url, headers=None):
        return httpx.Response(
            200,
            json={
                "info": {"version": "2099.12.31"},
                "urls": [
                    {
                        "packagetype": "bdist_wheel",
                        "filename": "yt_dlp-2099.12.31-py3-none-any.whl",
                        "url": "https://evil.example.org/yt_dlp-2099.12.31-py3-none-any.whl",
                        "digests": {"sha256": sha},
                    }
                ],
            },
            request=httpx.Request("GET", str(url)),
        )

    with patch.object(httpx.AsyncClient, "get", new=_mock_evil_origin):
        with pytest.raises(RuntimeError, match="非官方 PyPI"):
            asyncio.run(hot_update_ytdlp(force=True))

    # 2. Trusted PyPI wheel hot-update must rebind universal_ytdlp.yt_dlp and playlist.yt_dlp immediately
    async def _mock_trusted_pypi(self, url, headers=None):
        u = str(url)
        if u.endswith("/json"):
            return httpx.Response(
                200,
                json={
                    "info": {"version": "2099.12.31"},
                    "urls": [
                        {
                            "packagetype": "bdist_wheel",
                            "filename": "yt_dlp-2099.12.31-py3-none-any.whl",
                            "url": "https://files.pythonhosted.org/packages/py3/y/yt_dlp/yt_dlp-2099.12.31-py3-none-any.whl",
                            "digests": {"sha256": sha},
                        }
                    ],
                },
                request=httpx.Request("GET", u),
            )
        return httpx.Response(200, content=wheel_bytes, request=httpx.Request("GET", u))

    import shutil
    import sys
    from app.updater import _reload_ytdlp_modules

    try:
        with patch.object(httpx.AsyncClient, "get", new=_mock_trusted_pypi):
            res = asyncio.run(hot_update_ytdlp(force=True))
            assert res["updated"] is True
            assert res["current_version"] == "2099.12.31"
            assert universal_mod.yt_dlp.version.__version__ == "2099.12.31"
            assert playlist_mod.yt_dlp.version.__version__ == "2099.12.31"
    finally:
        mock_plugins = str(tmp_path / "plugins")
        shutil.rmtree(mock_plugins, ignore_errors=True)
        while mock_plugins in sys.path:
            sys.path.remove(mock_plugins)
        monkeypatch.delenv("OMNIDOWN_DATA_DIR", raising=False)
        _reload_ytdlp_modules()
        while str(Path(mock_plugins)) in sys.path:
            sys.path.remove(str(Path(mock_plugins)))

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import http.cookiejar
import importlib.util
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app import accelerator, binaries, browser_cookies, cookies, diagnostics, extract_errors, proxy, sanitizer, security
from app.extractors import douyin, kuaishou, playlist, uge_sniffer, universal_ytdlp, xiaohongshu
from app.main import app

client = TestClient(app)
REPO_ROOT = Path(__file__).resolve().parents[2]


def _clear_net_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "OMNIDOWN_ALLOW_FAKE_IP",
        "OMNIDOWN_HTTP_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "OMNIDOWN_API_KEY",
        "OMNIDOWN_TRUST_PROXY",
        "OMNIDOWN_CORS_ORIGINS",
        "OMNIDOWN_ALLOWED_HOSTS",
    ):
        monkeypatch.delenv(key, raising=False)
    with sanitizer._DNS_CACHE_LOCK:
        sanitizer._DNS_OK_CACHE.clear()
    security.reset_rate_limiter_for_tests()


def _make_sample_mp4(path: Path, duration: float = 1.2) -> None:
    ff = binaries.resolve_ffmpeg()
    assert ff is not None
    subprocess.run(
        [
            ff,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration={duration}:size=160x120:rate=10",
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
            str(path),
        ],
        check=True,
    )


# ---------------------------------------------------------------------------
# C1. Docker + yt-dlp YouTube JS runtime (Deno & Node 22+)
# ---------------------------------------------------------------------------


def test_c1_requirements_and_dockerfile_js_runtime_and_ejs():
    reqs = (REPO_ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8")
    assert "yt-dlp[default]>=2026.10.26" in reqs

    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    copy_line = "COPY --from=denoland/deno:bin /deno /usr/local/bin/deno"
    assert copy_line in dockerfile
    after_copy = dockerfile.split(copy_line, 1)[1].lstrip().splitlines()[0].strip()
    assert after_copy == "RUN deno --version"


def test_c1_ytdlp_and_playlist_configure_deno_and_node_js_runtimes(monkeypatch: pytest.MonkeyPatch):
    captured: list[dict] = []

    class _FakeYDL:
        def __init__(self, opts):
            captured.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            return {"id": "abc", "title": "demo", "entries": []}

    monkeypatch.setattr(universal_ytdlp.yt_dlp, "YoutubeDL", _FakeYDL)
    monkeypatch.setattr(playlist.yt_dlp, "YoutubeDL", _FakeYDL)

    monkeypatch.setattr(universal_ytdlp, "resolve_deno", lambda: None)
    monkeypatch.setattr(playlist, "resolve_deno", lambda: None)
    universal_ytdlp._extract_sync("https://www.youtube.com/watch?v=dQw4w9WgXcQ", None)
    playlist._inspect_sync("https://www.youtube.com/playlist?list=PL123", None, 10)
    assert captured[0]["js_runtimes"] == {"deno": {}, "node": {}}
    assert captured[1]["js_runtimes"] == {"deno": {}, "node": {}}

    captured.clear()
    monkeypatch.setattr(universal_ytdlp, "resolve_deno", lambda: "/bundle/bin/deno")
    monkeypatch.setattr(playlist, "resolve_deno", lambda: "/bundle/bin/deno")
    universal_ytdlp._extract_sync("https://www.youtube.com/watch?v=dQw4w9WgXcQ", None)
    playlist._inspect_sync("https://www.youtube.com/playlist?list=PL123", None, 10)
    assert captured[0]["js_runtimes"] == {"deno": {"path": "/bundle/bin/deno"}, "node": {}}
    assert captured[1]["js_runtimes"] == {"deno": {"path": "/bundle/bin/deno"}, "node": {}}


def test_c1_resolve_deno_and_ensure_runtime_path_prepends_sidecar_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    sidecar_dir = tmp_path / "sidecar"
    bin_dir = sidecar_dir / "bin"
    bin_dir.mkdir(parents=True)
    fake_exe = sidecar_dir / "omnidown-sidecar"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_deno = bin_dir / "deno"
    fake_deno.write_text("#!/bin/sh\necho deno 2.3.1\n", encoding="utf-8")
    fake_deno.chmod(fake_deno.stat().st_mode | stat.S_IEXEC)

    monkeypatch.delenv("OMNIDOWN_DENO_BIN", raising=False)
    monkeypatch.setattr(binaries.sys, "executable", str(fake_exe))
    monkeypatch.setattr(binaries.sys, "frozen", True, raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    updated = binaries.ensure_runtime_path()
    parts = updated.split(os.pathsep)
    assert parts[0] == str(sidecar_dir.resolve())
    assert parts[1] == str(bin_dir.resolve())
    assert binaries.resolve_deno() == str(fake_deno.resolve())

    # OMNIDOWN_DENO_BIN takes highest precedence when executable
    override_deno = tmp_path / "custom_deno"
    override_deno.write_text("#!/bin/sh\necho deno 2.4.0\n", encoding="utf-8")
    override_deno.chmod(override_deno.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("OMNIDOWN_DENO_BIN", str(override_deno))
    assert binaries.resolve_deno() == str(override_deno)


def test_c1_diagnostics_executes_deno_and_reports_js_solver(monkeypatch: pytest.MonkeyPatch):
    calls: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        assert kwargs.get("timeout") == 3
        if cmd[0] == "/opt/bad-deno":
            return SimpleNamespace(stdout="", returncode=127)
        if cmd[0] == "/usr/bin/node":
            return SimpleNamespace(stdout="v22.14.0\n", returncode=0)
        return SimpleNamespace(stdout="deno 2.3.5\n", returncode=0)

    monkeypatch.setattr(diagnostics, "resolve_deno", lambda: "/opt/bad-deno")
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "/usr/bin/node" if name == "node" else None)
    monkeypatch.setattr(diagnostics.subprocess, "run", _fake_run)
    # Broken deno must NOT short-circuit; falls back to Node >= 22
    assert diagnostics.js_runtime_available() is True
    assert calls == [["/opt/bad-deno", "--version"], ["/usr/bin/node", "--version"]]

    # Broken deno with no node => False
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: None)
    assert diagnostics.js_runtime_available() is False

    # OSError launching deno => False
    monkeypatch.setattr(
        diagnostics.subprocess,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("Exec format error")),
    )
    assert diagnostics.js_runtime_available() is False

    # Diagnostics payload exposes js_solver_available reflecting yt_dlp_ejs
    monkeypatch.setattr(diagnostics.importlib.util, "find_spec", lambda name: object() if name == "yt_dlp_ejs" else None)
    assert diagnostics.js_solver_available() is True
    resp = client.get("/api/v1/system/diagnostics")
    assert resp.status_code == 200
    assert resp.json()["js_solver_available"] is True

    monkeypatch.setattr(diagnostics.importlib.util, "find_spec", lambda name: None)
    import yt_dlp.dependencies as ytdlp_deps
    monkeypatch.setattr(ytdlp_deps, "yt_dlp_ejs", None, raising=False)
    resp2 = client.get("/api/v1/system/diagnostics")
    assert resp2.status_code == 200
    assert resp2.json()["js_solver_available"] is False

    # Deno < 2.3.0 must be rejected and fall back to shutil.which('deno') or Node
    monkeypatch.setattr(diagnostics, "resolve_deno", lambda: "/opt/old-deno")
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "/usr/local/bin/deno" if name == "deno" else None)
    monkeypatch.setattr(
        diagnostics.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(
            stdout="deno 2.1.0\n" if cmd[0] == "/opt/old-deno" else "deno 2.3.5\n",
            returncode=0,
        ),
    )
    assert diagnostics.js_runtime_available() is True
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: None)
    assert diagnostics.js_runtime_available() is False


# ---------------------------------------------------------------------------
# C2 + C3 + I1 + I9. Security middleware
# ---------------------------------------------------------------------------


def test_c2_dns_rebinding_host_guard_and_loopback_check(monkeypatch: pytest.MonkeyPatch):
    _clear_net_env(monkeypatch)

    # Unauthenticated loopback with arbitrary external Host header must be blocked (403)
    for method, path in (
        ("GET", "/api/v1/health"),
        ("GET", "/api/v1/archive"),
        ("GET", "/api/v1/system/engine"),
        ("POST", "/api/v1/settings/browser-cookies/import"),
        ("OPTIONS", "/api/v1/extract"),
    ):
        r = client.request(
            method,
            path,
            headers={"Host": "rebind.evil.example:8080"},
            json={"browser": "chrome"} if method == "POST" else None,
        )
        assert r.status_code == 403, f"Expected 403 for {method} {path} with rebound Host"

    # Real 127.0.0.1 ephemeral client with rebound Host is also blocked and NOT treated as loopback
    async def _check_real_loopback():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 54321))
        async with httpx.AsyncClient(transport=transport, base_url="http://rebind.evil.example:8080") as ac:
            r = await ac.get("/api/v1/archive")
            assert r.status_code == 403
            r_health = await ac.get("/api/v1/health")
            assert r_health.status_code == 403
        # Malformed Host header is rejected
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as ac:
            r_bad = await ac.get("/api/v1/archive", headers={"Host": "evil@localhost"})
            assert r_bad.status_code == 403
            # IPv6 loopback Host & Origin are allowed
            r_v6 = await ac.get(
                "/api/v1/archive",
                headers={"Host": "[::1]:8080", "Origin": "http://[::1]:8080"},
            )
            assert r_v6.status_code == 200
            # LAN literal IP Host is allowed
            r_lan = await ac.get(
                "/api/v1/archive",
                headers={"Host": "192.168.3.7:8080", "Origin": "http://192.168.3.7:8080"},
            )
            assert r_lan.status_code == 200

    asyncio.run(_check_real_loopback())

    # Explicit OMNIDOWN_ALLOWED_HOSTS permits the configured reverse-proxy hostname
    monkeypatch.setenv("OMNIDOWN_ALLOWED_HOSTS", "dl.example.com")
    ok = client.get("/api/v1/health", headers={"Host": "dl.example.com"})
    assert ok.status_code == 200

    # docker-compose.yml documents OMNIDOWN_ALLOWED_HOSTS
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "OMNIDOWN_ALLOWED_HOSTS" in compose


def test_c3_https_reverse_proxy_same_host_origin_allowed(monkeypatch: pytest.MonkeyPatch):
    _clear_net_env(monkeypatch)
    monkeypatch.setenv("OMNIDOWN_API_KEY", "revproxy-secret")

    # Even with default OMNIDOWN_TRUST_PROXY=0, HTTPS-upgraded same-host Origin passes
    r_ok = client.post(
        "/api/v1/extract",
        headers={
            "Host": "dl.example.com",
            "Origin": "https://dl.example.com",
            "X-OmniDown-Key": "revproxy-secret",
        },
        json={"text": "no-url-here"},
    )
    assert r_ok.status_code == 400  # Reached handler, NOT blocked by 403

    # Untrusted cross-site Origin is still blocked with 403 even with valid API key
    r_bad = client.post(
        "/api/v1/extract",
        headers={
            "Host": "dl.example.com",
            "Origin": "https://evil.example",
            "X-OmniDown-Key": "revproxy-secret",
        },
        json={"text": "no-url-here"},
    )
    assert r_bad.status_code == 403

    # Unauthenticated loopback DNS rebinding with matching https://rebind.evil.example Origin is STILL blocked
    monkeypatch.delenv("OMNIDOWN_API_KEY", raising=False)
    r_rebind = client.post(
        "/api/v1/extract",
        headers={
            "Host": "rebind.evil.example:8080",
            "Origin": "https://rebind.evil.example:8080",
        },
        json={"text": "no-url-here"},
    )
    assert r_rebind.status_code == 403


def test_i1_cross_site_get_and_sec_fetch_site_blocked_except_nav_downloads(monkeypatch: pytest.MonkeyPatch):
    _clear_net_env(monkeypatch)

    # Untrusted Origin blocked on ALL /api/v1/ GET endpoints (not just mutating/settings)
    for path in ("/api/v1/archive", "/api/v1/system/engine", "/api/v1/system/diagnostics"):
        r = client.get(path, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403, f"Expected 403 on GET {path} with untrusted Origin"

    # Sec-Fetch-Site: cross-site without allowed Origin is blocked on GET endpoints
    for path in ("/api/v1/archive", "/api/v1/system/engine", "/api/v1/system/diagnostics", "/api/v1/stream?token=12345678"):
        r = client.get(path, headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors"})
        assert r.status_code == 403, f"Expected 403 on cross-site {path}"

    # Top-level navigate to non-download API endpoints is still blocked
    r_nav_diag = client.get(
        "/api/v1/system/diagnostics",
        headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"},
    )
    assert r_nav_diag.status_code == 403

    # /api/v1/health stays exempt
    r_health = client.get("/api/v1/health", headers={"Sec-Fetch-Site": "cross-site"})
    assert r_health.status_code == 200

    # Top-level navigation downloads are allowed
    r_sub = client.get(
        "/api/v1/subtitle?token=12345678",
        headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"},
    )
    assert r_sub.status_code == 404  # Reached route handler, not 403
    r_ext_zip = client.get(
        "/api/v1/clients/browser-extension.zip",
        headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"},
    )
    assert r_ext_zip.status_code in (200, 404)

    # Cross-site request WITH an allowed extension Origin is permitted
    r_ext_api = client.get(
        "/api/v1/archive",
        headers={
            "Sec-Fetch-Site": "cross-site",
            "Origin": "chrome-extension://abcdefghijklmnopabcdefghijklmnop",
        },
    )
    assert r_ext_api.status_code == 200


def test_i9_cors_origins_normalized_and_wildcard_rejected(monkeypatch: pytest.MonkeyPatch):
    _clear_net_env(monkeypatch)
    monkeypatch.setenv(
        "OMNIDOWN_CORS_ORIGINS",
        " * , HTTPS://UI.Example.COM/ , null , http://App.Example.ORG:3000/ ",
    )
    origins = security.get_allowed_cors_origins()
    assert "*" not in origins
    assert "null" not in origins
    assert "https://ui.example.com" in origins
    assert "http://app.example.org:3000" in origins

    r_ok = client.get("/api/v1/archive", headers={"Origin": "https://ui.example.com"})
    assert r_ok.status_code == 200
    r_upper = client.get("/api/v1/archive", headers={"Origin": "HTTPS://UI.EXAMPLE.COM/"})
    assert r_upper.status_code == 200
    r_bad = client.get("/api/v1/archive", headers={"Origin": "https://evil.example"})
    assert r_bad.status_code == 403


# ---------------------------------------------------------------------------
# C4. SSRF validate_public_url() hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://0177.0.0.1/secret",
        "http://0177.1/secret",
        "http://198.18.1/video.mp4",
        "http://0xc6120001/video.mp4",
        "http://3323068417/video.mp4",
        "http://0x7f.0.0.1/admin",
        "http://127.1/admin",
        "http://[::ffff:127.0.0.1]/admin",
        "http://[::ffff:198.18.0.1]/video.mp4",
        "http://localhost./api/v1/health",
        "http://redis:6379/",
        "http://metadata/",
        "http://nas.lan/video.mp4",
        "http://router.home/status",
        "http://1.0.0.127.in-addr.arpa/",
        "http://svc.internal/secret",
        "http://printer.local/info",
        "http://sub.localhost/secret",
    ],
)
def test_c4_validate_public_url_blocks_non_canonical_ips_and_internal_hosts_even_with_proxy(
    bad_url: str, monkeypatch: pytest.MonkeyPatch
):
    _clear_net_env(monkeypatch)
    monkeypatch.setenv("OMNIDOWN_HTTP_PROXY", "http://127.0.0.1:6152")
    monkeypatch.setenv("OMNIDOWN_ALLOW_FAKE_IP", "1")
    with patch("socket.getaddrinfo", side_effect=socket.gaierror(-2, "DNS failed")):
        with pytest.raises(ValueError):
            sanitizer.validate_public_url(bad_url)


def test_c4_validate_public_url_allows_canonical_public_ips_and_proxy_public_domain(
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_net_env(monkeypatch)
    assert sanitizer.validate_public_url("https://93.184.216.34/video.mp4").startswith("https://93.184.216.34")
    assert sanitizer.validate_public_url("https://[2606:2800:220:1:248:1893:25c8:1946]/video.mp4")

    monkeypatch.setenv("OMNIDOWN_HTTP_PROXY", "http://127.0.0.1:6152")
    with patch("socket.getaddrinfo", side_effect=socket.gaierror(-2, "remote proxy resolves")):
        assert sanitizer.validate_public_url("https://proxy-only.example.com/v.mp4")


# ---------------------------------------------------------------------------
# C5 + I2 + I7. Outbound proxy propagation, SOCKS5 prefetch, aria2c, redact_error
# ---------------------------------------------------------------------------


def test_c5_i2_proxy_helpers_port_validation_unquote_subprocess_env_and_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_net_env(monkeypatch)

    # Invalid port in OMNIDOWN_HTTP_PROXY must not crash; falls through to valid HTTPS_PROXY
    monkeypatch.setenv("OMNIDOWN_HTTP_PROXY", "http://127.0.0.1:notaport")
    monkeypatch.setenv("HTTPS_PROXY", "http://user%40corp:p%40ss%3Aword@proxy.example:8443")
    assert sanitizer.get_explicit_proxy() is None
    assert sanitizer.get_outbound_proxy() == "http://user%40corp:p%40ss%3Aword@proxy.example:8443"
    assert sanitizer.is_socks_proxy() is False

    pw_cfg = sanitizer.playwright_proxy_config()
    assert pw_cfg == {
        "server": "http://proxy.example:8443",
        "username": "user@corp",
        "password": "p@ss:word",
    }

    # subprocess_proxy_env propagates standard HTTPS_PROXY to lowercase http_proxy for FFmpeg/FFprobe
    env = sanitizer.subprocess_proxy_env(base={"PATH": "/usr/bin"})
    assert env["http_proxy"] == "http://user%40corp:p%40ss%3Aword@proxy.example:8443"
    assert env["https_proxy"] == "http://user%40corp:p%40ss%3Aword@proxy.example:8443"
    assert env["HTTP_PROXY"] == "http://user%40corp:p%40ss%3Aword@proxy.example:8443"
    assert env["HTTPS_PROXY"] == "http://user%40corp:p%40ss%3Aword@proxy.example:8443"

    # build_safe_async_client relies on httpx native trust_env when OMNIDOWN_HTTP_PROXY is unset (respecting NO_PROXY)
    monkeypatch.delenv("OMNIDOWN_HTTP_PROXY", raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8001")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8002")
    monkeypatch.setenv("NO_PROXY", "direct.example.com")
    async def _check_mounts():
        async with sanitizer.build_safe_async_client() as ac:
            patterns = [p.pattern for p in ac._mounts.keys()]
            assert any("direct.example.com" in p for p in patterns)
            assert any(p == "http://" for p in patterns)
            assert any(p == "https://" for p in patterns)
    asyncio.run(_check_mounts())

    # SOCKS5 detection
    monkeypatch.setenv("OMNIDOWN_HTTP_PROXY", "socks5h://127.0.0.1:1080")
    assert sanitizer.is_socks_proxy() is True
    assert sanitizer.playwright_proxy_config() == {"server": "socks5://127.0.0.1:1080"}


def test_c5_aria2_uses_env_not_cli_all_proxy_and_skips_socks5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clear_net_env(monkeypatch)
    monkeypatch.setenv("OMNIDOWN_HTTP_PROXY", "http://alice:topsecret@127.0.0.1:6152")
    monkeypatch.setattr(accelerator, "resolve_aria2c", lambda: "/usr/bin/aria2c")

    recorded: dict = {}

    class _FakeProc:
        returncode = 0

        async def wait(self):
            (tmp_path / "out.mp4").write_bytes(b"video-bytes")
            return 0

    async def _fake_exec(*cmd, **kwargs):
        recorded["cmd"] = list(cmd)
        recorded["env"] = kwargs.get("env")
        return _FakeProc()

    monkeypatch.setattr(accelerator.asyncio, "create_subprocess_exec", _fake_exec)

    out = asyncio.run(
        accelerator.aria2_prefetch_file(
            "https://93.184.216.34/video.mp4",
            {"User-Agent": "OmniDown"},
            str(tmp_path),
            "out.mp4",
        )
    )
    assert out == str(tmp_path / "out.mp4")
    assert not any("--all-proxy" in arg for arg in recorded["cmd"])
    assert not any("topsecret" in arg for arg in recorded["cmd"])
    assert recorded["env"]["http_proxy"] == "http://alice:topsecret@127.0.0.1:6152"
    assert recorded["env"]["https_proxy"] == "http://alice:topsecret@127.0.0.1:6152"

    # Under SOCKS5, aria2_prefetch_file returns None
    monkeypatch.setenv("OMNIDOWN_HTTP_PROXY", "socks5://127.0.0.1:1080")
    out_socks = asyncio.run(
        accelerator.aria2_prefetch_file(
            "https://93.184.216.34/video.mp4",
            {"User-Agent": "OmniDown"},
            str(tmp_path),
            "out2.mp4",
        )
    )
    assert out_socks is None


def test_c5_http_prefetch_and_socks5_ffmpeg_ffprobe_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clear_net_env(monkeypatch)
    sample_mp4 = tmp_path / "origin.mp4"
    _make_sample_mp4(sample_mp4, duration=1.2)
    sample_bytes = sample_mp4.read_bytes()

    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:1080")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redirect-private":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"})
        return httpx.Response(200, content=sample_bytes, headers={"content-type": "video/mp4"})

    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(
        accelerator,
        "build_safe_async_client",
        lambda **kw: sanitizer.build_safe_async_client(transport=transport, **kw),
    )

    # 1. http_prefetch_file blocks SSRF redirects
    with pytest.raises(ValueError, match="Private or reserved IP|Localhost"):
        asyncio.run(
            accelerator.http_prefetch_file(
                "https://93.184.216.34/redirect-private",
                tmp_path / "ssrf.mp4",
            )
        )
    assert not (tmp_path / "ssrf.mp4").exists()

    # Track every argument passed to subprocess.run / create_subprocess_exec to ensure FFmpeg/FFprobe
    # NEVER receive a remote http(s) URL while SOCKS5 proxy is active!
    real_sub_run = subprocess.run
    real_async_exec = asyncio.create_subprocess_exec
    invoked_cmds: list[list[str]] = []

    def _spy_run(cmd, *args, **kwargs):
        invoked_cmds.append([str(c) for c in cmd])
        assert not any(str(c).startswith(("http://", "https://")) for c in cmd), f"Remote URL passed to subprocess under SOCKS5: {cmd}"
        return real_sub_run(cmd, *args, **kwargs)

    async def _spy_async_exec(*cmd, **kwargs):
        invoked_cmds.append([str(c) for c in cmd])
        assert not any(str(c).startswith(("http://", "https://")) for c in cmd), f"Remote URL passed to async subprocess under SOCKS5: {cmd}"
        return await real_async_exec(*cmd, **kwargs)

    monkeypatch.setattr(proxy.subprocess, "run", _spy_run)
    monkeypatch.setattr("app.media_validation.asyncio.create_subprocess_exec", _spy_async_exec)

    remote_url = "https://93.184.216.34/media/demo.mp4"

    # 2. _probe_streams_info prefetches locally under SOCKS5
    vcodec, has_audio = asyncio.run(proxy._probe_streams_info(remote_url, {}))
    assert vcodec == "h264"
    assert has_audio is True

    # 3. _mux_or_transcode_mp4 prefetches locally under SOCKS5
    entry = proxy.ProxyEntry(
        target_url=remote_url,
        headers={},
        filename="demo.mp4",
        content_type="video/mp4",
        duration_seconds=1.2,
    )
    mux_dir = tmp_path / "mux"
    mux_dir.mkdir()
    mux_out = asyncio.run(proxy._mux_or_transcode_mp4(entry, str(mux_dir), force_h264=True))
    assert Path(mux_out).is_file() and Path(mux_out).stat().st_size > 0

    # 4. _build_audio_file prefetches locally under SOCKS5
    aud_dir = tmp_path / "aud"
    aud_dir.mkdir()
    aud_out = asyncio.run(proxy._build_audio_file(entry, str(aud_dir), "out.mp3", audio_fmt="mp3"))
    assert Path(aud_out).is_file() and Path(aud_out).stat().st_size > 0

    # 5. /api/v1/gif prefetches locally under SOCKS5
    tok = proxy.register_proxy_token(
        remote_url,
        headers={},
        filename="demo.mp4",
        content_type="video/mp4",
        duration_seconds=1.2,
    )
    gif_resp = client.get(f"/api/v1/gif?token={tok}&width=200&fps=8")
    assert gif_resp.status_code == 200
    assert gif_resp.content.startswith((b"GIF87a", b"GIF89a"))

    # 6. /api/v1/jobs (_process_job) prefetches locally under SOCKS5
    async def _run_socks_job():
        t = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=t, base_url="http://testserver") as ac:
            cr = await ac.post(
                "/api/v1/jobs",
                json={"token": tok, "mode": "mute_mp4", "use_aria2": False},
            )
            assert cr.status_code == 200
            jid = cr.json()["job_id"]
            for _ in range(60):
                await asyncio.sleep(0.1)
                st = (await ac.get(f"/api/v1/jobs/{jid}")).json()
                if st["status"] in ("completed", "failed"):
                    assert st["status"] == "completed", st
                    return
            raise AssertionError("SOCKS5 job timed out")

    asyncio.run(_run_socks_job())
    assert len(invoked_cmds) >= 5


def test_i7_redact_error_strips_proxy_credentials_and_ipv6():
    msg = (
        "Tunnel error via http://alice:s3cr3t@127.0.0.1:6152/proxy?k=1 "
        "and (socks5h://bob:p%40ss@[::1]:1080/) "
        "and https://user:pw@[2001:db8::1]/media?token=XYZ"
    )
    redacted = extract_errors.redact_error(msg)
    assert "s3cr3t" not in redacted
    assert "alice" not in redacted
    assert "p%40ss" not in redacted
    assert "bob" not in redacted
    assert "pw" not in redacted
    assert "XYZ" not in redacted
    assert "http://127.0.0.1:6152/proxy" in redacted
    assert "(socks5h://[::1]:1080/)" in redacted
    assert "https://[2001:db8::1]/media" in redacted


# ---------------------------------------------------------------------------
# I3 + I4 + I5 + I6 + I8 + Minors
# ---------------------------------------------------------------------------


def test_i3_douyin_and_xhs_abort_on_ssrf_redirect_and_install_playwright_route_guard(
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_net_env(monkeypatch)
    pw_called = False
    ytdlp_called = False

    async def _fail_pw(*a, **kw):
        nonlocal pw_called
        pw_called = True
        return None

    async def _fail_yt(*a, **kw):
        nonlocal ytdlp_called
        ytdlp_called = True
        raise RuntimeError("should not be called")

    class _RedirectToPrivateSession:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            if "iesdouyin.com" in url:
                return SimpleNamespace(url="http://169.254.169.254/latest/meta-data/", status_code=200, text="")
            return SimpleNamespace(url="http://127.0.0.1:8080/api/v1/health", status_code=200, text="")

    # 1. Douyin Tier 1 initial redirect SSRF immediately raises ValueError without calling Playwright/yt-dlp
    monkeypatch.setattr(douyin, "AsyncSession", _RedirectToPrivateSession)
    monkeypatch.setattr(douyin, "_tier2_playwright", _fail_pw)
    monkeypatch.setattr(douyin, "extract_with_ytdlp", _fail_yt)
    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
        with pytest.raises(ValueError, match="Private or reserved IP"):
            asyncio.run(douyin.extract_douyin("https://v.douyin.com/abc123/"))
    assert pw_called is False
    assert ytdlp_called is False

    # 2. Douyin iesdouyin share fallback redirect SSRF also raises ValueError
    class _ShareRedirectPrivateSession(_RedirectToPrivateSession):
        async def get(self, url, **kw):
            if "iesdouyin.com" in url:
                return SimpleNamespace(url="http://127.0.0.1/internal", status_code=200, text="")
            return SimpleNamespace(
                url="https://www.douyin.com/video/7456789012345678901",
                status_code=200,
                text="<html>empty</html>",
            )

    monkeypatch.setattr(douyin, "AsyncSession", _ShareRedirectPrivateSession)
    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
        with pytest.raises(ValueError, match="Private or reserved IP"):
            asyncio.run(douyin.extract_douyin("https://v.douyin.com/abc123/"))
    assert pw_called is False
    assert ytdlp_called is False

    # 3. Xiaohongshu Tier 1 redirect SSRF immediately raises ValueError without calling Playwright/yt-dlp
    monkeypatch.setattr(xiaohongshu, "AsyncSession", _RedirectToPrivateSession)
    monkeypatch.setattr(xiaohongshu, "_tier2_playwright", _fail_pw)
    monkeypatch.setattr(xiaohongshu, "extract_with_ytdlp", _fail_yt)
    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
        with pytest.raises(ValueError, match="Private or reserved IP"):
            asyncio.run(xiaohongshu.extract_xiaohongshu("https://xhslink.com/a/abc123"))
    assert pw_called is False
    assert ytdlp_called is False


def test_i3_playwright_route_guard_blocks_private_requests_in_douyin_and_xhs(
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_net_env(monkeypatch)
    registered_handlers: list = []

    class _FakePage:
        url = "https://www.douyin.com/video/123"

        def on(self, event, fn):
            pass

        async def goto(self, *a, **kw):
            pass

        async def wait_for_timeout(self, ms):
            pass

        async def evaluate(self, expr):
            return None

    class _FakeContext:
        async def add_cookies(self, cks):
            pass

        async def route(self, pattern, handler):
            assert pattern == "**/*"
            registered_handlers.append(handler)

        async def new_page(self):
            return _FakePage()

    class _FakeBrowser:
        async def new_context(self, **kw):
            return _FakeContext()

        async def close(self):
            pass

    class _FakePW:
        class chromium:
            @staticmethod
            async def launch(**kw):
                return _FakeBrowser()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    fake_mod = SimpleNamespace(async_playwright=lambda: _FakePW())
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)

    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
        asyncio.run(douyin._tier2_playwright("https://www.iesdouyin.com/share/video/123/", "https://v.douyin.com/a/", None))
        asyncio.run(xiaohongshu._tier2_playwright("https://www.xiaohongshu.com/explore/abc", "https://xhslink.com/a/abc", None))

    assert len(registered_handlers) == 2

    async def _verify_guard(guard):
        actions: list[str] = []

        class _Route:
            def __init__(self, u: str):
                self.request = SimpleNamespace(url=u)

            async def continue_(self):
                actions.append("continue")

            async def abort(self, reason):
                actions.append(f"abort:{reason}")

        await guard(_Route("http://127.0.0.1:8080/secret"))
        await guard(_Route("data:image/png;base64,AAA"))
        await guard(_Route("https://93.184.216.34/video.mp4"))
        assert actions == ["abort:blockedbyclient", "continue", "continue"]

    for h in registered_handlers:
        asyncio.run(_verify_guard(h))


def test_i4_boundary_404_does_not_misclassify_aweme_id_and_douyin_preserves_captcha(
    monkeypatch: pytest.MonkeyPatch,
):
    # 19-digit aweme_id / note_id containing '404' must NOT be misclassified as deleted/gone
    for plat, msg in (
        ("douyin", "Failed to extract https://www.douyin.com/video/7404912345678901234: temporary error"),
        ("xiaohongshu", "Parse failed for note 664041234567890abcdef"),
        ("kuaishou", "Failed photo 3x404987654321"),
    ):
        err, _ = extract_errors.classify_extract_error(plat, msg)
        assert "不存在" not in err and "失效" not in err, f"Misclassified {plat}: {err}"

    # Genuine HTTP 404 patterns ARE classified as gone
    for msg in ("HTTP 404", "HTTP/1.1 404", "status code: 404", "HTTP Error 404", "404 Not Found"):
        for plat in ("douyin", "xiaohongshu", "kuaishou"):
            err, _ = extract_errors.classify_extract_error(plat, msg)
            assert "不存在" in err or "失效" in err, f"Expected gone for {plat} {msg!r}, got {err!r}"

    # Douyin Tier 1 captcha/slider failure must NOT be overwritten by yt-dlp's generic Fresh cookies
    class _CaptchaSession:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return SimpleNamespace(
                url="https://www.douyin.com/video/7404912345678901234",
                status_code=200,
                text="<html>请完成滑块验证码</html>",
            )

    async def _no_pw(*a, **kw):
        return None

    async def _yt_fresh_cookies(*a, **kw):
        raise RuntimeError("Fresh cookies (not necessarily logged in) are needed for video 7404912345678901234")

    monkeypatch.setattr(douyin, "validate_public_url", lambda u: u)
    monkeypatch.setattr(douyin, "AsyncSession", _CaptchaSession)
    monkeypatch.setattr(douyin, "_tier2_playwright", _no_pw)
    monkeypatch.setattr(douyin, "extract_with_ytdlp", _yt_fresh_cookies)

    with pytest.raises(extract_errors.ClassifiedExtractError) as exc_info:
        asyncio.run(douyin.extract_douyin("https://www.douyin.com/video/7404912345678901234"))
    assert "验证" in str(exc_info.value)
    assert "不存在" not in str(exc_info.value)


def test_i5_playwright_cookies_use_canonical_domains_not_shortlinks(monkeypatch: pytest.MonkeyPatch):
    bili_cks = cookies.build_playwright_cookies("SESSDATA=abc123; bili_jct=xyz", "bilibili", "https://b23.tv/short1")
    assert bili_cks and all(c["domain"] == ".bilibili.com" for c in bili_cks)
    assert not any("b23.tv" in c["domain"] for c in bili_cks)

    yt_cks = cookies.build_playwright_cookies("SID=yt_sid", "youtube", "https://youtu.be/dQw4w9WgXcQ")
    assert yt_cks == [{"name": "SID", "value": "yt_sid", "domain": ".youtube.com", "path": "/"}]

    uni_cks = cookies.build_playwright_cookies("tok=1", "universal", "https://video.example.org/watch")
    assert uni_cks == [{"name": "tok", "value": "1", "domain": "video.example.org", "path": "/"}]

    # Verify uge_sniffer & playlist actually inject canonical cookie domains into Playwright context
    added_cookies: list[list[dict]] = []

    class _FakePage:
        def __init__(self, target: str):
            self.url = target

        def on(self, event, fn):
            pass

        async def goto(self, u, **kw):
            self.url = u

        async def wait_for_timeout(self, ms):
            pass

        async def title(self):
            return "Test Page"

        async def evaluate(self, expr):
            if "a[href]" in expr:
                return [{"href": "/video/7456789012345678901", "title": "Work 1", "thumb": ""}]
            return ["https://93.184.216.34/stream.mp4"]

        async def screenshot(self, **kw):
            pass

    class _FakeContext:
        async def add_cookies(self, cks):
            added_cookies.append(list(cks))

        async def route(self, pattern, handler):
            pass

        async def new_page(self):
            return _FakePage("https://www.bilibili.com/video/BV1xx411c7mD")

    class _FakeBrowser:
        async def new_context(self, **kw):
            return _FakeContext()

        async def close(self):
            pass

    class _FakePW:
        class chromium:
            @staticmethod
            async def launch(**kw):
                return _FakeBrowser()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    fake_mod = SimpleNamespace(async_playwright=lambda: _FakePW())
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(uge_sniffer, "validate_public_url", lambda u: u)

    asyncio.run(uge_sniffer.sniff_webpage_media("https://b23.tv/abc123", cookies={"bilibili": "SESSDATA=secret"}))
    assert added_cookies[-1] == [{"name": "SESSDATA", "value": "secret", "domain": ".bilibili.com", "path": "/"}]

    asyncio.run(playlist._scrape_cn_profile_links_playwright("https://www.douyin.com/user/MS4w", "ttwid=999", 5))
    domains_used = {c["domain"] for c in added_cookies[-1]}
    assert domains_used == {".douyin.com", ".iesdouyin.com"}


def test_i6_diagnostics_fake_ip_status_and_web_ui_mapping(monkeypatch: pytest.MonkeyPatch):
    _clear_net_env(monkeypatch)
    fake_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.5.7", 443))]

    with patch("socket.getaddrinfo", return_value=fake_dns):
        assert diagnostics._dns_status() == "reserved"

    monkeypatch.setenv("OMNIDOWN_ALLOW_FAKE_IP", "1")
    with patch("socket.getaddrinfo", return_value=fake_dns):
        assert diagnostics._dns_status() == "fake_ip"
        resp = client.get("/api/v1/system/diagnostics")
        assert resp.status_code == 200
        assert resp.json()["dns"] == "fake_ip"

    # Also returns fake_ip when outbound proxy is configured (even without OMNIDOWN_ALLOW_FAKE_IP)
    monkeypatch.delenv("OMNIDOWN_ALLOW_FAKE_IP", raising=False)
    monkeypatch.setenv("OMNIDOWN_HTTP_PROXY", "http://127.0.0.1:6152")
    with patch("socket.getaddrinfo", return_value=fake_dns):
        assert diagnostics._dns_status() == "fake_ip"

    # Genuine loopback/private IP still reports "reserved" even when Fake-IP is allowed
    monkeypatch.setenv("OMNIDOWN_ALLOW_FAKE_IP", "1")
    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]):
        assert diagnostics._dns_status() == "reserved"

    app_js = (REPO_ROOT / "backend" / "web" / "app.js").read_text(encoding="utf-8")
    assert "fake_ip:" in app_js
    assert "Fake-IP 代理 DNS（已放行）" in app_js
    assert "diag-ok" in app_js


def test_i8_sidecar_win32_ctypes_signatures_graceful_watchdog_and_playwright_path(
    monkeypatch: pytest.MonkeyPatch,
):
    import sidecar_entry

    # 1. Verify explicit 64-bit Windows ctypes.wintypes argtypes/restype declarations
    class _FakeFn:
        def __init__(self, impl):
            self.argtypes = None
            self.restype = None
            self._impl = impl

        def __call__(self, *args):
            return self._impl(*args)

    handle_64 = 0x00000001_00001234
    closed_handles: list[int] = []

    def _open_proc(access, inherit, pid):
        assert access == 0x1000
        assert pid == 4242
        return handle_64

    def _get_exit_code(handle, code_ref):
        assert handle == handle_64
        code_ref._obj.value = 259  # STILL_ACTIVE
        return 1

    def _close_handle(handle):
        closed_handles.append(handle)
        return 1

    fake_kernel32 = SimpleNamespace(
        OpenProcess=_FakeFn(_open_proc),
        GetExitCodeProcess=_FakeFn(_get_exit_code),
        CloseHandle=_FakeFn(_close_handle),
    )
    monkeypatch.setattr(sidecar_entry.os, "name", "nt")
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: fake_kernel32, raising=False)

    assert sidecar_entry._is_pid_alive(4242) is True
    assert closed_handles == [handle_64]
    assert fake_kernel32.OpenProcess.argtypes == [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    assert fake_kernel32.OpenProcess.restype == wintypes.HANDLE
    assert fake_kernel32.GetExitCodeProcess.argtypes == [wintypes.HANDLE, wintypes.LPDWORD]
    assert fake_kernel32.GetExitCodeProcess.restype == wintypes.BOOL
    assert fake_kernel32.CloseHandle.argtypes == [wintypes.HANDLE]
    assert fake_kernel32.CloseHandle.restype == wintypes.BOOL

    # 2. Verify graceful SIGTERM before os._exit(0) AND POSIX os.getppid() reparenting detection
    monkeypatch.setattr(sidecar_entry.os, "name", "posix")
    events: list[str] = []
    ppid_seq = iter([500, 1])  # initial=500 == parent_pid, then reparented to PID 1
    monkeypatch.setattr(sidecar_entry.os, "getppid", lambda: next(ppid_seq))
    monkeypatch.setattr(sidecar_entry, "_is_pid_alive", lambda pid: True)
    monkeypatch.setattr(
        sidecar_entry.os,
        "kill",
        lambda pid, sig: events.append(f"kill:{sig}") if sig == signal.SIGTERM else None,
    )
    monkeypatch.setattr(sidecar_entry.os, "_exit", lambda code: events.append(f"exit:{code}"))

    t = sidecar_entry._start_parent_watchdog(500, poll_interval=0.01, grace_seconds=0.02)
    assert t is not None
    t.join(timeout=2.0)
    assert events == [f"kill:{signal.SIGTERM}", "exit:0"]

    # 3. Non-Linux main() must NOT force PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
    # and clean up OMNIDOWN_ALLOW_FAKE_IP via try/finally so subsequent tests aren't polluted.
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.delenv("OMNIDOWN_ALLOW_FAKE_IP", raising=False)
    monkeypatch.setattr(sidecar_entry.sys, "platform", "darwin")
    monkeypatch.setattr(sidecar_entry.sys, "argv", ["sidecar_entry.py"])
    monkeypatch.setattr(sidecar_entry.uvicorn, "run", lambda *a, **kw: None)
    try:
        sidecar_entry.main()
        assert os.environ.get("PLAYWRIGHT_BROWSERS_PATH") is None
        assert os.environ.get("OMNIDOWN_ALLOW_FAKE_IP") == "1"
    finally:
        os.environ.pop("OMNIDOWN_ALLOW_FAKE_IP", None)


def test_minors_browser_cookies_skips_expired_and_styles_has_bili_yt_badges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(tmp_path))
    jar = http.cookiejar.CookieJar()
    now = int(time.time())
    for name, val, exp in (
        ("SESSDATA", "valid_live_cookie", now + 3600),
        ("bili_jct", "session_cookie", None),
        ("old_expired", "stale_value", now - 3600),
    ):
        jar.set_cookie(
            http.cookiejar.Cookie(
                version=0,
                name=name,
                value=val,
                port=None,
                port_specified=False,
                domain=".bilibili.com",
                domain_specified=True,
                domain_initial_dot=True,
                path="/",
                path_specified=True,
                secure=True,
                expires=exp,
                discard=exp is None,
                comment=None,
                comment_url=None,
                rest={},
            )
        )

    with patch("yt_dlp.cookies.extract_cookies_from_browser", return_value=jar):
        res = browser_cookies.import_cookies_from_local_browser("chrome", ["bilibili"])
    assert res["imported_platforms"]["bilibili"] == 2
    saved = cookies.get_cookie("bilibili") or ""
    assert "SESSDATA=valid_live_cookie" in saved
    assert "bili_jct=session_cookie" in saved
    assert "old_expired" not in saved

    css = (REPO_ROOT / "backend" / "web" / "styles.css").read_text(encoding="utf-8")
    assert ".plat-badge.bilibili" in css
    assert ".plat-badge.youtube" in css


# ---------------------------------------------------------------------------
# Round-2 Hardening Regression Tests
# ---------------------------------------------------------------------------


def test_r2_dns_rebinding_blocks_docker_bridge_lan_ipv4_mapped_and_options_preflight(
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_net_env(monkeypatch)

    async def _check():
        # Docker bridge (172.17.0.1), LAN (192.168.3.50), and IPv4-mapped loopback (::ffff:127.0.0.1)
        for src_ip in ("172.17.0.1", "192.168.3.50", "::ffff:127.0.0.1"):
            transport = httpx.ASGITransport(app=app, client=(src_ip, 51234))
            async with httpx.AsyncClient(transport=transport, base_url="http://rebind.evil.example:8080") as ac:
                r = await ac.get("/api/v1/archive")
                assert r.status_code == 403, f"Expected 403 from {src_ip}"
                # OPTIONS preflight MUST also be blocked by outermost security middleware!
                r_opt = await ac.options(
                    "/api/v1/extract",
                    headers={
                        "Origin": "http://localhost:8080",
                        "Access-Control-Request-Method": "POST",
                    },
                )
                assert r_opt.status_code == 403, f"Expected 403 on OPTIONS from {src_ip}"

        # LAN NAS via literal IP and .local remains allowed
        lan_transport = httpx.ASGITransport(app=app, client=("192.168.3.50", 51234))
        async with httpx.AsyncClient(transport=lan_transport, base_url="http://192.168.3.7:8080") as ac:
            assert (await ac.get("/api/v1/archive")).status_code == 200
        async with httpx.AsyncClient(transport=lan_transport, base_url="http://omnidown.local:8080") as ac:
            assert (await ac.get("/api/v1/archive")).status_code == 200

        # Explicit OMNIDOWN_ALLOWED_HOSTS enforces strict allowlist even with API_KEY & TRUST_PROXY=1
        monkeypatch.setenv("OMNIDOWN_ALLOWED_HOSTS", "dl.example.com")
        monkeypatch.setenv("OMNIDOWN_API_KEY", "k123")
        monkeypatch.setenv("OMNIDOWN_TRUST_PROXY", "1")
        async with httpx.AsyncClient(transport=lan_transport, base_url="http://evil.other.com") as ac:
            r_strict = await ac.get("/api/v1/health", headers={"X-OmniDown-Key": "k123"})
            assert r_strict.status_code == 403
        async with httpx.AsyncClient(transport=lan_transport, base_url="http://dl.example.com") as ac:
            r_ok = await ac.get("/api/v1/health", headers={"X-OmniDown-Key": "k123"})
            assert r_ok.status_code == 200

    asyncio.run(_check())


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127\u30020\u30020\u30021/admin",
        "http://127\uff0e0\uff0e0\uff0e1/admin",
        "http://localhost\u3002/health",
        "http://foo\u3002local/secret",
        "http://public.example.com\\@127.0.0.1/secret",
        "http://[2002:7f00:0001::]/secret",
        "http://[2002:c0a8:0101::]/secret",
    ],
)
def test_r2_ssrf_blocks_unicode_dots_backslashes_and_ipv6_6to4(
    bad_url: str, monkeypatch: pytest.MonkeyPatch
):
    _clear_net_env(monkeypatch)
    monkeypatch.setenv("OMNIDOWN_HTTP_PROXY", "http://127.0.0.1:6152")
    monkeypatch.setenv("OMNIDOWN_ALLOW_FAKE_IP", "1")
    with pytest.raises(ValueError):
        sanitizer.validate_public_url(bad_url)


def test_r2_manual_redirect_loop_blocks_before_connecting_and_kuaishou_propagates_value_error(
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_net_env(monkeypatch)
    visited: list[tuple[str, dict]] = []

    class _ManualRedirectSession:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            assert kw.get("allow_redirects") is False
            visited.append((url, dict(kw.get("headers") or {})))
            if "xhslink.com" in url:
                return SimpleNamespace(
                    url=url,
                    status_code=302,
                    headers={"Location": "http://127.0.0.1:8080/internal"},
                    text="",
                )
            raise AssertionError(f"Should never connect to redirected private target: {url}")

    monkeypatch.setattr(xiaohongshu, "AsyncSession", _ManualRedirectSession)
    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
        with pytest.raises(ValueError, match="Private or reserved IP"):
            asyncio.run(xiaohongshu.extract_xiaohongshu("https://xhslink.com/a/ssrf", cookies={"xiaohongshu": "web_session=secret"}))
    # Cookie must NOT be sent to xhslink.com shortlink host, and 127.0.0.1 must NEVER be connected to!
    assert len(visited) == 1
    assert "Cookie" not in visited[0][1]

    # Kuaishou SSRF ValueError must NOT fall through to yt-dlp
    ytdlp_called = False

    async def _fail_yt(*a, **kw):
        nonlocal ytdlp_called
        ytdlp_called = True
        raise RuntimeError("must not call yt-dlp")

    class _KsRedirectTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})

    monkeypatch.setattr(
        kuaishou,
        "build_safe_async_client",
        lambda **kw: sanitizer.build_safe_async_client(transport=_KsRedirectTransport(), **kw),
    )
    monkeypatch.setattr(kuaishou, "extract_with_ytdlp", _fail_yt)
    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
        with pytest.raises(ValueError, match="Private or reserved IP"):
            asyncio.run(kuaishou.extract_kuaishou("https://v.kuaishou.com/abc123"))
    assert ytdlp_called is False


def test_r2_redact_error_ipv6_at_password_and_api_routes_redact(monkeypatch: pytest.MonkeyPatch):
    _clear_net_env(monkeypatch)
    msg = "Proxy failure at socks5h://bob:p@ss@[::1] and [socks5h://bob:p@ss@[::1]]"
    out = extract_errors.redact_error(msg)
    assert "bob" not in out
    assert "p@ss" not in out
    assert "socks5h://[::1]" in out
    assert "[socks5h://[::1]]" in out

    async def _boom(*a, **kw):
        raise RuntimeError("Failed via http://alice:topsecret@proxy.example:8080/p?token=SECRET")

    monkeypatch.setattr("app.main.dispatch_extract", _boom)
    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
        r = client.post("/api/v1/extract", json={"text": "https://example.com/v/1"})
    assert r.status_code == 200
    err_str = r.json()["errors"][0]["error"]
    assert "topsecret" not in err_str
    assert "SECRET" not in err_str
    assert "alice" not in err_str


def test_r2_nav_download_paths_and_socks5_complex_hls_refusal_and_secure_cookies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clear_net_env(monkeypatch)
    # Top-level navigate to /api/v1/audio and /api/v1/gif must pass middleware (404 token not found, not 403)
    for ep in ("/api/v1/audio?token=12345678", "/api/v1/gif?token=12345678"):
        r = client.get(ep, headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"})
        assert r.status_code == 404

    # SOCKS5 + encrypted HLS (.m3u8) must raise clear MediaError instead of downloading raw .m3u8 text into socks_video.bin
    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:1080")
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            text="#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"k.key\"\n#EXTINF:2.0,\ns0.ts\n#EXT-X-ENDLIST\n",
            headers={"content-type": "application/vnd.apple.mpegurl"},
        )
    )
    monkeypatch.setattr(
        accelerator,
        "build_safe_async_client",
        lambda **kw: sanitizer.build_safe_async_client(transport=transport, **kw),
    )
    with pytest.raises(proxy.MediaError, match="SOCKS5"):
        asyncio.run(
            proxy._maybe_prefetch_for_socks(
                "https://93.184.216.34/live/enc.m3u8",
                {},
                str(tmp_path),
                "socks_video.bin",
                is_hls=True,
            )
        )
    assert not (tmp_path / "socks_video.bin").exists()

    # __Secure- and __Host- Playwright cookies set secure=True and host-only domain for __Host-
    cks = cookies.build_playwright_cookies(
        "__Secure-3PSID=sec1; __Host-next=host1; SID=plain1",
        "youtube",
        "https://www.youtube.com/watch?v=abc",
    )
    by_name = {c["name"]: c for c in cks}
    assert by_name["__Secure-3PSID"] == {
        "name": "__Secure-3PSID",
        "value": "sec1",
        "domain": ".youtube.com",
        "path": "/",
        "secure": True,
    }
    assert by_name["__Host-next"] == {
        "name": "__Host-next",
        "value": "host1",
        "domain": "youtube.com",
        "path": "/",
        "secure": True,
    }
    assert by_name["SID"] == {
        "name": "SID",
        "value": "plain1",
        "domain": ".youtube.com",
        "path": "/",
    }

    # yt-dlp should only receive opts["proxy"] when OMNIDOWN_HTTP_PROXY is explicitly set (not standard HTTPS_PROXY)
    _clear_net_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("NO_PROXY", "direct.local")
    seen_opts: list[dict] = []

    class _FakeYDL:
        def __init__(self, opts):
            seen_opts.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            return {"id": "1", "title": "t"}

    monkeypatch.setattr(universal_ytdlp.yt_dlp, "YoutubeDL", _FakeYDL)
    universal_ytdlp._extract_sync("https://example.com/v", None)
    assert "proxy" not in seen_opts[-1]
    monkeypatch.setenv("OMNIDOWN_HTTP_PROXY", "http://127.0.0.1:6152")
    universal_ytdlp._extract_sync("https://example.com/v", None)
    assert seen_opts[-1]["proxy"] == "http://127.0.0.1:6152"


def test_r2_review_followups_socks5_hls_direct_audio_https_downgrade_subiframe_and_nat64(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clear_net_env(monkeypatch)

    # 1. NAT64 private embedded IPv4 is blocked
    with pytest.raises(ValueError):
        sanitizer.validate_public_url("http://[64:ff9b::127.0.0.1]/secret")
    with pytest.raises(ValueError):
        sanitizer.validate_public_url("http://[64:ff9b::10.0.0.1]/secret")

    # 2. safe_session_get strips Cookie on http:// and blocks https -> http downgrade
    class _DowngradeSession:
        def __init__(self):
            self.seen_headers: list[dict] = []

        async def get(self, url, **kw):
            self.seen_headers.append(dict(kw.get("headers") or {}))
            if url.startswith("http://"):
                return SimpleNamespace(url=url, status_code=200, headers={}, text="ok")
            return SimpleNamespace(
                url=url,
                status_code=302,
                headers={"Location": "http://www.douyin.com/downgraded"},
                text="",
            )

    sess = _DowngradeSession()
    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
        # Cleartext HTTP must NOT transmit Cookie even for matching canonical domain
        asyncio.run(
            sanitizer.safe_session_get(
                sess,
                "http://www.douyin.com/video/123",
                headers={"Cookie": "sessionid=secret", "User-Agent": "UA"},
                allowed_cookie_domains=("douyin.com",),
            )
        )
        assert "Cookie" not in sess.seen_headers[0]
        # HTTPS -> HTTP downgrade redirect must raise ValueError
        with pytest.raises(ValueError, match="downgrade"):
            asyncio.run(
                sanitizer.safe_session_get(
                    sess,
                    "https://www.douyin.com/video/123",
                    headers={"Cookie": "sessionid=secret"},
                    allowed_cookie_domains=("douyin.com",),
                )
            )

    # 3. SOCKS5 + is_hls=True + direct audio_url_for_mux succeeds on _build_audio_file
    sample_mp4 = tmp_path / "src_audio.mp4"
    _make_sample_mp4(sample_mp4, duration=1.0)
    sample_bytes = sample_mp4.read_bytes()
    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:1080")
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, content=sample_bytes, headers={"content-type": "audio/mp4"})
    )
    monkeypatch.setattr(
        accelerator,
        "build_safe_async_client",
        lambda **kw: sanitizer.build_safe_async_client(transport=transport, **kw),
    )
    hls_with_direct_audio = proxy.ProxyEntry(
        target_url="https://93.184.216.34/video/master.m3u8",
        audio_url_for_mux="https://93.184.216.34/audio/track.m4a",
        is_hls=True,
        headers={},
        filename="demo.mp4",
        content_type="video/mp4",
        duration_seconds=1.0,
    )
    out_dir = tmp_path / "aud_out"
    out_dir.mkdir()
    mp3_path = asyncio.run(proxy._build_audio_file(hls_with_direct_audio, str(out_dir), "out.mp3", audio_fmt="mp3"))
    assert Path(mp3_path).is_file() and Path(mp3_path).stat().st_size > 0

    # 4. Playwright sub-iframe SSRF is aborted without raising ValueError, while main-frame SSRF raises ValueError
    _clear_net_env(monkeypatch)
    for is_subframe in (True, False):
        class _FakePage:
            url = "https://www.iesdouyin.com/share/video/123/"

            def on(self, event, fn):
                pass

            async def goto(self, u, **kw):
                fake_frame = SimpleNamespace(parent_frame=object() if is_subframe else None)
                route_req = SimpleNamespace(
                    url="http://127.0.0.1:8080/internal",
                    frame=fake_frame,
                    is_navigation_request=lambda: True,
                    resource_type="document",
                )
                class _R:
                    request = route_req
                    aborted = False
                    async def continue_(self):
                        pass
                    async def abort(self, reason):
                        self.aborted = True
                r_obj = _R()
                await captured_guard[0](r_obj)
                assert r_obj.aborted is True

            async def wait_for_timeout(self, ms):
                pass

            async def evaluate(self, expr):
                return None

        captured_guard: list = []

        class _FakeContext:
            async def add_cookies(self, cks):
                pass
            async def route(self, pattern, handler):
                captured_guard.append(handler)
            async def new_page(self):
                return _FakePage()

        class _FakeBrowser:
            async def new_context(self, **kw):
                return _FakeContext()
            async def close(self):
                pass

        class _FakePW:
            class chromium:
                @staticmethod
                async def launch(**kw):
                    return _FakeBrowser()
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False

        monkeypatch.setitem(sys.modules, "playwright.async_api", SimpleNamespace(async_playwright=lambda: _FakePW()))
        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
            if is_subframe:
                res = asyncio.run(douyin._tier2_playwright("https://www.iesdouyin.com/share/video/123/", "https://v.douyin.com/a/", None))
                assert res is None  # Sub-iframe aborted cleanly without killing main extraction
            else:
                with pytest.raises(ValueError, match="Private or reserved IP"):
                    asyncio.run(douyin._tier2_playwright("https://www.iesdouyin.com/share/video/123/", "https://v.douyin.com/a/", None))

from __future__ import annotations

import os
import plistlib
import socket
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import binaries, sanitizer, security
from app.main import app

client = TestClient(app)


def _clear_proxy_env_and_dns_cache(monkeypatch) -> None:
    for key in (
        "OMNIDOWN_ALLOW_FAKE_IP",
        "OMNIDOWN_HTTP_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(key, raising=False)
    with sanitizer._DNS_CACHE_LOCK:
        sanitizer._DNS_OK_CACHE.clear()


def test_validate_public_url_fake_ip_flag_and_literal_guard(monkeypatch):
    _clear_proxy_env_and_dns_cache(monkeypatch)

    fake_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.19.196.0", 443))]
    with patch("socket.getaddrinfo", return_value=fake_dns):
        with pytest.raises(ValueError, match="private/reserved"):
            sanitizer.validate_public_url("https://x.com/user/status/123")

    monkeypatch.setenv("OMNIDOWN_ALLOW_FAKE_IP", "1")
    with patch("socket.getaddrinfo", return_value=fake_dns):
        assert sanitizer.validate_public_url("https://x.com/user/status/123").startswith("https://x.com")

    # Literal IPs in 198.18.0.0/15 and private ranges must STILL be blocked even when Fake-IP is allowed.
    for literal in (
        "http://198.18.0.1/video.mp4",
        "http://198.19.196.0/video.mp4",
        "http://127.0.0.1/secret",
        "http://10.0.0.1/internal",
        "http://192.168.3.7:8080/api/v1/health",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost:8080/api/v1/health",
        "http://nas.local/video.mp4",
    ):
        with pytest.raises(ValueError):
            sanitizer.validate_public_url(literal)

    # Real private/LAN DNS answers must STILL be blocked even when Fake-IP is allowed.
    for bad_ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "100.64.0.11"):
        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (bad_ip, 443))]):
            with pytest.raises(ValueError, match="private/reserved"):
                sanitizer.validate_public_url("https://rebind.example/video.mp4")


def test_validate_public_url_with_explicit_proxy(monkeypatch):
    _clear_proxy_env_and_dns_cache(monkeypatch)
    monkeypatch.setenv("OMNIDOWN_HTTP_PROXY", "http://127.0.0.1:6152")

    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.5.7", 443))]):
        assert sanitizer.validate_public_url("https://www.youtube.com/watch?v=abc")

    # Local DNS resolution failure is tolerated when an outbound proxy resolves remotely.
    with sanitizer._DNS_CACHE_LOCK:
        sanitizer._DNS_OK_CACHE.clear()
    with patch("socket.getaddrinfo", side_effect=socket.gaierror(-2, "Name or service not known")):
        assert sanitizer.validate_public_url("https://proxy-only.youtube.com/watch?v=def")

    # Real private DNS targets and literal private IPs remain blocked even behind a proxy.
    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.2", 443))]):
        with pytest.raises(ValueError, match="private/reserved"):
            sanitizer.validate_public_url("https://internal-rebind.example/video.mp4")

    with pytest.raises(ValueError):
        sanitizer.validate_public_url("http://198.18.0.1/direct")


def test_outbound_proxy_helpers_and_diagnostics_redaction(monkeypatch):
    _clear_proxy_env_and_dns_cache(monkeypatch)
    assert sanitizer.get_outbound_proxy() is None
    assert sanitizer.playwright_proxy_config() is None
    assert sanitizer.is_fake_ip_allowed() is False

    monkeypatch.setenv("HTTPS_PROXY", "http://fallback:8080")
    assert sanitizer.get_outbound_proxy() == "http://fallback:8080"

    monkeypatch.setenv("OMNIDOWN_HTTP_PROXY", "http://alice:supersecret@127.0.0.1:6152")
    monkeypatch.setenv("OMNIDOWN_ALLOW_FAKE_IP", "1")
    assert sanitizer.get_outbound_proxy() == "http://alice:supersecret@127.0.0.1:6152"
    assert sanitizer.playwright_proxy_config() == {
        "server": "http://127.0.0.1:6152",
        "username": "alice",
        "password": "supersecret",
    }
    env = sanitizer.subprocess_proxy_env()
    assert env["http_proxy"] == "http://alice:supersecret@127.0.0.1:6152"
    assert env["https_proxy"] == "http://alice:supersecret@127.0.0.1:6152"

    # Diagnostics must expose only booleans, never proxy URL or credentials.
    resp = client.get("/api/v1/system/diagnostics")
    assert resp.status_code == 200
    body = resp.json()
    assert body["proxy_configured"] is True
    assert body["fake_ip_allowed"] is True
    assert "supersecret" not in resp.text
    assert "6152" not in resp.text


def test_cors_and_origin_blocks_untrusted_sites_but_allows_local_and_extension(monkeypatch):
    monkeypatch.delenv("OMNIDOWN_API_KEY", raising=False)
    monkeypatch.delenv("OMNIDOWN_CORS_ORIGINS", raising=False)
    security.reset_rate_limiter_for_tests()

    # Cross-origin preflight from an arbitrary website must NOT be granted wildcard CORS.
    preflight = client.options(
        "/api/v1/settings/browser-cookies/import",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert preflight.headers.get("access-control-allow-origin") not in ("*", "https://evil.example")

    # Cross-origin POSTs from untrusted origins or null origin are rejected with 403 even on loopback.
    for bad_origin in ("https://evil.example", "null"):
        r_import = client.post(
            "/api/v1/settings/browser-cookies/import",
            headers={"Origin": bad_origin},
            json={"browser": "chrome"},
        )
        assert r_import.status_code == 403
        r_extract = client.post(
            "/api/v1/extract",
            headers={"Origin": bad_origin},
            json={"text": "not-a-url"},
        )
        assert r_extract.status_code == 403

    # Chrome extension origin is allowed.
    ext_origin = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"
    ext_pre = client.options(
        "/api/v1/extract",
        headers={"Origin": ext_origin, "Access-Control-Request-Method": "POST"},
    )
    assert ext_pre.headers.get("access-control-allow-origin") == ext_origin
    ext_post = client.post(
        "/api/v1/extract",
        headers={"Origin": ext_origin},
        json={"text": "not-a-url"},
    )
    assert ext_post.status_code == 400  # Reached handler, not blocked by 403 Origin check

    # Same-origin NAS / LAN Web UI is allowed.
    same_origin_post = client.post(
        "/api/v1/extract",
        headers={"Host": "192.168.3.7:8080", "Origin": "http://192.168.3.7:8080"},
        json={"text": "not-a-url"},
    )
    assert same_origin_post.status_code == 400

    # Native clients without Origin header are allowed.
    native_post = client.post("/api/v1/extract", json={"text": "not-a-url"})
    assert native_post.status_code == 400

    # Explicit OMNIDOWN_CORS_ORIGINS allowlist works dynamically in security middleware.
    monkeypatch.setenv("OMNIDOWN_CORS_ORIGINS", "https://ui.example.com")
    allowed_post = client.post(
        "/api/v1/extract",
        headers={"Origin": "https://ui.example.com"},
        json={"text": "not-a-url"},
    )
    assert allowed_post.status_code == 400


def test_macos_release_entitlements_allow_sidecar_and_binaries_enrich_path(monkeypatch):
    repo_root = Path(__file__).resolve().parents[2]
    for name in ("Release.entitlements", "DebugProfile.entitlements"):
        plist = plistlib.loads((repo_root / "client_flutter/macos/Runner" / name).read_bytes())
        assert plist.get("com.apple.security.app-sandbox") is False

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(binaries.sys, "platform", "darwin")
    updated = binaries.ensure_runtime_path()
    parts = updated.split(os.pathsep)
    assert "/opt/homebrew/bin" in parts
    assert "/usr/local/bin" in parts
    assert parts.count("/opt/homebrew/bin") == 1

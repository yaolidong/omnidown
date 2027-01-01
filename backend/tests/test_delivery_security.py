import secrets
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import proxy, security
from app.extractors.uge_sniffer import build_uge_extracted_media
from app.main import app

client = TestClient(app)


@pytest.fixture
def auth(monkeypatch):
    key = secrets.token_hex(24)
    monkeypatch.setenv("OMNIDOWN_API_KEY", key)
    security.reset_rate_limiter_for_tests()
    return {"X-OmniDown-Key": key}


def test_only_auth_headers_and_single_resource_single_use_tickets(auth):
    path = "/api/v1/clients/browser-extension.zip"
    assert client.get(path, params={"api_key": next(iter(auth.values()))}).status_code == 401
    assert client.post("/api/v1/download-ticket", json={"path": path}).status_code == 401
    result = client.post("/api/v1/download-ticket", json={"path": path}, headers=auth)
    assert result.status_code == 200
    ticket = result.json()["ticket"]
    params = {"ticket": ticket}
    assert client.get("/api/v1/archive", params=params).status_code == 401
    assert client.get(path, params={**params, "filename": "different"}).status_code == 401
    assert client.get(path, params=params).status_code == 200
    assert client.get(path, params=params).status_code == 401


def test_nas_inline_playback_ticket_allows_repeated_range_gets_while_download_stays_single_use(auth):
    inline_path = "/api/v1/nas/files/0123456789abcdef"
    r_inline = client.post("/api/v1/download-ticket", json={"path": inline_path}, headers=auth)
    assert r_inline.status_code == 200
    tk_inline = r_inline.json()["ticket"]
    # Two sequential Range GETs for inline <video> playback must both pass auth (404 missing file, never 401)
    assert client.get(inline_path, params={"ticket": tk_inline}, headers={"Range": "bytes=0-10"}).status_code == 404
    assert client.get(inline_path, params={"ticket": tk_inline}, headers={"Range": "bytes=11-20"}).status_code == 404
    # Must NEVER authorize other paths or ?download=true
    assert client.get("/api/v1/archive", params={"ticket": tk_inline}).status_code == 401
    assert client.get(inline_path, params={"ticket": tk_inline, "download": "true"}).status_code == 401

    # Explicit ?download=true ticket MUST remain strictly single-use
    dl_path = "/api/v1/nas/files/0123456789abcdef?download=true"
    r_dl = client.post("/api/v1/download-ticket", json={"path": dl_path}, headers=auth)
    assert r_dl.status_code == 200
    tk_dl = r_dl.json()["ticket"]
    assert client.get(inline_path, params={"download": "true", "ticket": tk_dl}).status_code == 404
    assert client.get(inline_path, params={"download": "true", "ticket": tk_dl}).status_code == 401


@pytest.mark.parametrize("path", ["https://example.org/a", "//other/api/v1/stream",
                        "/api/v1/archive", "/api/v1/stream?api_key=old", "/api/v1/jobs/123"])
def test_ticket_has_no_general_api_access(auth, path):
    result = client.post("/api/v1/download-ticket", json={"path": path}, headers=auth)
    assert result.status_code == 400


def test_no_page_credentials_on_cross_origin_uge_download():
    media = build_uge_extracted_media(
        page_url="https://93.184.216.34/page", title="Example",
        streams=[{"url": "https://93.184.216.35/clip.mp4"}],
        base_headers={"Cookie": "fixture=value", "User-Agent": "browser"},
    )
    token = proxy._extract_token_from_url(media.variants[0].download_url)
    assert "Cookie" not in proxy.store.get(token).headers


@pytest.mark.parametrize('allow,expected', [('0', 'reserved'), ('1', 'fake_ip')])
def test_diagnostics_identify_fake_ip_without_leaking_details(monkeypatch, allow, expected):
    monkeypatch.setenv('OMNIDOWN_ALLOW_FAKE_IP', allow)
    monkeypatch.setattr('app.diagnostics.get_outbound_proxy', lambda: None)
    info = client.get("/api/v1/health").json()
    assert "ffprobe_available" in info and "playwright_browsers_path" not in info
    with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("198.18.5.7", 443))]):
        result = client.get("/api/v1/system/diagnostics")
    assert result.status_code == 200
    assert result.json()["dns"] == expected
    assert "198.18." not in result.text and "chromium_available" in result.json()


def test_diagnostics_reports_js_runtime_without_paths(monkeypatch):
    monkeypatch.setattr("app.diagnostics.js_runtime_available", lambda: False)
    result = client.get("/api/v1/system/diagnostics")
    assert result.status_code == 200
    assert result.json()["js_runtime_available"] is False
    assert "/" not in result.text


def test_js_runtime_accepts_deno_or_node_22(monkeypatch):
    from app import diagnostics

    monkeypatch.setattr(diagnostics, "resolve_deno", lambda: "/opt/deno")
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "/opt/deno" if name == "deno" else None)
    monkeypatch.setattr(
        diagnostics.subprocess,
        "run",
        lambda *args, **kwargs: type("R", (), {"stdout": "deno 2.3.1\n", "returncode": 0})(),
    )
    assert diagnostics.js_runtime_available() is True

    # Broken/non-executable deno binary (non-zero returncode) must NOT be reported as available.
    monkeypatch.setattr(
        diagnostics.subprocess,
        "run",
        lambda *args, **kwargs: type("R", (), {"stdout": "", "returncode": 1})(),
    )
    assert diagnostics.js_runtime_available() is False

    monkeypatch.setattr(diagnostics, "resolve_deno", lambda: None)
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "/usr/bin/node" if name == "node" else None)
    monkeypatch.setattr(
        diagnostics.subprocess,
        "run",
        lambda *args, **kwargs: type("R", (), {"stdout": "v22.1.0\n", "returncode": 0})(),
    )
    assert diagnostics.js_runtime_available() is True

    monkeypatch.setattr(
        diagnostics.subprocess,
        "run",
        lambda *args, **kwargs: type("R", (), {"stdout": "v21.7.0\n", "returncode": 0})(),
    )
    assert diagnostics.js_runtime_available() is False

    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: None)
    assert diagnostics.js_runtime_available() is False

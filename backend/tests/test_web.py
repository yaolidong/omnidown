"""Drive the actual PWA against a small, deterministic in-process server."""
import os
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import Request
from playwright.sync_api import expect, sync_playwright

from app import security

ROOT = Path(__file__).resolve().parents[1] / "web"


def sample():
    variants = [
        {"label": name, "id": name, "quality": name, "format": fmt,
         "is_audio_only": fmt == "m4a", "download_url": f"/api/v1/stream?token={name}"}
        for name, fmt in (("1080p", "mp4"), ("720p", "mp4"), ("AAC", "m4a"))
    ]
    return {"task_id": "t1", "source_url": "https://example.org/watch", "title": "Test",
            "author": "Test", "platform": "universal", "media_kind": "video",
            "variants": variants, "audio_extract_url": "/api/v1/audio?token=audio"}


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        executable = os.getenv("CHROME_BIN") or shutil.which("google-chrome")
        if not executable and Path(mac).is_file():
            executable = mac
        if not executable and not Path(pw.chromium.executable_path).is_file():
            if os.getenv("CI"):
                pytest.fail("Install Chromium with playwright install chromium")
            pytest.skip("Chromium unavailable")
        instance = pw.chromium.launch(executable_path=executable)
        yield instance
        instance.close()


@pytest.fixture
def origin(monkeypatch):
    # Chromium can send <a download> outside Playwright's page routing.
    # Only serve the fixture bytes, never map a request path to disk.
    monkeypatch.setattr(security, "_TICKETS", {})
    downloads = []

    class Stream(BaseHTTPRequestHandler):
        def log_request(self, code="-", size="-"):
            # Keep bearer tickets out of the HTTP access log.
            self.log_message("%s %s %s", self.command, urlsplit(self.path).path, code)

        def do_GET(self):
            target = urlsplit(self.path)
            if target.path != "/api/v1/stream":
                return self.send_error(404)
            downloads.append((self.path, self.headers))
            if "ticket" in parse_qs(target.query):
                request = Request({"type": "http", "method": "GET", "path": target.path,
                                   "query_string": target.query.encode(), "headers": []})
                if not security._redeem_ticket(request):
                    return self.send_error(401)
            body = b"test media"
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Disposition", 'attachment; filename="Test_Test.mp4"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Stream) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", downloads
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def web(browser, origin):
    page = browser.new_page(service_workers="block", viewport={"width": 390, "height": 844})
    page.set_default_timeout(3000)
    calls, errors = [], []
    config = {"items": [sample()], "stream": 200}
    page.on("pageerror", lambda error: errors.append(str(error)))

    def serve(route):
        target = urlsplit(route.request.url)
        path = target.path
        if path == "/api/v1/stream" and route.request.resource_type != "fetch":
            return route.continue_()
        if path.startswith("/api/"):
            calls.append((path, parse_qs(target.query)))
            if config.get("handler") and config["handler"](path, route):
                return
            if path.endswith("/extract"):
                return route.fulfill(json={"items": config["items"], "errors": []})
            if path.endswith("/stream"):
                return route.fulfill(status=config["stream"], body=b"test media", content_type="video/mp4")
            return route.fulfill(json={"ok": True})
        file = ROOT / (path.lstrip("/") or "index.html")
        if file.is_file() and file.resolve().is_relative_to(ROOT):
            return route.fulfill(path=file)
        return route.fulfill(status=404)

    page.route("**/*", serve)
    try:
        page.goto(origin[0] + "/")
        yield page, config, calls
    finally:
        page.close()
    assert not errors


def extract(page):
    page.locator("#url-input").fill("https://example.org/watch")
    page.locator("#btn-extract").click()
    expect(page.locator(".task-card .is-primary").first).to_be_visible(timeout=2500)


def test_manual_and_batch_use_the_same_choice(web):
    page, _, calls = web
    page.locator('label[for="toggle-auto-download"]').click()
    page.locator('[data-preset="manual"]').click()
    extract(page)
    expect(page.locator("#toggle-auto-download")).to_be_disabled()
    assert not any(path.endswith("/stream") for path, _ in calls)
    page.locator('[data-action="select-format"]').select_option("1")
    with page.expect_download():
        page.locator("#btn-download-all").click()
    assert [params["token"] for path, params in calls if path.endswith("/stream")] == [["720p"]]
    expect(page.locator('[data-action="confirm-save"]')).to_be_visible()
    assert not any(path.endswith("/mark") for path, _ in calls)
    page.locator('[data-action="confirm-save"]').click()
    expect(page.locator(".task-card.is-done")).to_have_count(1)
    assert sum(path.endswith("/mark") for path, _ in calls) == 1


def test_audio_preset_prioritizes_mp3(web):
    page, _, _ = web
    page.locator('[data-preset="audio"]').click()
    extract(page)
    expect(page.locator(".task-card .is-primary").first).to_contain_text("MP3")


def test_error_no_blind_second_handoff(web):
    page, config, calls = web
    config["stream"] = 403
    extract(page)
    page.locator(".task-card .is-primary").first.click()
    expect(page.locator('[data-action="retry"]')).to_be_visible()
    assert not any(path.endswith("/mark") for path, _ in calls)
    assert sum(path.endswith("/stream") for path, _ in calls) == 1
    page.locator("#btn-clear-history").click()
    expect(page.locator('[data-action="retry"]')).to_be_visible()


STREAM = "/api/v1/stream?token=1080p&filename=Test_Test.mp4"


def check_native_download(download, origin, ticket=None):
    base, downloads = origin
    path = STREAM + (f"&ticket={ticket}" if ticket else "")
    assert download.url == base + path
    assert download.failure() is None
    assert download.suggested_filename == "Test_Test.mp4"
    assert download.path().read_bytes() == b"test media"
    [(requested, headers)] = downloads
    assert requested == path
    assert "X-OmniDown-Key" not in headers and "Authorization" not in headers


def test_large_handoff_is_not_completion(web, origin):
    page, config, calls = web
    config["items"][0]["variants"][0]["filesize"] = 1024 ** 3
    extract(page)
    with page.expect_download() as saved:
        page.locator(".task-card .is-primary").first.click()
    check_native_download(saved.value, origin)
    assert not any(path.endswith(("/mark", "/stream", "/download-ticket")) for path, _ in calls)
    expect(page.locator(".task-card.is-done")).to_have_count(0)
    page.locator("#btn-clear-history").click()
    expect(page.locator('[data-action="confirm-save"]')).to_be_visible()


def test_refresh_expired_variant_preserves_quality(web):
    page, config, calls = web
    extract(page)
    page.locator('[data-action="select-format"]').select_option("1")
    config["items"][0]["variants"][1]["download_url"] = "/api/v1/stream?token=fresh720"
    def serve(path, route):
        if path.endswith("/stream") and "token=720p" in route.request.url:
            route.fulfill(status=410, body="expired")
            return True
    config["handler"] = serve
    with page.expect_download():
        page.locator("#btn-download-all").click()
    assert [params["token"][0] for path, params in calls if path.endswith("/stream")] == ["720p", "fresh720"]
    assert sum(path.endswith("/extract") for path, _ in calls) == 2


def test_reload_pauses_without_dropping_existing_job(web):
    page, config, calls = web
    item = sample()
    item.update({"_jobId": "a" * 32, "_dlTargetUrl": item["audio_extract_url"],
                 "_dlFilename": "sound.mp3", "_dlOpts": {"isVideo": False},
                 "_progress": {"active": True, "pct": 72}})
    page.evaluate("x => localStorage.setItem('omnidown_queue_v3',JSON.stringify([x]))", item)
    def serve(path, route):
        if path.endswith("a" * 32):
            route.fulfill(json={"status": "completed", "download_url": "/api/v1/stream?token=done"})
            return True
    config["handler"] = serve
    page.reload()
    expect(page.locator('[data-action="resume"]')).to_be_visible()
    page.locator("#btn-clear-history").click()
    with page.expect_download():
        page.locator('[data-action="resume"]').click()
    assert not any(path.endswith("/jobs") for path, _ in calls)


def test_html_and_bad_range_are_never_saved(web):
    page, config, _ = web
    def serve(path, route):
        if path.endswith("/stream"):
            route.fulfill(status=200, body="<html>login</html>", content_type="text/html")
            return True
    config["handler"] = serve
    extract(page)
    page.locator(".task-card .is-primary").first.click()
    expect(page.locator('[data-action="retry"]')).to_be_visible()
    expect(page.locator('[data-action="confirm-save"]')).to_have_count(0)


def test_legacy_key_removed_and_large_download_uses_ticket(web, origin):
    page, config, calls = web
    issued = []
    page.evaluate("() => localStorage.setItem('omnidown_prefs_v3',JSON.stringify({apiKey:'fixture'}))")
    page.reload()
    assert "apiKey" not in page.evaluate("() => JSON.parse(localStorage.omnidown_prefs_v3)")
    def serve(path, route):
        if path.endswith("download-ticket"):
            assert "api_key" not in route.request.post_data
            assert route.request.headers.get("x-omnidown-key") == "fixture"
            assert route.request.method == "POST"
            assert route.request.post_data_json == {"path": STREAM}
            result = security.issue_ticket(STREAM)
            issued.append(result["ticket"])
            route.fulfill(json=result)
            return True
    config["handler"] = serve
    config["items"][0]["variants"][0]["filesize"] = 1024 ** 3
    extract(page)
    with page.expect_download() as saved:
        page.locator(".task-card .is-primary").first.click()
    [ticket] = issued
    check_native_download(saved.value, origin, ticket)
    assert page.request.get(saved.value.url).status == 401
    expect(page.locator('[data-action="confirm-save"]')).to_be_visible()
    assert not any(path.endswith(("/mark", "/stream")) for path, _ in calls)
    assert sum(path.endswith("/download-ticket") for path, _ in calls) == 1


def test_ticket_scope_and_expiry(web, origin, monkeypatch):
    page, _, _ = web
    base, _ = origin
    ticket = security.issue_ticket(STREAM)["ticket"]
    url = f"{base}{STREAM}&ticket={ticket}"
    assert page.request.get(url.replace("1080p", "720p")).status == 401
    assert page.request.get(url.replace("Test_Test", "other")).status == 401
    assert page.request.get(url).body() == b"test media"
    monkeypatch.setattr(security, "_TICKET_TTL", 0)
    expired = security.issue_ticket(STREAM)["ticket"]
    assert page.request.get(f"{base}{STREAM}&ticket={expired}").status == 401


def test_cancel_pending_ticket_prevents_handoff(web, origin):
    page, config, calls = web
    page.evaluate("sessionStorage.setItem('omnidown_session', 'fixture')")
    page.reload()
    config["items"][0]["variants"][0]["filesize"] = 1024 ** 3
    pending, downloads = [], []
    page.on("download", downloads.append)

    def hold_ticket(path, route):
        if path.endswith("/download-ticket"):
            pending.append(route)
            return True

    config["handler"] = hold_ticket
    extract(page)
    with page.expect_request("**/download-ticket"):
        page.locator(".task-card .is-primary").first.click()
    with page.expect_event("requestfailed", predicate=lambda r: r.url.endswith("/download-ticket")):
        page.locator('[data-action="cancel"]').click()
    expect(page.locator('[data-action="cancel"]')).to_have_count(0)
    assert len(pending) == 1
    expect(page.locator('[data-action="confirm-save"]')).to_have_count(0)
    assert not downloads and not origin[1]
    assert not any(path.endswith(("/mark", "/stream")) for path, _ in calls)


@pytest.mark.parametrize("changed", [False, True])
def test_persistent_bytes_are_checked_before_append(web, changed, tmp_path):
    page, config, _ = web
    item = sample()
    item.update({"_cacheKey": "original", "_dlTargetUrl": item["variants"][0]["download_url"],
                 "_dlFilename": "resume.mp4", "_dlOpts": {"isVideo": True, "forceH264": False},
                 "_progress": {"active": True, "pct": 50}})
    page.evaluate("""x => new Promise((resolve,reject) => {
      localStorage.setItem("omnidown_queue_v3",JSON.stringify([x]));
      const open = indexedDB.open("omnidown-parts",1);
      open.onupgradeneeded = () => open.result.createObjectStore("parts");
      open.onsuccess = () => {
        const tx = open.result.transaction("parts","readwrite");
        tx.objectStore("parts").put({
          data:new Blob(["abc"]), offset:0, total:6, validator:'"v1"'
        },["original",0]);
        tx.oncomplete = resolve;
        tx.onerror = reject;
      };
    })""", item)
    ranges = []
    def serve(path, route):
        if not path.endswith("/stream"):
            return False
        headers = route.request.headers
        ranges.append((headers.get("range"), headers.get("if-range")))
        if headers.get("range"):
            route.fulfill(status=206, body=b"def", headers={
               "Content-Type": "video/mp4", "Content-Range": "bytes 3-5/6",
               "ETag": '"v2"' if changed else '"v1"'})
        else:
            route.fulfill(status=200, body=b"UVWXYZ", content_type="video/mp4")
        return True
    config["handler"] = serve
    page.reload()
    with page.expect_download() as saved:
        page.locator('[data-action="resume"]').click()
    saved.value.save_as(tmp_path / "test.mp4")
    assert ranges[0] == ("bytes=3-", '"v1"')
    assert (tmp_path / "test.mp4").read_bytes() == (b"UVWXYZ" if changed else b"abcdef")
    assert len(ranges) == (2 if changed else 1)

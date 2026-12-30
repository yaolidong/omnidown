"""Drive the actual PWA against a small, deterministic in-process server."""
import os
import shutil
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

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
def web(browser):
    page = browser.new_page(service_workers="block", viewport={"width": 390, "height": 844})
    page.set_default_timeout(3000)
    calls, errors = [], []
    config = {"items": [sample()], "stream": 200}
    page.on("pageerror", lambda error: errors.append(str(error)))

    def serve(route):
        target = urlsplit(route.request.url)
        path = target.path
        if path.startswith("/api/"):
            calls.append((path, parse_qs(target.query)))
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
    page.goto("http://omnidown.test/")
    yield page, config, calls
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


def test_large_handoff_is_not_completion(web):
    page, config, _ = web
    config["items"][0]["variants"][0]["filesize"] = 1024 ** 3
    extract(page)
    with page.expect_download():
        page.locator(".task-card .is-primary").first.click()
    expect(page.locator(".task-card.is-done")).to_have_count(0)
    page.locator("#btn-clear-history").click()
    expect(page.locator('[data-action="confirm-save"]')).to_be_visible()

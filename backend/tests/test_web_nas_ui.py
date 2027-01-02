"""Offline Playwright test verifying Web NAS modal, card NAS/bilingual/transcript/danmaku actions, and SSE push."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from app.main import APP_VERSION

WEB = Path(__file__).resolve().parents[1] / "web"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SERVER = "https://omni.local"


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        exe = os.getenv("CHROME_BIN") or shutil.which("google-chrome")
        if not exe and Path(CHROME).is_file():
            exe = CHROME
        if not exe and not Path(pw.chromium.executable_path).is_file() and not os.getenv("CI"):
            pytest.skip("Chromium unavailable")
        inst = pw.chromium.launch(
            executable_path=exe,
            headless=True,
            args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        yield inst
        inst.close()


def test_web_nas_modal_card_actions_and_subscription_auto_nas(browser):
    ctx = browser.new_context(service_workers="block", viewport={"width": 1280, "height": 860})
    errors: list[str] = []
    nas_saves: list[dict] = []
    auto_nas_posts: list[dict] = []
    notify_posts: list[dict] = []

    def route(r):
        url = r.request.url
        path = url.removeprefix(SERVER)
        if path in ("/", "/index.html"):
            r.fulfill(path=WEB / "index.html", content_type="text/html; charset=utf-8")
        elif path.startswith(("/app.js", "/transfer.js", "/subscriptions.js", "/nas.js", "/styles.css")):
            fname = path.lstrip("/").split("?")[0]
            ct = "text/css; charset=utf-8" if fname.endswith(".css") else "application/javascript; charset=utf-8"
            r.fulfill(path=WEB / fname, content_type=ct)
        elif path.startswith("/icons/"):
            r.fulfill(status=200, content_type="image/svg+xml", body="<svg/>")
        elif path == "/api/v1/health":
            r.fulfill(
                json={
                    "status": "ok",
                    "version": APP_VERSION,
                    "auth_required": False,
                    "hwaccel_encoder": "h264_videotoolbox",
                    "hwaccel_available": True,
                }
            )
        elif path == "/api/v1/extract":
            r.fulfill(
                json={
                    "detected_urls": ["https://www.bilibili.com/video/BV1xx411c7mD"],
                    "items": [
                        {
                            "task_id": "webcard001",
                            "platform": "bilibili",
                            "platform_label": "哔哩哔哩",
                            "source_url": "https://www.bilibili.com/video/BV1xx411c7mD",
                            "resolved_url": "https://www.bilibili.com/video/BV1xx411c7mD",
                            "title": "B站双语弹幕样片",
                            "author": "UP主测试",
                            "duration_seconds": 90,
                            "media_kind": "video",
                            "variants": [
                                {
                                    "id": "v1",
                                    "label": "1080p MP4",
                                    "format": "mp4",
                                    "quality": "1080p",
                                    "download_url": "/api/v1/stream?token=tokvideo1234",
                                }
                            ],
                            "subtitles": [
                                {
                                    "lang": "zh-Hans",
                                    "label": "简体中文 .SRT",
                                    "token": "subzh1234567",
                                    "download_url": "/api/v1/subtitle?token=subzh1234567&format=srt",
                                },
                                {
                                    "lang": "en",
                                    "label": "English .SRT",
                                    "token": "suben1234567",
                                    "download_url": "/api/v1/subtitle?token=suben1234567&format=srt",
                                },
                            ],
                            "danmaku_url": "/api/v1/danmaku?cid=987654321&format=ass&title=demo",
                            "extractor_engine": "ytdlp:BiliBili",
                            "created_at": "2027-01-01T00:00:00Z",
                        }
                    ],
                    "errors": [],
                }
            )
        elif path == "/api/v1/nas/save":
            nas_saves.append(r.request.post_data_json)
            r.fulfill(
                json={
                    "id": "nasitem000000000001",
                    "title": "B站双语弹幕样片",
                    "author": "UP主测试",
                    "platform": "bilibili",
                    "platform_label": "哔哩哔哩",
                    "status": "completed",
                    "progress_pct": 100,
                    "stage": "已归档至 NAS 媒体库",
                    "rel_path": "哔哩哔哩/UP主测试/demo.mp4",
                    "size_bytes": 10485760,
                    "stream_url": "/api/v1/nas/files/nasitem000000000001",
                }
            )
        elif path.startswith("/api/v1/nas/tasks"):
            r.fulfill(
                json={
                    "count": 1,
                    "items": [
                        {
                            "id": "nasitem000000000001",
                            "title": "B站双语弹幕样片",
                            "author": "UP主测试",
                            "platform": "bilibili",
                            "platform_label": "哔哩哔哩",
                            "status": "completed",
                            "progress_pct": 100,
                            "stage": "已归档至 NAS 媒体库",
                            "rel_path": "哔哩哔哩/UP主测试/demo.mp4",
                            "size_bytes": 10485760,
                            "stream_url": "/api/v1/nas/files/nasitem000000000001",
                        }
                    ],
                }
            )
        elif path.startswith("/api/v1/nas/library"):
            r.fulfill(
                json={
                    "total": 1,
                    "download_dir_name": "downloads",
                    "items": [
                        {
                            "id": "nasitem000000000001",
                            "title": "B站双语弹幕样片",
                            "author": "UP主测试",
                            "platform": "bilibili",
                            "platform_label": "哔哩哔哩",
                            "rel_path": "哔哩哔哩/UP主测试/demo.mp4",
                            "size_bytes": 10485760,
                            "file_exists": True,
                            "stream_url": "/api/v1/nas/files/nasitem000000000001",
                        }
                    ],
                }
            )
        elif path == "/api/v1/settings/notifications":
            if r.request.method == "POST":
                notify_posts.append(r.request.post_data_json)
            r.fulfill(
                json={
                    "enabled": bool(notify_posts),
                    "bark_configured": bool(notify_posts),
                    "bark_group": "OmniDown",
                    "telegram_configured": False,
                    "webhook_configured": False,
                    "notify_on_failure": True,
                }
            )
        elif path == "/api/v1/subscriptions":
            r.fulfill(
                json=[
                    {
                        "id": 1,
                        "url": "https://www.douyin.com/user/demo",
                        "paused": False,
                        "auto_nas": bool(auto_nas_posts and auto_nas_posts[-1].get("enabled")),
                        "checked_at": 1700000000,
                        "result": "baseline",
                        "added": 0,
                        "pending": [],
                    }
                ]
            )
        elif path == "/api/v1/subscriptions/1/auto-nas":
            auto_nas_posts.append(r.request.post_data_json)
            r.fulfill(json={"auto_nas": bool(auto_nas_posts[-1].get("enabled"))})
        elif path.startswith("/api/v1/events"):
            r.fulfill(status=200, content_type="text/event-stream", body=": ok\n\n")
        else:
            r.abort()

    ctx.route("**/*", route)
    page = ctx.new_page()
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_default_timeout(4000)
    try:
        page.goto(SERVER + "/")
        page.wait_for_selector("#btn-open-nas")

        # 1. Extract a Bilibili item with 2 subtitles + danmaku
        page.fill("#url-input", "https://www.bilibili.com/video/BV1xx411c7mD")
        page.click("#btn-extract")
        page.wait_for_selector('.task-card[data-task-id="webcard001"]')

        # Card must expose "存到 NAS" button and click must POST /api/v1/nas/save
        page.click('.task-card[data-task-id="webcard001"] [data-action="save-nas"]')
        page.wait_for_timeout(150)
        assert len(nas_saves) == 1
        assert nas_saves[0]["token"] == "tokvideo1234"

        # More menu must include bilingual SRT, Markdown transcript, and Bilibili danmaku ASS!
        page.click('.task-card[data-task-id="webcard001"] .card-more-menu summary')
        menu_text = page.locator('.task-card[data-task-id="webcard001"] .card-more-popover').inner_text()
        assert "双语字幕" in menu_text
        assert "逐字稿" in menu_text
        assert "弹幕" in menu_text

        # 2. Open NAS Media Library modal and verify tasks + library + notification tabs
        page.click("#btn-open-nas")
        page.wait_for_selector("#modal-nas:not([hidden])")
        expect(page.locator("#nas-root")).to_contain_text("B站双语弹幕样片")

        page.click('#nas-root [data-nas-tab="library"]')
        expect(page.locator("#nas-root")).to_contain_text("已归档 1 项媒体")

        page.click('#nas-root [data-nas-tab="notify"]')
        expect(page.locator("#nas-root")).to_contain_text("启用 NAS 完工推送通知")

        # 3. Open Subscriptions modal and toggle auto_nas
        page.click('#modal-nas [data-close="modal-nas"]')
        page.click("#btn-subscriptions")
        page.wait_for_selector("#modal-subscriptions:not([hidden])")
        sw = page.locator('#subscriptions-root [data-action="auto-nas"]')
        sw.click()
        page.wait_for_timeout(150)
        assert len(auto_nas_posts) == 1 and auto_nas_posts[0]["enabled"] is True

        assert not errors, f"Page JS errors: {errors}"
    finally:
        ctx.close()


def test_web_assets_cache_version_consistent_and_nas_modal_cleanup_and_clear_notify(browser):
    index_html = (WEB / "index.html").read_text(encoding="utf-8")
    sw_js = (WEB / "sw.js").read_text(encoding="utf-8")
    for asset in ("styles.css", "transfer.js", "subscriptions.js", "nas.js", "app.js"):
        assert f"/{asset}?v={APP_VERSION}" in index_html, f"index.html missing ?v={APP_VERSION} for {asset}"
        assert f"/{asset}?v={APP_VERSION}" in sw_js, f"sw.js missing ?v={APP_VERSION} for {asset}"
    assert f"omnidown-shell-v{APP_VERSION}" in sw_js

    ctx = browser.new_context(service_workers="block", viewport={"width": 1280, "height": 860})
    errors: list[str] = []
    notify_posts: list[dict] = []
    event_keys: list[str | None] = []

    def route(r):
        url = r.request.url
        path = url.removeprefix(SERVER)
        if path in ("/", "/index.html"):
            r.fulfill(path=WEB / "index.html", content_type="text/html; charset=utf-8")
        elif path.startswith(("/app.js", "/transfer.js", "/subscriptions.js", "/nas.js", "/styles.css")):
            fname = path.lstrip("/").split("?")[0]
            ct = "text/css; charset=utf-8" if fname.endswith(".css") else "application/javascript; charset=utf-8"
            r.fulfill(path=WEB / fname, content_type=ct)
        elif path.startswith("/icons/"):
            r.fulfill(status=200, content_type="image/svg+xml", body="<svg/>")
        elif path == "/api/v1/health":
            r.fulfill(json={"status": "ok", "version": APP_VERSION, "auth_required": True})
        elif path == "/api/v1/system/engine":
            r.fulfill(json={"yt_dlp_version": "2026.12.12", "temp_cache_mb": 0, "archive_count": 0})
        elif path == "/api/v1/system/diagnostics":
            r.fulfill(json={"ffmpeg_available": True, "ffprobe_available": True})
        elif path.startswith("/api/v1/nas/tasks"):
            r.fulfill(json={"count": 0, "items": []})
        elif path == "/api/v1/settings/notifications":
            if r.request.method == "POST":
                notify_posts.append(r.request.post_data_json)
            r.fulfill(
                json={
                    "enabled": True,
                    "bark_configured": not any(p.get("clear_bark") for p in notify_posts),
                    "bark_host": "https://api.day.app",
                    "bark_group": "OmniDown",
                    "telegram_configured": False,
                    "webhook_configured": False,
                    "notify_on_failure": True,
                }
            )
        elif path.startswith("/api/v1/events"):
            event_keys.append(r.request.headers.get("x-omnidown-key"))
            r.fulfill(status=200, content_type="text/event-stream", body="event: ready\ndata: {\"ok\":true}\n\n")
        else:
            r.abort()

    ctx.route("**/*", route)
    page = ctx.new_page()
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_default_timeout(4000)
    try:
        page.goto(SERVER + "/")
        page.wait_for_selector("#btn-open-prefs")
        # Auth is required and no key yet -> should NOT have connected SSE unauthenticated
        page.wait_for_timeout(150)
        assert event_keys == [], f"Should not open SSE without key when auth_required=true, got {event_keys}"

        # Saving API key in Preferences must automatically connect SSE with X-OmniDown-Key!
        page.click("#btn-open-prefs")
        page.fill("#input-api-key", "my-nas-key")
        page.click("#btn-save-prefs")
        page.wait_for_timeout(250)
        assert "my-nas-key" in event_keys, f"Expected SSE reconnect with saved API key, got {event_keys}"

        # Open NAS modal -> Notify tab -> Clear Bark button must POST clear_bark: true
        page.click("#btn-open-nas")
        page.wait_for_selector("#modal-nas:not([hidden])")
        page.click('#nas-root [data-nas-tab="notify"]')
        page.click('#nas-root [data-clear-channel="bark"]')
        page.wait_for_timeout(150)
        assert any(p.get("clear_bark") is True for p in notify_posts), notify_posts

        # Closing NAS modal must destroy the mounted panel so playing media stops cleanly
        page.click('#modal-nas [data-close="modal-nas"]')
        assert page.locator("#nas-root").inner_html() == ""
        assert not errors, f"Page JS errors: {errors}"
    finally:
        ctx.close()

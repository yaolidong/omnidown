"""TDD tests for Bark/Telegram/Webhook notifications and real-time SSE event bus."""
from __future__ import annotations

import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def isolated_notify_env(monkeypatch, tmp_path):
    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIDOWN_API_KEY", "secret-key")
    return tmp_path


@pytest.fixture(scope="module")
def webhook_sink():
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length).decode("utf-8", errors="replace")
            received.append(
                {
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type", ""),
                    "body": body,
                }
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", received
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_notification_settings_security_redaction_and_delivery(isolated_notify_env, monkeypatch, webhook_sink):
    from app import notifications

    base_url, received = webhook_sink
    received.clear()

    # SSRF guard must reject private/loopback endpoints when unpatched
    with pytest.raises(ValueError):
        notifications.save_notification_settings({"webhook_url": "http://127.0.0.1:9999/hook", "enabled": True})
    with pytest.raises(ValueError):
        notifications.save_notification_settings({"bark_url": "http://169.254.169.254/latest", "enabled": True})

    # Allow test sink URL for controlled offline delivery test
    monkeypatch.setattr(notifications, "validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)

    saved = notifications.save_notification_settings(
        {
            "enabled": True,
            "bark_url": f"{base_url}/bark/my-secret-device-key",
            "bark_group": "OmniDown",
            "telegram_bot_token": "123456:SECRET_TG_TOKEN",
            "telegram_chat_id": "99887766",
            "webhook_url": f"{base_url}/hook/custom-secret",
            "notify_on_failure": True,
        }
    )
    assert saved["enabled"] is True
    assert saved["bark_configured"] is True
    assert saved["telegram_configured"] is True
    assert saved["webhook_configured"] is True
    # Secrets MUST NOT leak in redacted summaries
    raw_dump = json.dumps(saved)
    assert "my-secret-device-key" not in raw_dump
    assert "SECRET_TG_TOKEN" not in raw_dump
    assert "custom-secret" not in raw_dump

    cfg_path = isolated_notify_env / "data" / "notifications.json"
    assert cfg_path.is_file()
    mode = stat.S_IMODE(os.stat(cfg_path).st_mode)
    assert mode == 0o600

    # Updating unrelated field must preserve existing secrets
    updated = notifications.save_notification_settings({"bark_group": "NASDownloads"})
    assert updated["bark_configured"] is True
    assert updated["telegram_configured"] is True

    # Dispatch real notification to Bark + Webhook (override telegram API base for test sink)
    monkeypatch.setattr(notifications, "_TELEGRAM_API_BASE", f"{base_url}/tg")
    result = await notifications.dispatch_notification(
        "NAS 归档完成",
        "电影级视频已保存到 downloads/bilibili/UP主/demo.mp4",
        event="nas_completed",
        extra={"task_id": "nas123"},
    )
    assert result["sent"] == 3
    assert result["failed"] == 0
    paths = [r["path"] for r in received]
    assert any(p.startswith("/bark/") for p in paths)
    assert any(p.startswith("/tg/bot123456:SECRET_TG_TOKEN/sendMessage") for p in paths)
    assert any(p.startswith("/hook/") for p in paths)


def test_notification_routes_and_sse_event_bus(isolated_notify_env):
    from app import events

    headers = {"X-OmniDown-Key": "secret-key"}
    with TestClient(app) as client:
        # Requires auth when API key set
        assert client.get("/api/v1/settings/notifications").status_code == 401
        assert client.post("/api/v1/queue/push", json={"item": {"task_id": "t1"}}).status_code == 401

        r_get = client.get("/api/v1/settings/notifications", headers=headers)
        assert r_get.status_code == 200
        assert r_get.json()["enabled"] is False

        # Download-ticket must allow /api/v1/events for authenticated SSE without putting API key in URL
        r_tk = client.post("/api/v1/download-ticket", headers=headers, json={"path": "/api/v1/events"})
        assert r_tk.status_code == 200
        assert r_tk.json()["ticket"]

        # Verify event bus publishes to subscribed queues and /api/v1/queue/push broadcasts
        received = []
        sub_q = events.subscribe_queue()
        try:
            r_push = client.post(
                "/api/v1/queue/push",
                headers=headers,
                json={
                    "item": {
                        "task_id": "push001",
                        "title": "扩展推送视频",
                        "platform": "youtube",
                    }
                },
            )
            assert r_push.status_code == 200
            assert r_push.json()["delivered"] >= 1
            ev = sub_q.get_nowait()
            received.append(ev)
        finally:
            events.unsubscribe_queue(sub_q)
        assert len(received) == 1
        assert received[0]["event"] == "queue_push"
        assert received[0]["data"]["item"]["task_id"] == "push001"


def test_notification_settings_clear_individual_channels(isolated_notify_env, monkeypatch):
    from app import notifications

    monkeypatch.setattr(notifications, "validate_public_url", lambda u, **kw: u)
    notifications.save_notification_settings(
        {
            "enabled": True,
            "bark_url": "https://api.day.app/demoKey",
            "telegram_bot_token": "12345:abc",
            "telegram_chat_id": "99999",
            "webhook_url": "https://hooks.example.com/abc",
        }
    )
    cleared_bark = notifications.save_notification_settings({"clear_bark": True})
    assert cleared_bark["bark_configured"] is False
    assert cleared_bark["telegram_configured"] is True
    assert cleared_bark["webhook_configured"] is True

    cleared_rest = notifications.save_notification_settings(
        {"clear_telegram": True, "clear_webhook": True}
    )
    assert cleared_rest["telegram_configured"] is False
    assert cleared_rest["webhook_configured"] is False

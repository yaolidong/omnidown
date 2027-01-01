"""Multi-channel completion notifications (Bark, Telegram Bot, Generic Webhook) with SSRF protection."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.binaries import get_data_dir
from app.extract_errors import redact_error
from app.sanitizer import build_safe_async_client, validate_public_url
from app.security import OmniDownSecurityMiddleware, is_auth_required, is_loopback_request

_LOCK = threading.Lock()
_TELEGRAM_API_BASE = "https://api.telegram.org"

_DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "bark_url": "",
    "bark_group": "OmniDown",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "webhook_url": "",
    "notify_on_failure": True,
}


def _config_path() -> Path:
    return get_data_dir() / "notifications.json"


def _read_raw_config() -> dict[str, Any]:
    path = _config_path()
    with _LOCK:
        if not path.is_file():
            return dict(_DEFAULT_CONFIG)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                merged = dict(_DEFAULT_CONFIG)
                merged.update({k: data[k] for k in _DEFAULT_CONFIG if k in data})
                return merged
        except Exception:
            pass
    return dict(_DEFAULT_CONFIG)


def _write_raw_config(cfg: dict[str, Any]) -> None:
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg, ensure_ascii=False, indent=2)
    with _LOCK:
        fd, tmp_name = tempfile.mkstemp(prefix=".notify_", dir=str(path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(payload)
            os.replace(tmp_name, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def _mask_secret(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if len(val) <= 4:
        return "****"
    return f"{val[:2]}***{val[-2:]}"


def _host_of(raw_url: str) -> str:
    val = (raw_url or "").strip()
    if not val:
        return ""
    try:
        parts = urlsplit(val)
        return f"{parts.scheme}://{parts.hostname}" if parts.hostname else ""
    except ValueError:
        return ""


def get_notification_settings(*, redact: bool = True) -> dict[str, Any]:
    cfg = _read_raw_config()
    if not redact:
        return cfg
    return {
        "enabled": bool(cfg.get("enabled")),
        "bark_configured": bool(str(cfg.get("bark_url") or "").strip()),
        "bark_host": _host_of(str(cfg.get("bark_url") or "")),
        "bark_group": str(cfg.get("bark_group") or "OmniDown"),
        "telegram_configured": bool(
            str(cfg.get("telegram_bot_token") or "").strip()
            and str(cfg.get("telegram_chat_id") or "").strip()
        ),
        "telegram_chat_id_masked": _mask_secret(str(cfg.get("telegram_chat_id") or "")),
        "webhook_configured": bool(str(cfg.get("webhook_url") or "").strip()),
        "webhook_host": _host_of(str(cfg.get("webhook_url") or "")),
        "notify_on_failure": bool(cfg.get("notify_on_failure", True)),
    }


def save_notification_settings(payload: dict[str, Any]) -> dict[str, Any]:
    cfg = _read_raw_config()

    if "enabled" in payload and payload["enabled"] is not None:
        cfg["enabled"] = bool(payload["enabled"])
    if "notify_on_failure" in payload and payload["notify_on_failure"] is not None:
        cfg["notify_on_failure"] = bool(payload["notify_on_failure"])
    if "bark_group" in payload and payload["bark_group"] is not None:
        cfg["bark_group"] = str(payload["bark_group"]).strip()[:64] or "OmniDown"

    if payload.get("clear_bark"):
        cfg["bark_url"] = ""
    if payload.get("clear_telegram"):
        cfg["telegram_bot_token"] = ""
        cfg["telegram_chat_id"] = ""
    if payload.get("clear_webhook"):
        cfg["webhook_url"] = ""

    for url_field in ("bark_url", "webhook_url"):
        if url_field in payload and payload[url_field] is not None:
            val = str(payload[url_field]).strip()
            if val:
                validate_public_url(val)
            cfg[url_field] = val

    if "telegram_bot_token" in payload and payload["telegram_bot_token"] is not None:
        cfg["telegram_bot_token"] = str(payload["telegram_bot_token"]).strip()[:200]
    if "telegram_chat_id" in payload and payload["telegram_chat_id"] is not None:
        cfg["telegram_chat_id"] = str(payload["telegram_chat_id"]).strip()[:80]

    _write_raw_config(cfg)
    return get_notification_settings(redact=True)


async def dispatch_notification(
    title: str,
    body: str,
    *,
    event: str = "nas_completed",
    extra: dict[str, Any] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    cfg = _read_raw_config()
    if not force and not cfg.get("enabled"):
        return {"sent": 0, "failed": 0, "skipped": True, "channels": []}
    if not force and event == "nas_failed" and not cfg.get("notify_on_failure", True):
        return {"sent": 0, "failed": 0, "skipped": True, "channels": []}

    tasks: list[tuple[str, Any]] = []
    bark_url = str(cfg.get("bark_url") or "").strip()
    tg_token = str(cfg.get("telegram_bot_token") or "").strip()
    tg_chat = str(cfg.get("telegram_chat_id") or "").strip()
    webhook_url = str(cfg.get("webhook_url") or "").strip()

    async def _send_bark(client) -> tuple[str, bool, str]:
        validate_public_url(bark_url)
        resp = await client.post(
            bark_url,
            json={
                "title": title[:120],
                "body": body[:600],
                "group": str(cfg.get("bark_group") or "OmniDown"),
            },
        )
        return ("bark", 200 <= resp.status_code < 300, f"HTTP {resp.status_code}")

    async def _send_telegram(client) -> tuple[str, bool, str]:
        tg_url = f"{_TELEGRAM_API_BASE.rstrip('/')}/bot{tg_token}/sendMessage"
        validate_public_url(tg_url)
        resp = await client.post(
            tg_url,
            json={
                "chat_id": tg_chat,
                "text": f"{title}\n{body}"[:3500],
                "disable_web_page_preview": True,
            },
        )
        return ("telegram", 200 <= resp.status_code < 300, f"HTTP {resp.status_code}")

    async def _send_webhook(client) -> tuple[str, bool, str]:
        validate_public_url(webhook_url)
        payload: dict[str, Any] = {
            "event": event,
            "title": title[:200],
            "body": body[:1000],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if extra:
            payload["extra"] = extra
        resp = await client.post(webhook_url, json=payload)
        return ("webhook", 200 <= resp.status_code < 300, f"HTTP {resp.status_code}")

    if not bark_url and not (tg_token and tg_chat) and not webhook_url:
        return {"sent": 0, "failed": 0, "skipped": True, "channels": []}

    sent = 0
    failed = 0
    channel_results: list[dict[str, Any]] = []
    async with build_safe_async_client(timeout=10.0) as client:
        if bark_url:
            tasks.append(("bark", _send_bark(client)))
        if tg_token and tg_chat:
            tasks.append(("telegram", _send_telegram(client)))
        if webhook_url:
            tasks.append(("webhook", _send_webhook(client)))
        results = await asyncio.gather(*(coro for _, coro in tasks), return_exceptions=True)
        for (name, _), res in zip(tasks, results):
            if isinstance(res, Exception):
                failed += 1
                channel_results.append({"channel": name, "ok": False, "detail": redact_error(str(res))})
            else:
                ch, ok, detail = res
                if ok:
                    sent += 1
                else:
                    failed += 1
                channel_results.append({"channel": ch, "ok": ok, "detail": detail})

    return {"sent": sent, "failed": failed, "skipped": False, "channels": channel_results}


class NotificationSettingsUpdate(BaseModel):
    enabled: bool | None = None
    bark_url: str | None = Field(default=None, max_length=1024)
    bark_group: str | None = Field(default=None, max_length=64)
    telegram_bot_token: str | None = Field(default=None, max_length=256)
    telegram_chat_id: str | None = Field(default=None, max_length=128)
    webhook_url: str | None = Field(default=None, max_length=1024)
    notify_on_failure: bool | None = None
    clear_bark: bool = False
    clear_telegram: bool = False
    clear_webhook: bool = False


def _authorize(request: Request, response: Response) -> None:
    if not any(m.cls is OmniDownSecurityMiddleware for m in request.app.user_middleware):
        raise HTTPException(403, "未启用安全中间件")
    if not is_auth_required() and not is_loopback_request(request):
        raise HTTPException(403, "远程配置推送通知需先设置服务访问密钥")
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/api/v1/settings/notifications",
    tags=["notifications"],
    dependencies=[Depends(_authorize)],
)


@router.get("")
async def read_notification_settings() -> dict[str, Any]:
    return get_notification_settings(redact=True)


@router.post("")
async def update_notification_settings(req: NotificationSettingsUpdate) -> dict[str, Any]:
    try:
        return save_notification_settings(req.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(400, f"通知地址校验失败：{exc}") from exc


@router.post("/test")
async def send_test_notification() -> dict[str, Any]:
    res = await dispatch_notification(
        "OmniDown 推送测试",
        "恭喜！你的 NAS 离线下载与订阅完工通知通道已连通。",
        event="test",
        force=True,
    )
    if res.get("skipped"):
        raise HTTPException(400, "请先配置至少一个通知通道（Bark / Telegram / Webhook）")
    return res

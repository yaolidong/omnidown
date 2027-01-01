from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.binaries import get_data_dir
from app.models import PlatformType

_LOCK = threading.Lock()
_PLATFORMS: tuple[PlatformType, ...] = (
    "douyin",
    "xiaohongshu",
    "kuaishou",
    "weibo",
    "twitter_x",
    "bilibili",
    "youtube",
    "weixin",
    "universal",
)

_CANONICAL_COOKIE_DOMAINS: dict[PlatformType, tuple[str, ...]] = {
    "douyin": ("douyin.com", "iesdouyin.com"),
    "xiaohongshu": ("xiaohongshu.com", "rednote.com"),
    "kuaishou": ("kuaishou.com",),
    "weibo": ("weibo.com", "weibo.cn"),
    "twitter_x": ("x.com", "twitter.com"),
    "bilibili": ("bilibili.com",),
    "youtube": ("youtube.com",),
    "weixin": ("mp.weixin.qq.com", "weixin.qq.com"),
}


def cookie_domains_for(platform: PlatformType, url: str = "") -> tuple[str, ...]:
    """Return canonical cookie domains for a platform so shortlinks still authenticate after redirect."""
    canonical = _CANONICAL_COOKIE_DOMAINS.get(platform)
    if canonical:
        return canonical
    host = (urlparse(url).hostname or "").strip().lower()
    return (host or "example.com",)


def build_playwright_cookies(
    cookie_header: str,
    platform: PlatformType,
    url: str = "",
) -> list[dict[str, Any]]:
    """Build Playwright context.add_cookies() entries scoped to canonical platform domains."""
    cleaned = _clean_cookie_str(cookie_header)
    if not cleaned:
        return []
    domains = cookie_domains_for(platform, url)
    is_canonical = platform in _CANONICAL_COOKIE_DOMAINS
    pw_domains: list[str] = []
    for dom in domains:
        clean_dom = _clean_cookie_str(str(dom)).replace(" ", "").lstrip(".")
        if not clean_dom:
            continue
        pw_dom = f".{clean_dom}" if is_canonical else clean_dom
        if pw_dom not in pw_domains:
            pw_domains.append(pw_dom)
    cookies_out: list[dict[str, Any]] = []
    for pair in cleaned.split(";"):
        if "=" not in pair:
            continue
        k, v = pair.strip().split("=", 1)
        k = k.strip()
        v = v.strip()
        if not k:
            continue
        is_host_prefix = k.startswith("__Host-")
        is_secure_prefix = is_host_prefix or k.startswith("__Secure-")
        for pw_dom in pw_domains:
            entry: dict[str, Any] = {
                "name": k,
                "value": v,
                # __Host- cookies MUST be host-only (no leading dot) and Secure=True per RFC 6265bis.
                "domain": pw_dom.lstrip(".") if is_host_prefix else pw_dom,
                "path": "/",
            }
            if is_secure_prefix:
                entry["secure"] = True
            cookies_out.append(entry)
    return cookies_out


def _cookie_file() -> Path:
    return get_data_dir() / "cookies.json"


def _read_raw() -> dict[str, str]:
    cfile = _cookie_file()
    if not cfile.exists():
        return {}
    try:
        data = json.loads(cfile.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {k: str(v) for k, v in data.items() if isinstance(v, str) and v.strip()}
    except (OSError, json.JSONDecodeError):
        return {}
    return {}


def _write_raw(data: dict[str, str]) -> None:
    data_dir = get_data_dir()
    cfile = _cookie_file()
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    fd, tmp_path = tempfile.mkstemp(dir=data_dir, prefix=".cookies_", suffix=".tmp")
    try:
        os.write(fd, payload.encode("utf-8"))
        os.close(fd)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, cfile)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def _clean_cookie_str(raw: str) -> str:
    return raw.replace("\r", "").replace("\n", "").replace("\t", " ").strip()


def get_cookie(platform: PlatformType, overrides: dict[str, str] | None = None) -> str | None:
    if overrides and overrides.get(platform, "").strip():
        return _clean_cookie_str(overrides[platform])
    # Unscoped cookies must never be replayed to arbitrary websites.
    if platform == "universal":
        return None
    with _LOCK:
        val = _read_raw().get(platform)
        return _clean_cookie_str(val) if val else None


def set_cookie(platform: PlatformType, cookie: str) -> None:
    cleaned = _clean_cookie_str(cookie)
    if platform == "universal" and cleaned:
        raise ValueError("通用站点仅支持按次授权，不保存跨站 Cookie")
    with _LOCK:
        data = _read_raw()
        if cleaned:
            data[platform] = cleaned
        else:
            data.pop(platform, None)
        _write_raw(data)


def delete_cookie(platform: PlatformType) -> None:
    with _LOCK:
        data = _read_raw()
        data.pop(platform, None)
        _write_raw(data)


def _mask_cookie(value: str) -> str:
    return f"******** ({len(value)} chars)"


def list_cookie_status() -> dict[str, dict[str, Any]]:
    with _LOCK:
        data = _read_raw()
    status: dict[str, dict[str, Any]] = {}
    for p in _PLATFORMS:
        val = data.get(p, "") if p != "universal" else ""
        status[p] = {
            "configured": bool(val),
            "preview": _mask_cookie(val) if val else None,
            "length": len(val),
        }
    return status


def write_netscape_cookie_tempfile(cookie_header: str, domain: str | Iterable[str]) -> str:
    """Convert a Cookie header string into a temporary Netscape cookies.txt file for yt-dlp."""
    fd, path = tempfile.mkstemp(prefix="omnidown_ck_", suffix=".txt")
    lines = ["# Netscape HTTP Cookie File\n"]
    raw_domains = [domain] if isinstance(domain, str) else list(domain)
    clean_domains: list[str] = []
    for raw_dom in raw_domains:
        cd = _clean_cookie_str(str(raw_dom)).replace(" ", "")
        if cd:
            norm = cd if cd.startswith(".") else f".{cd}"
            if norm not in clean_domains:
                clean_domains.append(norm)
    if not clean_domains:
        clean_domains = [".example.com"]
    for part in _clean_cookie_str(cookie_header).split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if not k:
            continue
        for d in clean_domains:
            lines.append(f"{d}\tTRUE\t/\tTRUE\t0\t{k}\t{v}\n")
    try:
        os.write(fd, "".join(lines).encode("utf-8"))
        os.close(fd)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return path
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        if os.path.exists(path):
            os.unlink(path)
        raise

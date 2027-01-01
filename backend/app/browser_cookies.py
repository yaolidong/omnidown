from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from app.cookies import list_cookie_status, set_cookie
from app.models import PlatformType

_PLATFORM_DOMAINS: dict[PlatformType, tuple[str, ...]] = {
    "douyin": ("douyin.com", "iesdouyin.com"),
    "xiaohongshu": ("xiaohongshu.com", "rednote.com"),
    "kuaishou": ("kuaishou.com",),
    "weibo": ("weibo.com", "weibo.cn"),
    "twitter_x": ("x.com", "twitter.com"),
    "bilibili": ("bilibili.com",),
    "youtube": ("youtube.com",),
    "weixin": ("mp.weixin.qq.com", "weixin.qq.com"),
}


def detect_local_browsers() -> list[dict[str, Any]]:
    """Detect installed desktop browser profile directories for 1-click local cookie reading."""
    home = Path.home()
    candidates: list[tuple[str, str, list[Path]]] = []

    if sys.platform == "darwin":
        app_sup = home / "Library" / "Application Support"
        candidates = [
            ("chrome", "Google Chrome", [app_sup / "Google" / "Chrome"]),
            ("edge", "Microsoft Edge", [app_sup / "Microsoft Edge"]),
            ("brave", "Brave Browser", [app_sup / "BraveSoftware" / "Brave-Browser"]),
            ("firefox", "Mozilla Firefox", [app_sup / "Firefox" / "Profiles"]),
            ("safari", "Apple Safari", [home / "Library" / "Cookies"]),
        ]
    elif os.name == "nt":
        local_ad = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        roam_ad = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        candidates = [
            ("chrome", "Google Chrome", [local_ad / "Google" / "Chrome" / "User Data"]),
            ("edge", "Microsoft Edge", [local_ad / "Microsoft" / "Edge" / "User Data"]),
            ("brave", "Brave Browser", [local_ad / "BraveSoftware" / "Brave-Browser" / "User Data"]),
            ("firefox", "Mozilla Firefox", [roam_ad / "Mozilla" / "Firefox" / "Profiles"]),
        ]
    else:
        cfg = home / ".config"
        candidates = [
            ("chrome", "Google Chrome", [cfg / "google-chrome"]),
            ("chromium", "Chromium", [cfg / "chromium"]),
            ("edge", "Microsoft Edge", [cfg / "microsoft-edge"]),
            ("brave", "Brave Browser", [cfg / "BraveSoftware" / "Brave-Browser"]),
            ("firefox", "Mozilla Firefox", [home / ".mozilla" / "firefox"]),
        ]

    out: list[dict[str, Any]] = []
    for bid, label, paths in candidates:
        installed = any(p.exists() for p in paths)
        out.append({"id": bid, "label": label, "detected": installed})
    return out


def import_cookies_from_local_browser(
    browser: str,
    platforms: list[PlatformType] | None = None,
) -> dict[str, Any]:
    """Read logged-in cookies directly from a local desktop browser profile via yt-dlp's keyring/sqlite reader."""
    import yt_dlp.cookies

    target_platforms: list[PlatformType] = platforms or list(_PLATFORM_DOMAINS.keys())
    try:
        jar = yt_dlp.cookies.extract_cookies_from_browser(browser)
    except Exception as exc:
        raise RuntimeError(
            f"无法从本机浏览器 ({browser}) 读取 Cookie（如在 Windows 上 Chrome/Edge 正在占用数据库，请关闭浏览器或直接使用 OmniDown 浏览器扩展同步）：{exc}"
        ) from exc

    imported: dict[str, int] = {}
    for plat in target_platforms:
        domains = _PLATFORM_DOMAINS.get(plat, ())
        pairs: dict[str, str] = {}
        for ck in jar:
            if callable(getattr(ck, "is_expired", None)) and ck.is_expired():
                continue
            cdom = (ck.domain or "").lstrip(".").lower()
            if any(cdom == d or cdom.endswith(f".{d}") for d in domains):
                if ck.name and ck.value:
                    pairs[ck.name] = ck.value
        if pairs:
            header_val = "; ".join(f"{k}={v}" for k, v in pairs.items())
            set_cookie(plat, header_val)
            imported[plat] = len(pairs)

    return {
        "browser": browser,
        "imported_platforms": imported,
        "total_platforms_imported": len(imported),
        "cookies": list_cookie_status(),
    }

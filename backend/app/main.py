from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import Any

import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.cookies import delete_cookie, list_cookie_status, set_cookie
from app.extractors import dispatch_extract
from app.models import (
    BatchExtractResponse,
    CookieUpdateRequest,
    ExtractError,
    ExtractRequest,
    PlatformType,
)
from app.proxy import router as proxy_router
from app.sanitizer import detect_platform, extract_urls_from_text, validate_public_url

os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/ms-playwright")

APP_VERSION = "1.0.0"
_BACKEND_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _BACKEND_DIR.parent
_WEB_DIR = _BACKEND_DIR / "web"
_DIST_DIR = _REPO_ROOT / "dist"
_ANDROID_APK_PATH = _DIST_DIR / "omnidown-android.apk"

app = FastAPI(
    title="OmniDown API",
    description="Cross-platform watermark-free video & media extraction backend inspired by Downie & Cobalt.",
    version=APP_VERSION,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(proxy_router)


@app.get("/api/v1/health")
async def health() -> dict[str, Any]:
    apk_ready = _ANDROID_APK_PATH.exists() and _ANDROID_APK_PATH.stat().st_size > 0
    return {
        "status": "ok",
        "version": APP_VERSION,
        "ffmpeg_available": bool(shutil.which("ffmpeg")),
        "aria2_available": bool(shutil.which("aria2c")),
        "yt_dlp_version": yt_dlp.version.__version__,
        "playwright_browsers_path": os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
        "supported_platforms": [
            {"id": "twitter_x", "label": "X / Twitter", "features": ["HD MP4", "GIF", "Multi-Photo", "MP3"]},
            {"id": "douyin", "label": "抖音", "features": ["无水印 MP4", "图文原图", "LivePhoto", "原声 BGM"]},
            {"id": "xiaohongshu", "label": "小红书", "features": ["无水印 MP4", "多图 ZIP", "LivePhoto", "xsec_token"]},
            {"id": "universal", "label": "通用站点 (1000+)", "features": ["YouTube", "Bilibili", "TikTok", "Instagram"]},
        ],
        "android_apk_ready": apk_ready,
    }


def _platform_hint(platform: PlatformType, error_msg: str) -> str:
    low = error_msg.lower()
    if "private" in low or "localhost" in low or "scheme" in low:
        return "仅支持公开访问的 HTTP/HTTPS 媒体链接。"
    if platform == "douyin":
        return "支持 v.douyin.com 短链与带文案分享口令；若遇到风控，请在设置中配置抖音 Cookie。"
    if platform == "xiaohongshu":
        return "请复制包含 xsec_token 的完整链接或 xhslink.com 短链；必要时配置小红书 Cookie。"
    if platform == "twitter_x":
        return "公开视频与动图可直接解析；私密或年龄限制推文需配置 X Cookie。"
    return "确认链接在浏览器中可公开播放，或尝试更新 yt-dlp 与配置对应站点 Cookie。"


@app.post("/api/v1/extract", response_model=BatchExtractResponse)
async def extract_links(req: ExtractRequest) -> BatchExtractResponse:
    urls = extract_urls_from_text(req.text)
    if not urls:
        raise HTTPException(
            status_code=400,
            detail="未在输入文本中识别到有效链接，请粘贴包含 http/https 的视频链接或分享口令。",
        )

    sem = asyncio.Semaphore(4)

    async def _process_one(url: str):
        platform = detect_platform(url)
        try:
            validate_public_url(url)
        except ValueError as exc:
            return None, ExtractError(
                url=url,
                platform=platform,
                error=str(exc),
                hint=_platform_hint(platform, str(exc)),
            )

        async with sem:
            try:
                media = await dispatch_extract(url, platform, cookies=req.cookies)
                return media, None
            except Exception as exc:
                msg = str(exc)
                return None, ExtractError(
                    url=url,
                    platform=platform,
                    error=msg,
                    hint=_platform_hint(platform, msg),
                )

    results = await asyncio.gather(*[_process_one(u) for u in urls])
    items = [r[0] for r in results if r[0] is not None]
    errors = [r[1] for r in results if r[1] is not None]
    return BatchExtractResponse(detected_urls=urls, items=items, errors=errors)


@app.get("/api/v1/settings/cookies")
async def get_cookie_settings() -> dict[str, Any]:
    return {"cookies": list_cookie_status()}


@app.post("/api/v1/settings/cookies")
async def update_cookie_setting(req: CookieUpdateRequest) -> dict[str, Any]:
    set_cookie(req.platform, req.cookie)
    return {"ok": True, "cookies": list_cookie_status()}


@app.delete("/api/v1/settings/cookies/{platform}")
async def remove_cookie_setting(platform: PlatformType) -> dict[str, Any]:
    delete_cookie(platform)
    return {"ok": True, "cookies": list_cookie_status()}


@app.get("/api/v1/clients/info")
async def clients_info() -> dict[str, Any]:
    apk_exists = _ANDROID_APK_PATH.exists() and _ANDROID_APK_PATH.stat().st_size > 0
    apk_size = _ANDROID_APK_PATH.stat().st_size if apk_exists else 0
    github_repo = os.environ.get("OMNIDOWN_GITHUB_REPO", "yaolidong/omnidown")
    return {
        "version": APP_VERSION,
        "android": {
            "ready": apk_exists,
            "filename": "omnidown-android.apk",
            "download_url": "/api/v1/clients/android.apk" if apk_exists else None,
            "size_bytes": apk_size,
            "size_mb": round(apk_size / (1024 * 1024), 2) if apk_size else None,
            "features": ["系统分享菜单直达 (ACTION_SEND)", "剪贴板自动识别", "后台直链/MP3 下载", "自定义服务端地址"],
        },
        "macos": {
            "ready": False,
            "filename": "OmniDown-macOS.dmg",
            "release_url": f"https://github.com/{github_repo}/releases",
            "actions_url": f"https://github.com/{github_repo}/actions",
            "note": "通过 GitHub Actions (macos-latest) 自动构建原生 macOS .dmg 安装包，也可直接安装桌面 PWA。",
        },
        "windows": {
            "ready": False,
            "filename": "OmniDown-Windows-x64.zip",
            "release_url": f"https://github.com/{github_repo}/releases",
            "actions_url": f"https://github.com/{github_repo}/actions",
            "note": "通过 GitHub Actions (windows-latest) 自动构建原生 Windows x64 安装包，也可直接安装桌面 PWA。",
        },
        "pwa": {
            "ready": True,
            "manifest_url": "/manifest.webmanifest",
            "note": "支持 Chrome / Edge / Safari 一键安装到桌面或手机主屏（含系统分享目标 Share Target）。",
        },
    }


@app.get("/api/v1/clients/android.apk")
async def download_android_apk() -> FileResponse:
    if not _ANDROID_APK_PATH.exists():
        raise HTTPException(
            status_code=404,
            detail="Android APK 尚未构建完成，请稍后刷新或运行 flutter build apk --release。",
        )
    return FileResponse(
        path=str(_ANDROID_APK_PATH),
        media_type="application/vnd.android.package-archive",
        filename="omnidown-android.apk",
        headers={"Content-Disposition": 'attachment; filename="omnidown-android.apk"'},
    )


# Mount static Web/PWA frontend LAST so /api/v1/* routes take precedence.
_WEB_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/", StaticFiles(directory=str(_WEB_DIR), html=True), name="web")

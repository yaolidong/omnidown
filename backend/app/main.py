from __future__ import annotations

import asyncio
import io
import os
import shutil
import zipfile
from pathlib import Path
from typing import Any

import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.cookies import delete_cookie, list_cookie_status, set_cookie
from app.extractors import dispatch_extract
from app.extractors.playlist import inspect_playlist
from app.extractors.uge_sniffer import import_uge_streams, sniff_webpage_media
from app.models import (
    BatchExtractResponse,
    CookieUpdateRequest,
    ExtractedMedia,
    ExtractError,
    ExtractRequest,
    PlatformType,
    PlaylistInspectRequest,
    PlaylistInspectResponse,
    UgeImportRequest,
    UgeSniffRequest,
)
from app.proxy import router as proxy_router
from app.sanitizer import detect_platform, extract_urls_from_text, validate_public_url

os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/ms-playwright")

APP_VERSION = "2.0.0"
_BACKEND_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _BACKEND_DIR.parent
_WEB_DIR = _BACKEND_DIR / "web"
_DIST_DIR = _REPO_ROOT / "dist"
_ANDROID_APK_PATH = _DIST_DIR / "omnidown-android.apk"
_BROWSER_EXT_DIR = (
    _REPO_ROOT / "browser_extension"
    if (_REPO_ROOT / "browser_extension").exists()
    else _BACKEND_DIR / "browser_extension"
)

app = FastAPI(
    title="OmniDown API",
    description="Cross-platform watermark-free video & media extraction backend inspired by Downie 4 & Cobalt.",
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
    ext_ready = (_BROWSER_EXT_DIR / "manifest.json").exists()
    return {
        "status": "ok",
        "version": APP_VERSION,
        "ffmpeg_available": bool(shutil.which("ffmpeg")),
        "aria2_available": bool(shutil.which("aria2c")),
        "yt_dlp_version": yt_dlp.version.__version__,
        "playwright_browsers_path": os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
        "supported_platforms": [
            {"id": "twitter_x", "label": "X / Twitter", "features": ["HD MP4", "多视频推文", "GIF", "Multi-Photo", "ID3 MP3"]},
            {"id": "douyin", "label": "抖音", "features": ["无水印 MP4", "图文原图", "LivePhoto", "原声 BGM"]},
            {"id": "xiaohongshu", "label": "小红书", "features": ["无水印 MP4", "多图 ZIP", "LivePhoto", "xsec_token"]},
            {"id": "universal", "label": "通用站点 (1000+)", "features": ["YouTube/B站", "播放列表/多P", "SRT字幕", "UGE嗅探"]},
        ],
        "android_apk_ready": apk_ready,
        "browser_extension_ready": ext_ready,
    }


def _platform_hint(platform: PlatformType, error_msg: str) -> str:
    low = error_msg.lower()
    if "private" in low or "localhost" in low or "scheme" in low:
        return "仅支持公开访问的 HTTP/HTTPS 媒体链接。"
    if platform == "douyin":
        return "支持 v.douyin.com 短链与带文案分享口令；若遇到风控，可安装浏览器扩展自动同步 Cookie 或点击「UGE 嗅探」。"
    if platform == "xiaohongshu":
        return "请复制包含 xsec_token 的完整链接或 xhslink.com 短链；必要时通过浏览器扩展同步 Cookie。"
    if platform == "twitter_x":
        return "公开视频与动图可直接解析；私密或年龄限制推文可通过浏览器扩展自动携带 X Cookie。"
    return "确认链接可公开播放，或安装 OmniDown 浏览器扩展一键带 Cookie 解析 / 点击卡片「UGE 引导嗅探」兜底。"


def _apply_h264_flag(media: ExtractedMedia, force_h264: bool) -> ExtractedMedia:
    if not force_h264:
        return media
    for v in media.variants:
        if not v.is_audio_only and "h264=" not in v.download_url:
            sep = "&" if "?" in v.download_url else "?"
            v.download_url = f"{v.download_url}{sep}h264=true"
    return media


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
                return _apply_h264_flag(media, req.force_h264), None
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


@app.post("/api/v1/playlist/inspect", response_model=PlaylistInspectResponse)
async def inspect_playlist_route(req: PlaylistInspectRequest) -> PlaylistInspectResponse:
    urls = extract_urls_from_text(req.url)
    target = urls[0] if urls else req.url.strip()
    try:
        return await inspect_playlist(target, cookies=req.cookies, limit=req.limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"播放列表/多P解析失败：{exc}") from exc


@app.post("/api/v1/uge/sniff", response_model=ExtractedMedia)
async def uge_sniff_route(req: UgeSniffRequest) -> ExtractedMedia:
    urls = extract_urls_from_text(req.url)
    target = urls[0] if urls else req.url.strip()
    try:
        return await sniff_webpage_media(
            target, cookies=req.cookies, wait_ms=req.wait_ms, mobile=req.mobile
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/v1/uge/import", response_model=ExtractedMedia)
async def uge_import_route(req: UgeImportRequest) -> ExtractedMedia:
    try:
        return import_uge_streams(req)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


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
    ext_exists = (_BROWSER_EXT_DIR / "manifest.json").exists()
    github_repo = os.environ.get("OMNIDOWN_GITHUB_REPO", "yaolidong/omnidown")
    return {
        "version": APP_VERSION,
        "browser_extension": {
            "ready": ext_exists,
            "filename": "omnidown-browser-extension.zip",
            "download_url": "/api/v1/clients/browser-extension.zip" if ext_exists else None,
            "features": [
                "一键发送当前网页至 OmniDown",
                "自动携带浏览器登录 Cookie 解风控",
                "内置 UGE 页面媒体流直接嗅探",
                "支持 Chrome / Edge / Brave / Arc",
            ],
        },
        "android": {
            "ready": apk_exists,
            "filename": "omnidown-android.apk",
            "download_url": "/api/v1/clients/android.apk" if apk_exists else None,
            "size_bytes": apk_size,
            "size_mb": round(apk_size / (1024 * 1024), 2) if apk_size else None,
            "features": [
                "系统分享菜单直达 (ACTION_SEND)",
                "断点续传 / 暂停与取消队列",
                "九宫格图集预览 + SRT 字幕 + MP3 封面",
                "动态命名模板与历史持久化",
            ],
        },
        "macos": {
            "ready": False,
            "filename": "OmniDown-macOS.dmg",
            "release_url": f"https://github.com/{github_repo}/releases",
            "actions_url": f"https://github.com/{github_repo}/actions",
            "note": "内置 macOS 菜单栏常驻、窗口置顶、拖拽入队与本地 Sidecar 自启引擎（GitHub Actions 自动打包 .dmg）。",
        },
        "windows": {
            "ready": False,
            "filename": "OmniDown-Windows-x64.zip",
            "release_url": f"https://github.com/{github_repo}/releases",
            "actions_url": f"https://github.com/{github_repo}/actions",
            "note": "内置悬浮置顶窗口、断点续传、一键打开资源管理器与本地 Sidecar 自启引擎（GitHub Actions 自动打包 x64）。",
        },
        "pwa": {
            "ready": True,
            "manifest_url": "/manifest.webmanifest",
            "note": "支持 Chrome / Edge / Safari 一键安装到桌面或手机主屏（含系统分享目标 Share Target）。",
        },
    }


@app.get("/api/v1/clients/browser-extension.zip")
async def download_browser_extension() -> Response:
    if not (_BROWSER_EXT_DIR / "manifest.json").exists():
        raise HTTPException(status_code=404, detail="Browser extension files not found")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(_BROWSER_EXT_DIR.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(_BROWSER_EXT_DIR).as_posix()
                zf.write(file_path, arcname=f"omnidown-extension/{rel}")
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="omnidown-browser-extension.zip"'},
    )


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

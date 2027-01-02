from __future__ import annotations

import asyncio
import io
import os
import zipfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.binaries import (
    ensure_runtime_path,
    get_data_dir,
    get_hot_plugins_dir,
    prepend_hot_plugin_path,
    resolve_aria2c,
    resolve_ffmpeg,
    resolve_ffprobe,
)

ensure_runtime_path()
prepend_hot_plugin_path()

from app.diagnostics import diagnostics
from app.events import router as events_router
from app.hwaccel import detect_best_h264_encoder
from app.nas_library import get_download_dir, router as nas_router
from app.notifications import router as notifications_router
from app.browser_cookies import detect_local_browsers, import_cookies_from_local_browser
from app.cookies import delete_cookie, list_cookie_status, set_cookie
from app.extract_errors import redact_error
from app.extractors import dispatch_extract
from app.extractors.playlist import inspect_playlist
from app.extractors.uge_sniffer import NoStreamsFound, import_uge_streams, sniff_webpage_media
from app.uge_browser import BrowserUnavailable
from app.subscriptions import router as subscriptions_router
from app.models import (
    ArchiveMarkRequest,
    BatchExtractResponse,
    BrowserCookieImportRequest,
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
from app.security import (
    ALLOWED_ORIGIN_REGEX,
    OmniDownSecurityMiddleware,
    get_allowed_cors_origins,
    get_rate_limit_per_min,
    is_auth_required,
    issue_ticket,
    is_loopback_request,
)
from app.sponsorblock import fetch_sponsor_segments
from app.storage import (
    clear_archive,
    count_archived,
    enforce_temp_cache_quota,
    get_temp_cache_usage_mb,
    list_archived,
    mark_archived,
)
from app.updater import current_ytdlp_version, hot_update_ytdlp, is_hot_patched


APP_VERSION = "4.0.0"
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
    description="Cross-platform watermark-free video, audio, subtitle & gallery downloader (v4.0.0).",
    version=APP_VERSION,
)

# Register CORSMiddleware BEFORE OmniDownSecurityMiddleware (Starlette stacks LIFO)
# so OmniDownSecurityMiddleware is outermost and blocks DNS Rebinding Host headers even on OPTIONS preflight.
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_allowed_cors_origins(),
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)
app.add_middleware(OmniDownSecurityMiddleware)

app.include_router(proxy_router)
app.include_router(subscriptions_router)
app.include_router(events_router)
app.include_router(notifications_router)
app.include_router(nas_router)


@app.get("/api/v1/health")
async def health() -> dict[str, Any]:
    apk_ready = _ANDROID_APK_PATH.exists() and _ANDROID_APK_PATH.stat().st_size > 0
    ext_ready = (_BROWSER_EXT_DIR / "manifest.json").exists()
    ffmpeg_bin = resolve_ffmpeg()
    aria2_bin = resolve_aria2c()
    hw_info = await asyncio.to_thread(detect_best_h264_encoder, ffmpeg_bin)
    return {
        "status": "ok",
        "version": APP_VERSION,
        "auth_required": is_auth_required(),
        "rate_limit_per_min": get_rate_limit_per_min(),
        "ffmpeg_available": bool(ffmpeg_bin),
        "ffmpeg_bundled": bool(ffmpeg_bin and "imageio_ffmpeg" in ffmpeg_bin),
        "aria2_available": bool(aria2_bin),
        "hwaccel_encoder": hw_info.get("encoder", "libx264"),
        "hwaccel_available": bool(hw_info.get("hardware", False)),
        "yt_dlp_version": current_ytdlp_version(),
        "yt_dlp_hot_patched": is_hot_patched(),
        "archive_count": count_archived(),
        "ffprobe_available": bool(resolve_ffprobe()),
        "supported_platforms": [
            {"id": "twitter_x", "label": "X / Twitter", "features": ["HD MP4", "多视频推文", "真 GIF 转换", "Multi-Photo", "ID3 MP3/FLAC"]},
            {"id": "douyin", "label": "抖音", "features": ["无水印 MP4", "博主主页/合集", "图文原图", "LivePhoto", "原声 BGM"]},
            {"id": "xiaohongshu", "label": "小红书", "features": ["4K/1080p 原画 MP4", "原生 SRT 字幕", "博主主页", "多图 ZIP", "LivePhoto"]},
            {"id": "kuaishou", "label": "快手", "features": ["无水印 MP4", "多码率原画", "图集 ZIP", "博主主页"]},
            {"id": "weibo", "label": "微博", "features": ["1080P/4K 视频", "九宫格原图", "LivePhoto", "博主主页追更"]},
            {"id": "bilibili", "label": "哔哩哔哩", "features": ["1080P/4K DASH", "原生弹幕 ASS", "分 P 选集", "SponsorBlock", "多编码保留"]},
            {"id": "youtube", "label": "YouTube", "features": ["4K/8K 多编码", "双语字幕/逐字稿", "章节/跳过广告", "音频提取"]},
            {"id": "weixin", "label": "微信 / 公众号", "features": ["公众号原生多清晰度视频", "内嵌腾讯视频", "MP3 语音", "高清图文 ZIP"]},
            {"id": "universal", "label": "通用站点 (1000+)", "features": ["长尾公开站点", "自动 UGE 嗅探", "片段裁剪", "Aria2/硬件加速"]},
        ],
        "android_apk_ready": apk_ready,
        "browser_extension_ready": ext_ready,
    }


def _redact_path(raw: str | Path | None, show_full: bool) -> str | None:
    if not raw:
        return None
    s = str(raw)
    return s if show_full else Path(s).name


@app.post("/api/v1/download-ticket")
async def create_download_ticket(payload: dict[str, str], response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return issue_ticket(payload.get("path", ""))


@app.get("/api/v1/system/diagnostics")
async def check_runtime() -> dict:
    return await diagnostics()


@app.get("/api/v1/system/engine")
async def system_engine_status(request: Request) -> dict[str, Any]:
    show_full = is_auth_required() or is_loopback_request(request)
    ffmpeg_bin = resolve_ffmpeg()
    hw_info = await asyncio.to_thread(detect_best_h264_encoder, ffmpeg_bin)
    return {
        "version": APP_VERSION,
        "yt_dlp_version": current_ytdlp_version(),
        "yt_dlp_hot_patched": is_hot_patched(),
        "ffmpeg_path": _redact_path(ffmpeg_bin, show_full),
        "ffprobe_path": _redact_path(resolve_ffprobe(), show_full),
        "aria2c_path": _redact_path(resolve_aria2c(), show_full),
        "hwaccel_encoder": hw_info.get("encoder", "libx264"),
        "hwaccel_available": bool(hw_info.get("hardware", False)),
        "nas_download_dir": _redact_path(get_download_dir(), show_full),
        "data_dir": _redact_path(get_data_dir(), show_full),
        "hot_plugins_dir": _redact_path(get_hot_plugins_dir(), show_full),
        "archive_count": count_archived(),
        "temp_cache_mb": get_temp_cache_usage_mb(),
        "auth_required": is_auth_required(),
        "rate_limit_per_min": get_rate_limit_per_min(),
        "local_browsers": detect_local_browsers() if show_full else [],
    }


@app.post("/api/v1/system/update-ytdlp")
async def trigger_ytdlp_hot_update(force: bool = False) -> dict[str, Any]:
    try:
        return await hot_update_ytdlp(force=force)
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"yt-dlp 在线热更新失败：{redact_error(str(exc))}"
        ) from exc


@app.post("/api/v1/system/cleanup-cache")
async def cleanup_temp_cache() -> dict[str, Any]:
    return enforce_temp_cache_quota(max_mb=0, max_age_sec=0)


@app.get("/api/v1/archive")
async def get_download_archive(limit: int = 100) -> dict[str, Any]:
    return {"count": count_archived(), "items": list_archived(limit=limit)}


@app.post("/api/v1/archive/mark")
async def mark_download_archive(req: ArchiveMarkRequest) -> dict[str, Any]:
    key = mark_archived(
        platform=req.platform,
        source_url=req.source_url,
        title=req.title,
        author=req.author,
        media_id=req.media_id,
        output_key=req.output_key,
    )
    return {"ok": True, "archive_key": key, "count": count_archived()}


@app.delete("/api/v1/archive")
async def clear_download_archive() -> dict[str, Any]:
    deleted = clear_archive()
    return {"ok": True, "deleted": deleted, "count": 0}


def _platform_hint(platform: PlatformType, error_msg: str, resolved_url: str = "") -> str:
    from app.extract_errors import classify_extract_error

    low = error_msg.lower()
    if "resolves to private/reserved" in low:
        return "域名解析到保留地址（常见于代理 Fake-IP 模式），可在服务端设置 OMNIDOWN_ALLOW_FAKE_IP=1 或 OMNIDOWN_HTTP_PROXY。"
    _error, classified = classify_extract_error(platform, error_msg, resolved_url)
    if classified:
        return classified
    if "private" in low or "localhost" in low or "scheme" in low:
        return "仅支持公开访问的 HTTP/HTTPS 媒体链接。"
    if platform == "douyin":
        return "支持 v.douyin.com 短链与口令；若遇风控，可点击「本机浏览器导入 Cookie」、安装浏览器扩展或点击「UGE 嗅探」。"
    if platform == "xiaohongshu":
        return "请确认链接仍可打开后重试。"
    if platform == "kuaishou":
        return "请确认作品仍可打开后重试。"
    if platform == "weibo":
        return "支持 weibo.com / m.weibo.cn 视频与多图博文；如遇访客限制请导入微博登录 Cookie。"
    if platform == "twitter_x":
        return "公开视频与动图可直接解析；私密或年龄限制推文请登录 X 账号或通过浏览器扩展携带 Cookie。"
    if platform == "bilibili":
        return "公开视频可直接解析；1080P+/大会员画质或遇 412 风控时，请导入/登录 B 站账号。"
    if platform == "youtube":
        return "请确认服务端已安装 Deno 或 Node 22+；若遇登录/机器人验证，请导入 YouTube 登录态。"
    if platform == "weixin":
        return "支持微信公众号文章（mp.weixin.qq.com）原生视频、音频与高清图文；微信视频号受加密保护，无法匿名直下。"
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
                scoped = None
                if req.cookies and platform in req.cookies and (platform != "universal" or len(urls) == 1):
                    scoped = {platform: req.cookies[platform]}
                media = await dispatch_extract(
                    url,
                    platform,
                    cookies=scoped,
                    auto_uge_fallback=req.auto_uge_fallback,
                )
                if req.check_sponsorblock and media.media_kind == "video":
                    segs = await fetch_sponsor_segments(media.resolved_url or url)
                    if segs:
                        media.sponsor_segments = segs
                return _apply_h264_flag(media, req.force_h264), None
            except Exception as exc:
                msg = redact_error(str(exc))
                resolved = getattr(exc, "resolved_url", "") or ""
                return None, ExtractError(
                    url=url,
                    platform=platform,
                    error=msg,
                    hint=_platform_hint(platform, msg, resolved),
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
        return await inspect_playlist(
            target,
            cookies=req.cookies,
            limit=req.limit,
            skip_downloaded=req.skip_downloaded,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=redact_error(str(exc))) from exc
    except Exception as exc:
        if isinstance(exc, BrowserUnavailable):
            raise HTTPException(status_code=503, detail=str(exc)) from None
        raise HTTPException(status_code=502, detail="播放列表或博主主页解析失败，请检查主页是否公开，或稍后重试。") from None


@app.post("/api/v1/uge/sniff", response_model=ExtractedMedia)
async def uge_sniff_route(req: UgeSniffRequest) -> ExtractedMedia:
    urls = extract_urls_from_text(req.url)
    target = urls[0] if urls else req.url.strip()
    try:
        return await sniff_webpage_media(
            target, cookies=req.cookies, wait_ms=req.wait_ms, mobile=req.mobile
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=redact_error(str(exc))) from exc
    except BrowserUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except NoStreamsFound as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=502, detail="深度嗅探失败，请检查浏览器能否正常启动及页面是否可访问后重试。") from None


@app.post("/api/v1/uge/import", response_model=ExtractedMedia)
async def uge_import_route(req: UgeImportRequest) -> ExtractedMedia:
    try:
        return import_uge_streams(req)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=redact_error(str(exc))) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=redact_error(str(exc))) from exc


@app.get("/api/v1/settings/cookies")
async def get_cookie_settings() -> dict[str, Any]:
    return {"cookies": list_cookie_status(), "local_browsers": detect_local_browsers()}


@app.post("/api/v1/settings/cookies")
async def update_cookie_setting(req: CookieUpdateRequest) -> dict[str, Any]:
    try:
        set_cookie(req.platform, req.cookie)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "cookies": list_cookie_status()}


@app.delete("/api/v1/settings/cookies/{platform}")
async def remove_cookie_setting(platform: PlatformType) -> dict[str, Any]:
    delete_cookie(platform)
    return {"ok": True, "cookies": list_cookie_status()}


@app.get("/api/v1/settings/browser-cookies")
async def list_local_browsers_route() -> dict[str, Any]:
    return {"browsers": detect_local_browsers()}


@app.post("/api/v1/settings/browser-cookies/import")
async def import_browser_cookies_route(req: BrowserCookieImportRequest) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            import_cookies_from_local_browser, req.browser, req.platforms
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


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
                "仅在本次勾选授权后使用当前网页登录信息",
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
                "系统分享菜单直达 + 自动刷新系统相册 (MediaScanner)",
                "系统通知栏实时下载进度 + 唤醒锁后台保活",
                "无后端纯本地离线直连解析兜底 (抖音/小红书/X/微博)",
                "时间段裁剪 / 多格式音频 / 真 GIF 导出",
            ],
        },
        "macos": {
            "ready": False,
            "filename": "OmniDown-macOS.dmg",
            "release_url": f"https://github.com/{github_repo}/releases",
            "actions_url": f"https://github.com/{github_repo}/actions",
            "note": "内嵌静态 FFmpeg + Sidecar 零依赖双击即用、菜单栏常驻、置顶拖拽与本机浏览器 Cookie 直读。",
        },
        "windows": {
            "ready": False,
            "filename": "OmniDown-Windows-x64.zip",
            "release_url": f"https://github.com/{github_repo}/releases",
            "actions_url": f"https://github.com/{github_repo}/actions",
            "note": "内嵌静态 FFmpeg + Sidecar 零依赖双击即用、置顶悬浮窗、Aria2 多线程加速与 yt-dlp 在线热更新。",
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

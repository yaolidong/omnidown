from __future__ import annotations

import asyncio
import hashlib
import importlib
import io
import os
import shutil
import sys
import tempfile
import zipfile
from typing import Any

import yt_dlp

from app.binaries import get_hot_plugins_dir, prepend_hot_plugin_path
from app.sanitizer import build_safe_async_client

_PYPI_YTDLP_JSON = "https://pypi.org/pypi/yt-dlp/json"
_ALLOWED_WHEEL_PREFIXES = (
    "https://files.pythonhosted.org/",
    "https://pypi.org/",
)
_UPDATE_LOCK = asyncio.Lock()


def get_ytdlp():
    """Return the active (potentially hot-patched) yt_dlp module object."""
    mod = sys.modules.get("yt_dlp")
    if mod is not None:
        return mod
    return importlib.import_module("yt_dlp")


def current_ytdlp_version() -> str:
    active = get_ytdlp()
    return str(getattr(active.version, "__version__", "unknown"))


def is_hot_patched() -> bool:
    active = get_ytdlp()
    mod_file = getattr(active, "__file__", "") or ""
    return str(get_hot_plugins_dir()) in mod_file


def _reload_ytdlp_modules() -> str:
    plugins_dir = prepend_hot_plugin_path()
    p_str = str(plugins_dir)
    if p_str in sys.path:
        sys.path.remove(p_str)
    sys.path.insert(0, p_str)

    # Clear cached yt_dlp submodules so Python imports the hot-updated package cleanly
    to_remove = [m for m in list(sys.modules.keys()) if m == "yt_dlp" or m.startswith("yt_dlp.")]
    for m in to_remove:
        sys.modules.pop(m, None)

    fresh = importlib.import_module("yt_dlp")
    importlib.import_module("yt_dlp.version")
    globals()["yt_dlp"] = fresh

    # Rebind any already-imported extractor modules holding a module-level yt_dlp reference
    for consumer_name in (
        "app.extractors.universal_ytdlp",
        "app.extractors.playlist",
    ):
        consumer = sys.modules.get(consumer_name)
        if consumer is not None and hasattr(consumer, "yt_dlp"):
            setattr(consumer, "yt_dlp", fresh)

    return str(getattr(fresh.version, "__version__", "unknown"))


async def check_latest_ytdlp_pypi() -> dict[str, Any]:
    async with build_safe_async_client(timeout=12.0) as client:
        resp = await client.get(_PYPI_YTDLP_JSON, headers={"Accept": "application/json"})
        resp.raise_for_status()
        data = resp.json()

    info = data.get("info") or {}
    latest_ver = str(info.get("version") or "").strip()
    urls = data.get("urls") or []
    wheel_info: dict[str, Any] | None = None
    for u in urls:
        if (
            isinstance(u, dict)
            and u.get("packagetype") == "bdist_wheel"
            and str(u.get("filename") or "").endswith("py3-none-any.whl")
        ):
            wheel_info = u
            break

    return {
        "current_version": current_ytdlp_version(),
        "latest_version": latest_ver,
        "update_available": bool(latest_ver and latest_ver != current_ytdlp_version()),
        "wheel_url": wheel_info.get("url") if wheel_info else None,
        "sha256": (wheel_info.get("digests") or {}).get("sha256") if wheel_info else None,
    }


async def hot_update_ytdlp(*, force: bool = False) -> dict[str, Any]:
    """Download, verify SHA-256 & origin, and hot-swap pure-Python yt-dlp wheel without Python/pip."""
    async with _UPDATE_LOCK:
        before_ver = current_ytdlp_version()
        meta = await check_latest_ytdlp_pypi()
        latest_ver = meta["latest_version"]
        wheel_url = str(meta["wheel_url"] or "")
        expected_sha256 = meta["sha256"]

        if not force and latest_ver == before_ver:
            return {
                "updated": False,
                "previous_version": before_ver,
                "current_version": before_ver,
                "latest_version": latest_ver,
                "hot_patched": is_hot_patched(),
                "message": f"当前 yt-dlp ({before_ver}) 已是最新版本",
            }

        if not wheel_url or not expected_sha256:
            raise RuntimeError("未在 PyPI 找到带 SHA256 校验的 yt-dlp 纯 Python Wheel 包")

        if not wheel_url.startswith(_ALLOWED_WHEEL_PREFIXES):
            raise RuntimeError(f"拒绝从非官方 PyPI 域名下载 Wheel 包: {wheel_url}")

        async with build_safe_async_client(timeout=45.0) as client:
            wresp = await client.get(wheel_url)
            wresp.raise_for_status()
            wheel_bytes = wresp.content

        actual_sha256 = hashlib.sha256(wheel_bytes).hexdigest()
        if actual_sha256.lower() != str(expected_sha256).lower():
            raise RuntimeError(
                f"yt-dlp Wheel SHA256 校验失败: expected={expected_sha256}, actual={actual_sha256}"
            )

        plugins_dir = get_hot_plugins_dir()
        staging_dir = tempfile.mkdtemp(prefix="ytdlp_stage_", dir=str(plugins_dir))
        try:
            with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as zf:
                for member in zf.infolist():
                    # Guard against zip-slip path traversal
                    norm_name = os.path.normpath(member.filename)
                    if norm_name.startswith("..") or os.path.isabs(norm_name):
                        continue
                    if (
                        norm_name == "yt_dlp"
                        or norm_name.startswith(f"yt_dlp{os.sep}")
                        or norm_name.startswith("yt_dlp/")
                    ):
                        zf.extract(member, staging_dir)

            extracted_pkg = os.path.join(staging_dir, "yt_dlp")
            if not os.path.isdir(extracted_pkg):
                raise RuntimeError("Wheel 解压后未找到 yt_dlp 目录")

            target_pkg = plugins_dir / "yt_dlp"
            backup_pkg = plugins_dir / "yt_dlp_old"
            if backup_pkg.exists():
                shutil.rmtree(backup_pkg, ignore_errors=True)
            if target_pkg.exists():
                os.replace(target_pkg, backup_pkg)
            os.replace(extracted_pkg, target_pkg)
            if backup_pkg.exists():
                shutil.rmtree(backup_pkg, ignore_errors=True)
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

        after_ver = _reload_ytdlp_modules()
        return {
            "updated": True,
            "previous_version": before_ver,
            "current_version": after_ver,
            "latest_version": latest_ver,
            "hot_patched": True,
            "plugins_dir": str(plugins_dir),
            "message": f"解析内核已在线热更新至 yt-dlp {after_ver}",
        }


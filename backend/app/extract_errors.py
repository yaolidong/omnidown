"""Classify extract failures into a user-facing message and hint."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

_URL = re.compile(r"https?://[^\s]+")

_XHS_GONE = ("404", "not found", "未解析到", "页面没有笔记", "笔记不存在", "链接已失效")
_XHS_LOGIN = ("登录", "login", "验证")
_XHS_TOKEN = ("分享参数",)
_KS_SLIDER = ("滑块", "captcha", "verify", "触发了验证")
_KS_TIMEOUT = ("timeout", "timed out", "超时")
_RUNTIME = ("javascript runtime", "js runtime", "脚本运行环境")


class ClassifiedExtractError(RuntimeError):
    def __init__(self, message: str, resolved_url: str = ""):
        super().__init__(message)
        self.resolved_url = resolved_url


def redact_error(message: str) -> str:
    def _strip(match: re.Match[str]) -> str:
        parts = urlsplit(match.group(0))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))

    return _URL.sub(_strip, message or "")


def _has_any(text: str, needles: tuple[str, ...]) -> bool:
    low = text.lower()
    return any(needle.lower() in low for needle in needles)


_SPECIFIC = ("小红书笔记", "小红书需要", "小红书链接缺少", "快手触发", "快手解析超时", "缺少脚本")


def _is_specific(platform: str, message: str) -> bool:
    error, _hint = classify_extract_error(platform, message)
    return error.startswith(_SPECIFIC)


def prefer_extract_failure(platform: str, later: str, earlier: str) -> str:
    """Prefer a specific failure. A later specific failure wins over an earlier one."""
    if later and _is_specific(platform, later):
        return later
    if earlier and _is_specific(platform, earlier):
        return earlier
    return later or earlier


def classify_extract_error(
    platform: str,
    message: str,
    resolved_url: str = "",
) -> tuple[str, str]:
    text = redact_error(message)
    if platform == "xiaohongshu":
        if _has_any(text, _XHS_GONE):
            return (
                "小红书笔记不存在或链接已失效",
                "请换一条仍能打开的笔记链接后重试。",
            )
        if _has_any(text, _XHS_LOGIN):
            return (
                "小红书需要登录或验证后才能解析",
                "请先登录或完成验证，再重新解析。",
            )
        if _has_any(text, _XHS_TOKEN) or (resolved_url and "xsec_token=" not in resolved_url):
            return (
                "小红书链接缺少完整分享参数",
                "请重新复制带完整参数的分享链接后再试。",
            )
        return (
            f"小红书解析失败：{text}" if text else "小红书解析失败",
            "请确认链接仍可打开后重试。",
        )
    if platform == "kuaishou":
        if _has_any(text, _KS_SLIDER):
            return (
                "快手触发了验证，暂时无法解析",
                "请完成页面验证后重试。",
            )
        if _has_any(text, _KS_TIMEOUT):
            return ("快手解析超时", "请稍后重试。")
        return (
            f"快手解析失败：{text}" if text else "快手解析失败",
            "请确认作品仍可打开后重试。",
        )
    if _has_any(text, _RUNTIME):
        return (
            "缺少脚本运行环境，需要 Deno 或 Node 22 及以上",
            "请在服务端安装 Deno，或 Node 22 及以上。",
        )
    return text, ""

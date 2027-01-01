"""Classify extract failures into a user-facing message and hint."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

_URL = re.compile(r"(?:https?|socks5h?)://[^\s'\"<>]+", re.IGNORECASE)
_HTTP_404_RE = re.compile(
    r"(?:http(?:/\d(?:\.\d)?)?\s*|status(?:\s+code)?[:\s]+|error\s+)\b404\b|\b404\s+not\s+found\b",
    re.IGNORECASE,
)

_XHS_GONE = ("note not found", "笔记不存在", "笔记已删除", "链接已失效")
_XHS_LOGIN = ("登录", "login", "验证", "captcha", "http 401", "http 403")
_XHS_EMPTY = ("页面没有笔记", "未解析到", "未找到笔记内容")
XHS_PROFILE = "这是小红书用户主页"
_XHS_UNKNOWN = "小红书页面中未找到笔记内容"
_XHS_TOKEN = ("分享参数",)
_DY_GONE = ("not found", "不存在", "已删除", "失效")
_DY_SLIDER = ("滑块", "captcha", "触发了验证", "验证码")
_DY_LOGIN = ("登录", "login", "fresh cookies", "cookie")
_KS_GONE = ("not found", "不存在", "已删除", "失效")
_KS_SLIDER = ("滑块", "captcha", "触发了验证")
_KS_TIMEOUT = ("timeout", "timed out", "超时")
_RUNTIME = ("javascript runtime", "js runtime", "脚本运行环境")

_XHS_HOSTS = ("xiaohongshu.com", "xhslink.com", "xhslink.cn", "rednote.com")
_NOTE_PATHS = ("/explore/", "/discovery/item/", "/item/")


class ClassifiedExtractError(RuntimeError):
    def __init__(self, message: str, resolved_url: str = ""):
        super().__init__(message)
        self.resolved_url = resolved_url


def redact_error(message: str) -> str:
    def _strip(match: re.Match[str]) -> str:
        raw = match.group(0)
        trailing = ""
        while raw:
            last = raw[-1]
            if last in "),.;":
                trailing = last + trailing
                raw = raw[:-1]
            elif last == "]" and raw.count("[") < raw.count("]"):
                # Strip only unmatched closing brackets, preserving IPv6 literals like "[::1]".
                trailing = last + trailing
                raw = raw[:-1]
            else:
                break
        try:
            parts = urlsplit(raw)
            host = parts.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            try:
                port = parts.port
            except ValueError:
                port = None
            if host:
                netloc = f"{host}:{port}" if port is not None else host
            else:
                netloc = parts.netloc.rsplit("@", 1)[-1]
            return urlunsplit((parts.scheme, netloc, parts.path, "", "")) + trailing
        except ValueError:
            cleaned = re.sub(r"://[^/\s]+@", "://", raw).split("?", 1)[0].split("#", 1)[0]
            return cleaned + trailing

    return _URL.sub(_strip, message or "")


def _has_http_404(text: str) -> bool:
    return bool(_HTTP_404_RE.search(text or ""))


def _has_any(text: str, needles: tuple[str, ...]) -> bool:
    low = text.lower()
    return any(needle.lower() in low for needle in needles)


def _already_classified(text: str) -> bool:
    return text.startswith(
        (
            "抖音作品",
            "抖音触发",
            "抖音需要",
            "抖音解析超时",
            "抖音解析失败",
            "小红书笔记",
            "小红书需要",
            "小红书链接缺少",
            "小红书解析失败",
            "快手作品",
            "快手触发",
            "快手解析超时",
            "快手解析失败",
            "微信视频号",
            "该公众号文章仅内嵌了微信视频号",
            "微信公众号触发了环境验证",
            "微信公众号文章已被删除",
            "缺少脚本",
        )
    )


def _note_page_missing_token(resolved_url: str) -> bool:
    if not resolved_url or "xsec_token=" in resolved_url:
        return False
    parts = urlsplit(resolved_url)
    host = (parts.hostname or "").lower()
    if not any(host == item or host.endswith("." + item) for item in _XHS_HOSTS):
        return False
    path = parts.path or ""
    return any(marker in path for marker in _NOTE_PATHS)


_SPECIFIC = (
    XHS_PROFILE,
    "小红书返回了错误页",
    _XHS_UNKNOWN,
    "抖音作品",
    "抖音触发",
    "抖音需要",
    "抖音解析超时",
    "小红书笔记",
    "小红书需要",
    "小红书链接缺少",
    "快手作品",
    "快手触发",
    "快手解析超时",
    "微信视频号",
    "该公众号文章仅内嵌了微信视频号",
    "微信公众号触发了环境验证",
    "微信公众号文章已被删除",
    "缺少脚本",
)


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
    if _already_classified(text):
        # The body is already the user-facing sentence. Recover the matching hint
        # without wrapping the sentence a second time.
        if text.startswith("抖音作品"):
            return text, "请确认抖音作品链接仍可打开后重试。"
        if text.startswith("抖音触发"):
            return text, "请先在内置网页登录或通过浏览器扩展导入抖音凭证后重试。"
        if text.startswith("抖音需要"):
            return text, "请登录抖音账号或导入抖音凭证后再试。"
        if text.startswith("抖音解析超时"):
            return text, "请稍后重试。"
        if text.startswith("抖音解析失败"):
            return text, "请确认链接仍可打开后重试。"
        if text.startswith("小红书笔记"):
            return text, "请换一条仍能打开的笔记链接后重试。"
        if text.startswith("小红书需要"):
            return text, "请先登录或完成验证，再重新解析。"
        if text.startswith("小红书链接缺少"):
            return text, "请重新复制带完整参数的分享链接后再试。"
        if text.startswith("小红书解析失败"):
            return text, "请确认链接仍可打开后重试。"
        if text.startswith("快手作品"):
            return text, "请确认作品仍可打开后重试。"
        if text.startswith("快手触发"):
            return text, "请完成页面验证后重试。"
        if text.startswith("快手解析超时"):
            return text, "请稍后重试。"
        if text.startswith("快手解析失败"):
            return text, "请确认作品仍可打开后重试。"
        if text.startswith(("微信视频号", "该公众号文章仅内嵌了微信视频号")):
            return text, "微信视频号没有公开可匿名解析的网页视频流，当前支持公众号文章内嵌原生视频、腾讯视频、音频及高清图文。"
        if text.startswith("微信公众号触发了环境验证"):
            return text, "请在浏览器打开该公众号文章完成验证后导入微信 Cookie，或稍后重试。"
        if text.startswith("微信公众号文章已被删除"):
            return text, "请确认原公众号文章仍可正常打开。"
        if text.startswith("缺少脚本"):
            return text, "请在服务端安装 Deno，或 Node 22 及以上。"
    if platform == "douyin":
        if _has_http_404(text) or _has_any(text, _DY_GONE):
            return (
                "抖音作品不存在或链接已失效",
                "请确认抖音作品链接仍可打开后重试。",
            )
        if _has_any(text, _KS_TIMEOUT):
            return (
                "抖音解析超时",
                "请稍后重试。",
            )
        if _has_any(text, _DY_SLIDER):
            return (
                "抖音触发了验证，暂时无法解析",
                "请先在内置网页登录或通过浏览器扩展导入抖音凭证后重试。",
            )
        if _has_any(text, _DY_LOGIN):
            return (
                "抖音需要登录后才能解析",
                "请登录抖音账号或导入抖音凭证后再试。",
            )
        return (
            f"抖音解析失败：{text}" if text else "抖音解析失败",
            "请确认链接仍可打开后重试。",
        )
    if platform == "xiaohongshu":
        if text == "小红书返回了错误页":
            return text, "请确认原笔记能打开，再从小红书 App 复制完整的分享链接。"
        if text == XHS_PROFILE:
            return text, "请打开要下载的具体笔记，点击分享后复制链接。"
        if _has_http_404(text) or _has_any(text, _XHS_GONE):
            return (
                "小红书笔记不存在或链接已失效",
                "请换一条仍能打开的笔记链接后重试。",
            )
        if _has_any(text, _XHS_LOGIN):
            return (
                "小红书需要登录或验证后才能解析",
                "请先登录或完成验证，再重新解析。",
            )
        if _has_any(text, _XHS_TOKEN) or _note_page_missing_token(resolved_url):
            return (
                "小红书链接缺少完整分享参数",
                "请重新复制带完整参数的分享链接后再试。",
            )
        if _has_any(text, _XHS_EMPTY):
            return _XHS_UNKNOWN, "请确认原笔记可打开，必要时登录小红书后重试。"
        if _has_any(text, _KS_TIMEOUT):
            return (
                f"小红书解析超时：{text}" if text else "小红书解析超时",
                "请稍后重试。",
            )
        return (
            f"小红书解析失败：{text}" if text else "小红书解析失败",
            "请确认链接仍可打开后重试。",
        )
    if platform == "kuaishou":
        if _has_http_404(text) or _has_any(text, _KS_GONE):
            return (
                "快手作品不存在或链接已失效",
                "请确认作品仍可打开后重试。",
            )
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
    if platform == "weixin":
        if _has_any(text, ("视频号", "channels.weixin", "finder.video")):
            return (
                "微信视频号受微信端到端加密流保护，无法通过公开链接匿名下载",
                "微信视频号没有公开可匿名解析的网页视频流，当前支持公众号文章内嵌原生视频、腾讯视频、音频及高清图文。",
            )
        if _has_any(text, ("环境异常", "验证", "captcha")):
            return (
                "微信公众号触发了环境验证，暂时无法解析",
                "请在浏览器打开该公众号文章完成验证后导入微信 Cookie，或稍后重试。",
            )
        if _has_http_404(text) or _has_any(text, ("已删除", "违规", "无法查看")):
            return (
                "微信公众号文章已被删除或无法查看",
                "请确认原公众号文章仍可正常打开。",
            )
        return (
            f"微信公众号解析失败：{text}" if text else "微信公众号解析失败",
            "支持 mp.weixin.qq.com 公众号文章原生视频、腾讯视频、音频与高清图文；微信视频号卡片暂不支持匿名直下。",
        )
    if _has_any(text, _RUNTIME):
        return (
            "缺少脚本运行环境，需要 Deno 或 Node 22 及以上",
            "请在服务端安装 Deno，或 Node 22 及以上。",
        )
    return text, ""

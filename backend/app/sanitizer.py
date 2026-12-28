from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urlparse

from app.models import PlatformType

_URL_RE = re.compile(r"https?://[^\s<>\"'，。！？；）》】]+", re.IGNORECASE)
_TRAILING_PUNCT = ".,;!?)】》'\"]。"

PLATFORM_LABELS: dict[PlatformType, str] = {
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "kuaishou": "快手",
    "weibo": "微博",
    "twitter_x": "X / Twitter",
    "universal": "通用站点",
}


def extract_urls_from_text(text: str) -> list[str]:
    """Extract clean, deduplicated HTTP(S) URLs from messy share text or batch input."""
    if not text:
        return []
    seen: set[str] = set()
    urls: list[str] = []
    for match in _URL_RE.findall(text):
        cleaned = match.strip().rstrip(_TRAILING_PUNCT)
        # Handle occasional balanced parentheses stripped or trailing full-width punctuation
        while cleaned and cleaned[-1] in _TRAILING_PUNCT:
            cleaned = cleaned[:-1]
        if not cleaned.lower().startswith(("http://", "https://")):
            continue
        parsed = urlparse(cleaned)
        if not parsed.netloc:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)
    return urls


def detect_platform(url: str) -> PlatformType:
    """Identify the target platform from a URL hostname."""
    host = (urlparse(url).hostname or "").lower()
    if any(host == d or host.endswith(f".{d}") for d in ("douyin.com", "iesdouyin.com")):
        return "douyin"
    if any(
        host == d or host.endswith(f".{d}")
        for d in ("xiaohongshu.com", "xhslink.com", "xhslink.cn", "rednote.com")
    ):
        return "xiaohongshu"
    if any(
        host == d or host.endswith(f".{d}")
        for d in ("kuaishou.com", "chenzhongtech.com", "gifshow.com")
    ):
        return "kuaishou"
    if any(
        host == d or host.endswith(f".{d}")
        for d in ("weibo.com", "weibo.cn")
    ):
        return "weibo"
    if any(
        host == d or host.endswith(f".{d}")
        for d in ("x.com", "twitter.com", "t.co", "vxtwitter.com", "fxtwitter.com", "fixvx.com")
    ):
        return "twitter_x"
    return "universal"


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


import threading
import time
from typing import Any

import httpx

_DNS_CACHE_LOCK = threading.Lock()
_DNS_OK_CACHE: dict[tuple[str, int], float] = {}
_DNS_CACHE_TTL = 120.0


def validate_public_url(url: str, *, resolve_dns: bool = True) -> str:
    """SSRF guard: allow only public HTTP/HTTPS URLs."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise ValueError("URL is missing a hostname")

    host_lower = host.lower().strip("[]")
    if (
        host_lower in ("localhost", "localhost.localdomain")
        or host_lower.endswith((".local", ".internal", ".localhost"))
    ):
        raise ValueError("Localhost or internal URLs are not permitted")

    # Literal IP check (skip cleanly if host_lower is a domain name)
    literal_ip = None
    try:
        literal_ip = ipaddress.ip_address(host_lower)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_forbidden_ip(host_lower):
            raise ValueError(f"Private or reserved IP is not permitted: {host_lower}")
        return url

    if resolve_dns:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        cache_key = (host_lower, port)
        now = time.monotonic()
        with _DNS_CACHE_LOCK:
            exp = _DNS_OK_CACHE.get(cache_key)
            if exp is not None and now < exp:
                return url

        try:
            infos = socket.getaddrinfo(host_lower, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"Unable to resolve host: {host_lower}") from exc
        if not infos:
            raise ValueError(f"Host resolved to no addresses: {host_lower}")
        for info in infos:
            sockaddr = info[4]
            if sockaddr and _is_forbidden_ip(sockaddr[0]):
                raise ValueError(f"Host resolves to private/reserved IP: {sockaddr[0]}")

        with _DNS_CACHE_LOCK:
            if len(_DNS_OK_CACHE) > 2048:
                _DNS_OK_CACHE.clear()
            _DNS_OK_CACHE[cache_key] = now + _DNS_CACHE_TTL
    return url


async def _ssrf_request_event_hook(request: httpx.Request) -> None:
    """Validate every outbound httpx request AND every 30x redirect target before connecting."""
    validate_public_url(str(request.url))


def build_safe_async_client(**kwargs: Any) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient with redirect-hop SSRF protection pre-installed."""
    hooks = dict(kwargs.pop("event_hooks", None) or {})
    req_hooks = list(hooks.get("request") or [])
    req_hooks.insert(0, _ssrf_request_event_hook)
    hooks["request"] = req_hooks
    kwargs.setdefault("follow_redirects", True)
    return httpx.AsyncClient(event_hooks=hooks, **kwargs)



def sanitize_filename(name: str, max_len: int = 80) -> str:
    """Return a cross-platform filesystem-safe basename."""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip(" ._")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return "omnidown_media"
    return cleaned[:max_len].strip(" ._") or "omnidown_media"


def apply_naming_template(
    template: str,
    *,
    platform: str = "通用站点",
    author: str = "Unknown",
    title: str = "omnidown_media",
    quality: str = "HD",
    date: str | None = None,
    ext: str = "mp4",
    allow_subdirs: bool = False,
) -> str:
    """Format a Downie-style filename/path template safely without path traversal."""
    from datetime import datetime, timezone

    tpl = (template or "{author}_{title}").strip()
    if not tpl:
        tpl = "{author}_{title}"
    date_val = (date or datetime.now(timezone.utc).strftime("%Y-%m-%d")).strip()
    tokens = {
        "{platform}": sanitize_filename(platform, 24),
        "{author}": sanitize_filename(author, 32),
        "{title}": sanitize_filename(title, 56),
        "{quality}": sanitize_filename(quality, 16),
        "{date}": sanitize_filename(date_val, 16),
    }
    rendered = tpl
    for k, v in tokens.items():
        rendered = rendered.replace(k, v)

    clean_ext = re.sub(r"[^a-zA-Z0-9]+", "", ext or "mp4").lower() or "mp4"

    if allow_subdirs:
        raw_parts = re.split(r"[\\/]+", rendered)
        safe_parts = [
            sanitize_filename(p, 80)
            for p in raw_parts
            if p.strip() and p.strip() not in (".", "..")
        ]
        if not safe_parts:
            safe_parts = ["omnidown_media"]
        return "/".join(safe_parts) + f".{clean_ext}"

    return f"{sanitize_filename(rendered, 96)}.{clean_ext}"


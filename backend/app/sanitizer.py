from __future__ import annotations

import html as html_lib
import ipaddress
import os
import re
import socket
from urllib.parse import unquote, urlparse

from app.models import PlatformType

_URL_RE = re.compile(r"https?://[^\s<>\"'，。！？；）》】]+", re.IGNORECASE)
_TRAILING_PUNCT = ".,;!?)】》'\"]。"
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")

PLATFORM_LABELS: dict[PlatformType, str] = {
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "kuaishou": "快手",
    "weibo": "微博",
    "twitter_x": "X / Twitter",
    "bilibili": "哔哩哔哩",
    "youtube": "YouTube",
    "weixin": "微信 / 公众号",
    "universal": "通用站点",
}


def is_xhs_profile(url: str) -> bool:
    """A creator homepage can contain previews, but nested posts are individual works."""
    parts = urlparse(url)
    host = (parts.hostname or "").lower()
    return (
        any(host == d or host.endswith("." + d) for d in ("xiaohongshu.com", "rednote.com"))
        and re.fullmatch(r"/user/profile/[^/]+/?", parts.path) is not None
        and not re.search(r"(?:^|&)(?:note_id|noteId)=[^&]+", parts.query)
    )


def extract_urls_from_text(text: str) -> list[str]:
    """Extract clean, deduplicated HTTP(S) URLs from messy share text or batch input."""
    if not text:
        return []
    sanitized_text = _ZERO_WIDTH_RE.sub("", text)
    seen: set[str] = set()
    urls: list[str] = []
    for match in _URL_RE.findall(sanitized_text):
        cleaned = match.strip().rstrip(_TRAILING_PUNCT)
        # Handle occasional balanced parentheses stripped or trailing full-width punctuation
        while cleaned and cleaned[-1] in _TRAILING_PUNCT:
            cleaned = cleaned[:-1]
        if "&amp;" in cleaned:
            cleaned = html_lib.unescape(cleaned)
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
    if any(host == d or host.endswith(f".{d}") for d in ("bilibili.com", "b23.tv")):
        return "bilibili"
    if any(host == d or host.endswith(f".{d}") for d in ("youtube.com", "youtu.be")):
        return "youtube"
    if any(
        host == d or host.endswith(f".{d}")
        for d in ("mp.weixin.qq.com", "channels.weixin.qq.com", "finder.video.qq.com", "weixin.qq.com")
    ):
        return "weixin"
    return "universal"


_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
_ALLOWED_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")
_INTERNAL_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".lan", ".home", ".arpa")
_NUMERIC_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]+|\d+)$", re.IGNORECASE)


def is_fake_ip_allowed() -> bool:
    """Return True when Fake-IP (198.18.0.0/15) DNS answers from local TUN proxies are permitted."""
    return os.environ.get("OMNIDOWN_ALLOW_FAKE_IP", "").strip().lower() in ("1", "true", "yes")


def _validate_proxy_url(raw: str) -> str | None:
    val = (raw or "").strip()
    if not val or "\r" in val or "\n" in val:
        return None
    parsed = urlparse(val)
    if parsed.scheme.lower() not in _ALLOWED_PROXY_SCHEMES or not parsed.hostname:
        return None
    try:
        _ = parsed.port
    except ValueError:
        return None
    return val


def get_explicit_proxy() -> str | None:
    """Return validated explicit OMNIDOWN_HTTP_PROXY override, or None."""
    return _validate_proxy_url(os.environ.get("OMNIDOWN_HTTP_PROXY", ""))


def get_outbound_proxy() -> str | None:
    """Return configured outbound proxy URL (OMNIDOWN_HTTP_PROXY > standard env), or None."""
    for key in (
        "OMNIDOWN_HTTP_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        valid = _validate_proxy_url(os.environ.get(key, ""))
        if valid:
            return valid
    return None


def is_socks_proxy() -> bool:
    """Return True when the active outbound proxy uses SOCKS5 (which FFmpeg/FFprobe/aria2c cannot speak directly)."""
    proxy = get_outbound_proxy()
    if not proxy:
        return False
    return urlparse(proxy).scheme.lower() in ("socks5", "socks5h")


def playwright_proxy_config() -> dict[str, str] | None:
    """Build Playwright chromium.launch(proxy=...) dict without embedding creds in server."""
    proxy = get_outbound_proxy()
    if not proxy:
        return None
    parsed = urlparse(proxy)
    scheme = parsed.scheme.lower()
    if scheme == "socks5h":
        scheme = "socks5"
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port_part = f":{parsed.port}" if parsed.port else ""
    cfg: dict[str, str] = {"server": f"{scheme}://{host}{port_part}"}
    if parsed.username:
        cfg["username"] = unquote(parsed.username)
    if parsed.password:
        cfg["password"] = unquote(parsed.password)
    return cfg


def subprocess_proxy_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Return subprocess environment propagating HTTP(S) outbound proxy to lowercase vars for FFmpeg/FFprobe/aria2c."""
    env = dict(os.environ if base is None else base)
    proxy = get_outbound_proxy()
    if proxy:
        parsed = urlparse(proxy)
        if parsed.scheme.lower() in ("http", "https") and parsed.hostname:
            env["http_proxy"] = proxy
            env["https_proxy"] = proxy
            env["HTTP_PROXY"] = proxy
            env["HTTPS_PROXY"] = proxy
    return env


def _is_forbidden_ip(ip_str: str, *, allow_fake_ip: bool = False) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_forbidden_ip(str(ip.ipv4_mapped), allow_fake_ip=allow_fake_ip)
        if ip.sixtofour is not None and _is_forbidden_ip(str(ip.sixtofour), allow_fake_ip=False):
            return True
        if ip.teredo is not None:
            server_ip, client_ip = ip.teredo
            if _is_forbidden_ip(str(server_ip), allow_fake_ip=False) or _is_forbidden_ip(
                str(client_ip), allow_fake_ip=False
            ):
                return True
        if ip in _NAT64_NET:
            embedded_v4 = ipaddress.IPv4Address(ip.packed[-4:])
            if _is_forbidden_ip(str(embedded_v4), allow_fake_ip=False):
                return True
    if allow_fake_ip and isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_NET:
        return False
    return (
        not ip.is_global
        or ip.is_private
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
_DNS_OK_CACHE: dict[tuple[str, int, bool, bool], float] = {}
_DNS_CACHE_TTL = 120.0


def _is_non_canonical_ip_literal(host_lower: str) -> bool:
    """Detect octal, hex, decimal-int, and shorthand IPv4 literals (e.g. 0177.0.0.1, 198.18.1, 0xc6120001)."""
    if not host_lower:
        return False
    labels = host_lower.split(".")
    if labels and all(_NUMERIC_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return True
    try:
        socket.inet_aton(host_lower)
        return True
    except OSError:
        return False


_UNICODE_DOTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})


def validate_public_url(url: str, *, resolve_dns: bool = True) -> str:
    """SSRF guard: allow only public HTTP/HTTPS URLs."""
    scheme_sep = (url or "").find("://")
    if scheme_sep > 0:
        rest = url[scheme_sep + 3 :]
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
        if "\\" in authority:
            raise ValueError("Backslash in URL authority is not permitted")

    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise ValueError("URL is missing a hostname")

    raw_host = host.strip("[]")
    if not raw_host or "%" in raw_host or "\\" in raw_host:
        raise ValueError("URL is missing a valid hostname")

    # Canonical IPv6 literal check before IDNA normalization (colons are invalid in IDNA).
    if ":" in raw_host:
        try:
            ipaddress.IPv6Address(raw_host)
        except ValueError as exc:
            raise ValueError("Invalid IPv6 literal in URL") from exc
        if _is_forbidden_ip(raw_host, allow_fake_ip=False):
            raise ValueError(f"Private or reserved IP is not permitted: {raw_host}")
        return url

    # Normalize fullwidth/ideographic Unicode dots and apply IDNA BEFORE literal/internal checks.
    normalized = raw_host.translate(_UNICODE_DOTS)
    try:
        host_lower = normalized.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise ValueError("Invalid internationalized hostname") from exc
    if not host_lower:
        raise ValueError("URL is missing a valid hostname")

    # Canonical IPv4 literal check (always strict: never allow literal private/reserved/Fake-IP addresses)
    literal_ip = None
    try:
        literal_ip = ipaddress.ip_address(host_lower)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_forbidden_ip(host_lower, allow_fake_ip=False):
            raise ValueError(f"Private or reserved IP is not permitted: {host_lower}")
        return url

    # Reject non-canonical IPv4 literals (octal, hex, shorthand, decimal integer) BEFORE DNS/proxy fallback
    if _is_non_canonical_ip_literal(host_lower):
        raise ValueError("Non-canonical IP literal is not permitted")

    # Reject single-label hostnames (e.g. localhost, redis, metadata) and internal/reserved suffixes
    if "." not in host_lower or "" in host_lower.split("."):
        raise ValueError("Localhost or single-label hostnames are not permitted")
    if (
        host_lower in ("localhost", "localhost.localdomain")
        or host_lower.endswith(_INTERNAL_HOST_SUFFIXES)
    ):
        raise ValueError("Localhost or internal URLs are not permitted")

    if resolve_dns:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        has_proxy = bool(get_outbound_proxy())
        allow_fake = is_fake_ip_allowed() or has_proxy
        cache_key = (host_lower, port, allow_fake, has_proxy)
        now = time.monotonic()
        with _DNS_CACHE_LOCK:
            exp = _DNS_OK_CACHE.get(cache_key)
            if exp is not None and now < exp:
                return url

        try:
            infos = socket.getaddrinfo(host_lower, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            if has_proxy:
                return url
            raise ValueError(f"Unable to resolve host: {host_lower}") from exc
        if not infos:
            if has_proxy:
                return url
            raise ValueError(f"Host resolved to no addresses: {host_lower}")
        for info in infos:
            sockaddr = info[4]
            if sockaddr and _is_forbidden_ip(sockaddr[0], allow_fake_ip=allow_fake):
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
    """Create an httpx.AsyncClient with redirect-hop SSRF protection and explicit proxy override."""
    hooks = dict(kwargs.pop("event_hooks", None) or {})
    req_hooks = list(hooks.get("request") or [])
    req_hooks.insert(0, _ssrf_request_event_hook)
    hooks["request"] = req_hooks
    kwargs.setdefault("follow_redirects", True)
    if "transport" not in kwargs and "mounts" not in kwargs and "proxy" not in kwargs:
        explicit_proxy = get_explicit_proxy()
        if explicit_proxy:
            kwargs["proxy"] = explicit_proxy
    return httpx.AsyncClient(event_hooks=hooks, **kwargs)


async def safe_session_get(
    session: Any,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    allowed_cookie_domains: tuple[str, ...] = (),
    validator: Any = None,
    timeout: float = 15,
    max_redirects: int = 6,
) -> Any:
    """Perform a curl_cffi GET with hop-by-hop SSRF validation and cross-domain Cookie stripping."""
    from urllib.parse import urljoin

    check_url = validator or validate_public_url
    current = url
    prev_scheme = (urlparse(current).scheme or "").lower()
    base_headers = dict(headers or {})
    for _ in range(max_redirects + 1):
        check_url(current)
        parsed = urlparse(current)
        scheme = (parsed.scheme or "").lower()
        if prev_scheme == "https" and scheme != "https":
            raise ValueError("HTTPS downgrade redirect is not permitted")
        prev_scheme = scheme
        host = (parsed.hostname or "").lower().rstrip(".")
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Invalid port in URL") from exc
        req_headers = dict(base_headers)
        if allowed_cookie_domains:
            cookie_allowed = (
                scheme == "https"
                and port in (None, 443)
                and any(host == d or host.endswith(f".{d}") for d in allowed_cookie_domains)
            )
            if not cookie_allowed:
                for k in list(req_headers.keys()):
                    if k.lower() == "cookie":
                        req_headers.pop(k, None)
        resp = await session.get(
            current,
            headers=req_headers,
            allow_redirects=False,
            timeout=timeout,
        )
        status = getattr(resp, "status_code", 200)
        resp_headers = getattr(resp, "headers", None) or {}
        loc = None
        if hasattr(resp_headers, "get"):
            loc = resp_headers.get("location") or resp_headers.get("Location")
        if status in (301, 302, 303, 307, 308) and loc:
            next_url = urljoin(current, str(loc).strip())
            check_url(next_url)
            next_scheme = (urlparse(next_url).scheme or "").lower()
            if prev_scheme == "https" and next_scheme != "https":
                raise ValueError("HTTPS downgrade redirect is not permitted")
            current = next_url
            continue
        resp_url = str(getattr(resp, "url", "") or current)
        if resp_url.startswith(("http://", "https://")):
            check_url(resp_url)
        return resp
    raise RuntimeError("重定向次数过多")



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


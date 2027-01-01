from __future__ import annotations

import collections
import hmac
import ipaddress
import logging
import os
import re
import secrets
import threading
from urllib.parse import parse_qsl, urlsplit
import time

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

def _strip_access_query(record: logging.LogRecord) -> bool:
    # Uvicorn supplies (client, method, raw request target, protocol, status).
    args = record.args
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
        record.args = (*args[:2], args[2].partition("?")[0], *args[3:])
    return True


logging.getLogger("uvicorn.access").addFilter(_strip_access_query)

_RATE_LOCK = threading.Lock()
_IP_BUCKETS: dict[str, collections.deque[float]] = {}

_EXEMPT_API_PATHS = {
    "/api/v1/health",
}
_HOST_SENSITIVE_PATHS = {
    "/api/v1/settings/browser-cookies/import",
    "/api/v1/system/update-ytdlp",
}
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}
ALLOWED_ORIGIN_REGEX = (
    r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$"
    r"|^(chrome|moz|safari-web)-extension://[a-zA-Z0-9_-]+$"
)
_ALLOWED_ORIGIN_RE = re.compile(ALLOWED_ORIGIN_REGEX, re.IGNORECASE)
_MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})
_NAVIGATE_DOWNLOAD_PATHS = frozenset(
    {
        "/api/v1/stream",
        "/api/v1/audio",
        "/api/v1/gif",
        "/api/v1/zip",
        "/api/v1/subtitle",
        "/api/v1/danmaku",
    }
)


def _extract_host_hostname(raw_host: str) -> str:
    """Extract normalized lowercase hostname from a Host header (stripping port, IPv6 brackets, trailing dot)."""
    host = (raw_host or "").strip()
    if not host:
        return ""
    try:
        parts = urlsplit(f"http://{host}")
        if parts.username or parts.password or parts.path or parts.query or parts.fragment:
            return ""
        _ = parts.port
        return (parts.hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""


def get_allowed_cors_origins() -> list[str]:
    raw = os.environ.get("OMNIDOWN_CORS_ORIGINS", "")
    extras: list[str] = []
    for part in raw.split(","):
        norm = part.strip().lower().rstrip("/")
        if not norm or norm == "*" or norm == "null":
            continue
        extras.append(norm)
    base = ["http://localhost:8080", "http://127.0.0.1:8080"]
    out: list[str] = []
    for origin in base + extras:
        if origin not in out:
            out.append(origin)
    return out


def _get_explicit_allowed_hosts() -> set[str]:
    """Return hostnames explicitly configured via OMNIDOWN_ALLOWED_HOSTS."""
    allowed: set[str] = set()
    raw = os.environ.get("OMNIDOWN_ALLOWED_HOSTS", "")
    for part in raw.split(","):
        entry = part.strip()
        if not entry or entry == "*":
            continue
        if "://" in entry:
            try:
                h = (urlsplit(entry).hostname or "").strip().lower().rstrip(".")
            except ValueError:
                h = ""
        else:
            h = _extract_host_hostname(entry)
        if h:
            allowed.add(h)
    return allowed


def get_allowed_hosts() -> set[str]:
    """Return explicitly configured allowed Host hostnames from OMNIDOWN_ALLOWED_HOSTS and OMNIDOWN_CORS_ORIGINS."""
    allowed = _get_explicit_allowed_hosts()
    for origin in get_allowed_cors_origins():
        try:
            h = (urlsplit(origin).hostname or "").strip().lower().rstrip(".")
        except ValueError:
            h = ""
        if h:
            allowed.add(h)
    return allowed


def _normalize_client_ip(raw_ip: str) -> str:
    val = (raw_ip or "").strip().lower()
    if not val:
        return "unknown"
    try:
        ip = ipaddress.ip_address(val)
    except ValueError:
        return val
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ip)


_LOCAL_CLIENT_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)
_LOCAL_HOST_SUFFIXES = (".local", ".lan", ".home", ".home.arpa")


def _is_local_or_private_client(client_ip: str) -> bool:
    if client_ip in _LOOPBACK_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    return any(ip in net for net in _LOCAL_CLIENT_NETS)


def _is_asgi_testserver(request: Request, client_ip: str, hostname: str) -> bool:
    if hostname != "testserver":
        return False
    if client_ip == "testclient":
        return True
    # httpx.ASGITransport defaults to client=("127.0.0.1", 123) with base_url="http://testserver"
    return (
        client_ip == "127.0.0.1"
        and request.client is not None
        and request.client.port == 123
    )


def is_host_allowed(request: Request) -> bool:
    """DNS Rebinding & Host-header guard across loopback, Docker bridge, LAN, and explicit allowlists."""
    raw_host = (request.headers.get("host") or "").strip()
    if not raw_host:
        return True
    hostname = _extract_host_hostname(raw_host)
    if not hostname:
        return False

    client_ip = _client_ip(request).lower()
    if hostname in _LOOPBACK_HOSTS:
        return True
    if _is_asgi_testserver(request, client_ip, hostname):
        return True

    explicit_hosts = _get_explicit_allowed_hosts()
    if explicit_hosts:
        # Strict mode whenever the operator explicitly configures OMNIDOWN_ALLOWED_HOSTS.
        return hostname in get_allowed_hosts()

    # Valid literal IP addresses (e.g. LAN NAS 192.168.3.7) cannot be DNS-rebound.
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass

    if hostname.endswith(_LOCAL_HOST_SUFFIXES) or hostname in get_allowed_hosts():
        return True

    if _trust_proxy_headers() or get_configured_api_key():
        return True

    # Reject arbitrary external domain Host headers for loopback, Docker bridge (172.17.x.x),
    # and LAN/private clients when unauthenticated.
    if _is_local_or_private_client(client_ip):
        return False

    return True


def is_origin_allowed(request: Request) -> bool:
    """Reject cross-site requests from untrusted web pages while allowing same-origin, localhost, and extensions."""
    raw_origin = (request.headers.get("origin") or "").strip()
    if not raw_origin:
        return True
    if raw_origin.lower() == "null":
        return False
    origin = raw_origin.rstrip("/")
    origin_lower = origin.lower()
    if _ALLOWED_ORIGIN_RE.fullmatch(origin):
        return True
    if origin_lower in get_allowed_cors_origins():
        return True
    if not is_host_allowed(request):
        return False
    host = (request.headers.get("host") or "").strip()
    if host:
        scheme = (request.url.scheme or "http").lower()
        if _trust_proxy_headers():
            xfp = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
            if xfp in ("http", "https"):
                scheme = xfp
        host_lower = host.lower()
        if origin_lower == f"{scheme}://{host_lower}":
            return True
        # Support HTTPS-terminating reverse proxies (Nginx/Caddy/Synology) even with default OMNIDOWN_TRUST_PROXY=0
        if scheme == "http" and origin_lower == f"https://{host_lower}":
            return True
        if scheme == "http" and host_lower.endswith(":80") and origin_lower == f"http://{host_lower[:-3]}":
            return True
        if host_lower.endswith(":443") and origin_lower == f"https://{host_lower[:-4]}":
            return True
    return False
_HEAVY_API_PREFIXES = (
    "/api/v1/extract",
    "/api/v1/playlist/inspect",
    "/api/v1/uge/sniff",
    "/api/v1/jobs",
    "/api/v1/download-ticket",
    "/api/v1/system/diagnostics",
    "/api/v1/system/update-ytdlp",
)
_MAX_TRACKED_IPS = 4096


def get_configured_api_key() -> str:
    return os.environ.get("OMNIDOWN_API_KEY", "").strip()


def is_auth_required() -> bool:
    return bool(get_configured_api_key())


def _trust_proxy_headers() -> bool:
    return os.environ.get("OMNIDOWN_TRUST_PROXY", "").strip().lower() in ("1", "true", "yes")


def get_rate_limit_per_min() -> int:
    raw = os.environ.get("OMNIDOWN_RATE_LIMIT_PER_MIN", "120").strip()
    try:
        val = int(raw)
        return max(5, val)
    except ValueError:
        return 120


def reset_rate_limiter_for_tests() -> None:
    with _RATE_LOCK:
        _IP_BUCKETS.clear()


def _extract_client_key(request: Request) -> str:
    hdr = request.headers.get("x-omnidown-key", "").strip()
    if hdr:
        return hdr
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


_TICKETS: dict[str, tuple[float, str, tuple, bool]] = {}
_TICKET_LOCK = threading.Lock()
_TICKET_TTL = 90
_PLAYBACK_TICKET_TTL = 900
_NAS_INLINE_MEDIA_RE = re.compile(r"^/api/v1/nas/files/[a-f0-9]{16,32}(?:/cover)?$")
_FILE_PATH = re.compile(
    r"/api/v1/(?:stream|thumb|zip|audio|gif|subtitle|danmaku|events"
    r"|nas/files/[a-f0-9]{16,32}(?:/cover)?"
    r"|jobs/[a-f0-9]{16,32}/download"
    r"|clients/(?:browser-extension\.zip|android\.apk))"
)


def issue_ticket(path: str) -> dict:
    if len(path) > 8192 or not path.startswith("/api/v1/"):
        raise HTTPException(400, "仅允许本服务的下载地址")
    parts = urlsplit(path)
    query = tuple(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    if (parts.fragment or not _FILE_PATH.fullmatch(parts.path)
            or any(k in {"api_key", "ticket"} for k, _ in query)
            or len({k for k, _ in query}) != len(query)):
        raise HTTPException(400, "下载地址无效")
    # Inline <video>/<img> playback of a single NAS library file requires repeated Range GETs on the same URL.
    # Explicit ?download=true and all other endpoints remain strictly single-use.
    reusable_playback = bool(_NAS_INLINE_MEDIA_RE.fullmatch(parts.path) and not query)
    ttl = _PLAYBACK_TICKET_TTL if reusable_playback else _TICKET_TTL
    now = time.monotonic()
    ticket = secrets.token_urlsafe(32)
    with _TICKET_LOCK:
        while _TICKETS:
            oldest = next(iter(_TICKETS))
            if _TICKETS[oldest][0] > now and len(_TICKETS) < 4096:
                break
            del _TICKETS[oldest]
        _TICKETS[ticket] = (now + ttl, parts.path, query, reusable_playback)
    return {"ticket": ticket, "expires_in": ttl}


def _redeem_ticket(request: Request) -> bool:
    if request.method != "GET":
        return False
    ticket = request.query_params.get("ticket")
    if not ticket:
        return False
    query = tuple(sorted((k, v) for k, v in request.query_params.multi_items() if k != "ticket"))
    with _TICKET_LOCK:
        record = _TICKETS.get(ticket)
        if not record or record[0] <= time.monotonic() or record[1:3] != (request.url.path, query):
            return False
        if not record[3]:
            del _TICKETS[ticket]
        return True


def _client_ip(request: Request) -> str:
    direct_host = (request.client.host if request.client else None) or "unknown"
    if _trust_proxy_headers():
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            return _normalize_client_ip(xff.split(",")[0].strip() or direct_host)
    return _normalize_client_ip(direct_host)


def is_loopback_request(request: Request) -> bool:
    client_ip = _client_ip(request).lower()
    if client_ip not in _LOOPBACK_HOSTS:
        return False
    raw_host = (request.headers.get("host") or "").strip()
    if not raw_host:
        return True
    hostname = _extract_host_hostname(raw_host)
    if not hostname:
        return False
    if hostname in _LOOPBACK_HOSTS:
        return True
    if _is_asgi_testserver(request, client_ip, hostname):
        return True
    return False


def _is_top_level_nav_download(request: Request, path: str) -> bool:
    if request.method != "GET":
        return False
    if (request.headers.get("sec-fetch-mode") or "").strip().lower() != "navigate":
        return False
    if path in _NAVIGATE_DOWNLOAD_PATHS or path.startswith(("/api/v1/clients/", "/api/v1/nas/files/")):
        return True
    return path.startswith("/api/v1/jobs/") and path.endswith("/download")


class OmniDownSecurityMiddleware(BaseHTTPMiddleware):
    """Enforces DNS rebinding guard, cross-site protection, optional API key auth, host isolation, and rate limiting."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if not path.startswith("/api/v1/"):
            return await call_next(request)

        # 0a. DNS Rebinding guard on Host header
        if not is_host_allowed(request):
            return JSONResponse(
                status_code=403,
                content={"detail": "拒绝来自未授权主机头的请求"},
            )

        if request.method == "OPTIONS":
            return await call_next(request)

        # 0b. Block cross-site Origin & Sec-Fetch-Site requests across all /api/v1/ endpoints
        if path not in _EXEMPT_API_PATHS:
            raw_origin = (request.headers.get("origin") or "").strip()
            sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if raw_origin:
                if not is_origin_allowed(request):
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "拒绝来自未授权来源的跨站请求"},
                    )
            elif sec_fetch_site == "cross-site" and not _is_top_level_nav_download(request, path):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "拒绝跨站请求"},
                )

        # 1. Optional API Key Gate (protects public VPS / NAS deployments)
        raw_origin = (request.headers.get("origin") or "").strip()
        cors_err_headers = (
            {"Access-Control-Allow-Origin": raw_origin, "Vary": "Origin"}
            if raw_origin and is_origin_allowed(request)
            else {}
        )
        expected_key = get_configured_api_key()
        if expected_key and path not in _EXEMPT_API_PATHS:
            provided = _extract_client_key(request)
            if not (provided and hmac.compare_digest(provided.encode(), expected_key.encode())) and not _redeem_ticket(request):
                return JSONResponse(
                    status_code=401,
                    headers=cors_err_headers,
                    content={
                        "detail": "此 OmniDown 服务已启用访问密钥保护，请在设置中输入正确的 API Key。",
                        "auth_required": True,
                    },
                )
        elif not expected_key and path in _HOST_SENSITIVE_PATHS and not is_loopback_request(request):
            # Defense-in-depth: never let unauthenticated LAN/WAN clients read host browser cookies or mutate kernel
            return JSONResponse(
                status_code=403,
                headers=cors_err_headers,
                content={
                    "detail": "出于安全保护，远程访问本机浏览器 Cookie 导入或内核热更新需先在服务端配置 OMNIDOWN_API_KEY。",
                },
            )

        # 2. Sliding-window per-IP rate limit on heavy compute/network endpoints
        if any(path.startswith(p) for p in _HEAVY_API_PREFIXES):
            limit = get_rate_limit_per_min()
            ip = _client_ip(request)
            # Status reads share a bounded bucket separate from job creation.
            if request.method == "GET" and path.startswith("/api/v1/jobs/"):
                ip = "job-read:" + ip
                limit = max(limit, 600)
            elif request.method == "DELETE" and path.startswith("/api/v1/jobs/"):
                ip = "job-cancel:" + ip
            now = time.monotonic()
            window = 60.0
            with _RATE_LOCK:
                if len(_IP_BUCKETS) > _MAX_TRACKED_IPS:
                    stale_ips = [
                        k for k, v in _IP_BUCKETS.items() if not v or (now - v[-1] > window)
                    ]
                    for k in stale_ips:
                        _IP_BUCKETS.pop(k, None)
                    if len(_IP_BUCKETS) > _MAX_TRACKED_IPS:
                        _IP_BUCKETS.pop(next(iter(_IP_BUCKETS)), None)

                dq = _IP_BUCKETS.get(ip)
                if dq is None:
                    dq = collections.deque()
                    _IP_BUCKETS[ip] = dq
                while dq and now - dq[0] > window:
                    dq.popleft()
                if len(dq) >= limit:
                    retry_after = max(1, int(window - (now - dq[0])))
                    return JSONResponse(
                        status_code=429,
                        headers={"Retry-After": str(retry_after), **cors_err_headers},
                        content={
                            "detail": f"请求过于频繁（每分钟上限 {limit} 次），请等待 {retry_after} 秒后重试。"
                        },
                    )
                dq.append(now)

        return await call_next(request)


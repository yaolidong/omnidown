from __future__ import annotations

import collections
import hmac
import os
import threading
import time

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

_RATE_LOCK = threading.Lock()
_IP_BUCKETS: dict[str, collections.deque[float]] = {}

_EXEMPT_API_PATHS = {
    "/api/v1/health",
}
_HEAVY_API_PREFIXES = (
    "/api/v1/extract",
    "/api/v1/playlist/inspect",
    "/api/v1/uge/sniff",
    "/api/v1/jobs",
    "/api/v1/system/update-ytdlp",
)


def get_configured_api_key() -> str:
    return os.environ.get("OMNIDOWN_API_KEY", "").strip()


def is_auth_required() -> bool:
    return bool(get_configured_api_key())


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
    q = request.query_params.get("api_key", "").strip()
    if q:
        return q
    return ""


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        return xff.split(",")[0].strip() or "unknown"
    return (request.client.host if request.client else None) or "unknown"


class OmniDownSecurityMiddleware(BaseHTTPMiddleware):
    """Enforces optional OMNIDOWN_API_KEY auth and per-IP sliding-window rate limiting."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if not path.startswith("/api/v1/") or request.method == "OPTIONS":
            return await call_next(request)

        # 1. Optional API Key Gate (protects public VPS / NAS deployments)
        expected_key = get_configured_api_key()
        if expected_key and path not in _EXEMPT_API_PATHS:
            provided = _extract_client_key(request)
            if not provided or not hmac.compare_digest(provided, expected_key):
                return JSONResponse(
                    status_code=401,
                    content={
                        "detail": "此 OmniDown 服务已启用访问密钥保护，请在设置中输入正确的 API Key。",
                        "auth_required": True,
                    },
                )

        # 2. Sliding-window per-IP rate limit on heavy compute/network endpoints
        if any(path.startswith(p) for p in _HEAVY_API_PREFIXES):
            limit = get_rate_limit_per_min()
            ip = _client_ip(request)
            now = time.monotonic()
            window = 60.0
            with _RATE_LOCK:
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
                        headers={"Retry-After": str(retry_after)},
                        content={
                            "detail": f"请求过于频繁（每分钟上限 {limit} 次），请等待 {retry_after} 秒后重试。"
                        },
                    )
                dq.append(now)

        return await call_next(request)

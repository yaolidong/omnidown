"""Real-time Server-Sent Events (SSE) hub for extension queue pushes, NAS task updates, and subscriptions."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.security import OmniDownSecurityMiddleware, is_auth_required, is_loopback_request

_SUB_LOCK = threading.Lock()
_SUBSCRIBERS: set[tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any]]]] = set()
_MAX_SUBSCRIBERS = 64


def subscribe_queue(loop: asyncio.AbstractEventLoop | None = None) -> asyncio.Queue[dict[str, Any]]:
    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
    with _SUB_LOCK:
        if len(_SUBSCRIBERS) >= _MAX_SUBSCRIBERS:
            # Drop one oldest subscriber reference to remain bounded
            _SUBSCRIBERS.pop()
        _SUBSCRIBERS.add((loop, q))
    return q


def unsubscribe_queue(q: asyncio.Queue[dict[str, Any]]) -> None:
    with _SUB_LOCK:
        to_remove = [pair for pair in _SUBSCRIBERS if pair[1] is q]
        for pair in to_remove:
            _SUBSCRIBERS.discard(pair)


def _offer_nonblocking(q: asyncio.Queue[dict[str, Any]], envelope: dict[str, Any]) -> None:
    try:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        q.put_nowait(envelope)
    except Exception:
        pass


def publish_event(event_type: str, data: dict[str, Any]) -> int:
    """Publish a JSON event to all connected SSE clients without blocking."""
    envelope = {
        "event": str(event_type),
        "data": data,
        "ts": round(time.time(), 3),
    }
    with _SUB_LOCK:
        snapshot = list(_SUBSCRIBERS)
    delivered = 0
    for loop, q in snapshot:
        try:
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(_offer_nonblocking, q, envelope)
            else:
                _offer_nonblocking(q, envelope)
            delivered += 1
        except RuntimeError:
            unsubscribe_queue(q)
    return delivered


def _authorize(request: Request, response: Response) -> None:
    if not any(m.cls is OmniDownSecurityMiddleware for m in request.app.user_middleware):
        raise HTTPException(403, "未启用安全中间件")
    if not is_auth_required() and not is_loopback_request(request):
        raise HTTPException(403, "远程访问实时通道需先设置服务访问密钥")
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/v1", tags=["events"], dependencies=[Depends(_authorize)])


@router.get("/events")
async def stream_events(request: Request) -> StreamingResponse:
    loop = asyncio.get_running_loop()
    q = subscribe_queue(loop)

    async def _gen():
        try:
            yield f"event: ready\ndata: {json.dumps({'ok': True, 'ts': round(time.time(), 3)})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=20.0)
                    payload = json.dumps(ev["data"], ensure_ascii=False)
                    yield f"event: {ev['event']}\ndata: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            unsubscribe_queue(q)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


class QueuePushRequest(BaseModel):
    item: dict[str, Any] = Field(...)
    source: str = Field(default="browser_extension", max_length=64)


@router.post("/queue/push")
async def push_item_to_queue(req: QueuePushRequest) -> dict[str, Any]:
    encoded = json.dumps(req.item, ensure_ascii=False)
    if len(encoded) > 131072:
        raise HTTPException(400, "推送项数据过大")
    delivered = publish_event("queue_push", {"item": req.item, "source": req.source})
    return {"ok": True, "delivered": delivered}

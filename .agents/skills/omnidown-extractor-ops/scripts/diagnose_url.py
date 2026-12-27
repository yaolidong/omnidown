#!/usr/bin/env python3
"""Diagnostic CLI for OmniDown extractors and stream reachability."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

# Ensure backend package is importable regardless of CWD
_REPO_ROOT = Path(__file__).resolve().parents[4]
_BACKEND_DIR = _REPO_ROOT / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/ms-playwright")

import httpx

from app.extractors import dispatch_extract
from app.proxy import _extract_token_from_url, store
from app.sanitizer import detect_platform, extract_urls_from_text, validate_public_url


async def probe_redirect(url: str) -> dict[str, Any]:
    try:
        validate_public_url(url)
    except ValueError as exc:
        return {"ok": False, "error": f"SSRF check failed: {exc}"}

    chain: list[str] = [url]
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
        )
    }
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=12.0) as client:
            resp = await client.get(url, headers=headers)
            for h in resp.history:
                chain.append(str(h.url))
            final_url = str(resp.url)
            if final_url not in chain:
                chain.append(final_url)
            return {
                "ok": True,
                "status_code": resp.status_code,
                "final_url": final_url,
                "chain": chain,
            }
    except Exception as exc:
        return {"ok": False, "error": str(exc), "chain": chain}


async def probe_stream(download_url: str) -> dict[str, Any]:
    token = _extract_token_from_url(download_url)
    if not token:
        return {"ok": False, "error": "No proxy token found"}
    entry = store.get(token)
    if not entry:
        return {"ok": False, "error": "Token missing from store"}
    headers = dict(entry.headers)
    headers["Range"] = "bytes=0-1023"
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=12.0) as client:
            async with client.stream("GET", entry.target_url, headers=headers) as resp:
                sample = b""
                async for chunk in resp.aiter_bytes():
                    sample += chunk
                    if len(sample) >= 256:
                        break
                return {
                    "ok": resp.status_code in (200, 206),
                    "status_code": resp.status_code,
                    "content_type": resp.headers.get("content-type"),
                    "content_length": resp.headers.get("content-length"),
                    "content_range": resp.headers.get("content-range"),
                    "bytes_read": len(sample),
                    "is_hls": entry.is_hls,
                    "has_audio_mux": bool(entry.audio_url_for_mux),
                }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


async def diagnose(raw_text: str) -> dict[str, Any]:
    urls = extract_urls_from_text(raw_text)
    report: dict[str, Any] = {
        "input": raw_text,
        "detected_urls": urls,
        "results": [],
    }
    for url in urls:
        platform = detect_platform(url)
        item_report: dict[str, Any] = {
            "url": url,
            "platform": platform,
            "redirect": await probe_redirect(url),
            "extraction": None,
            "stream_checks": [],
        }
        try:
            media = await dispatch_extract(url, platform)
            item_report["extraction"] = {
                "ok": True,
                "engine": media.extractor_engine,
                "title": media.title,
                "author": media.author,
                "media_kind": media.media_kind,
                "resolved_url": media.resolved_url,
                "variants_count": len(media.variants),
                "gallery_count": len(media.gallery),
                "variants": [
                    {"label": v.label, "format": v.format, "quality": v.quality}
                    for v in media.variants
                ],
            }
            if media.variants:
                check = await probe_stream(media.variants[0].download_url)
                item_report["stream_checks"].append(
                    {"variant": media.variants[0].label, **check}
                )
            elif media.gallery:
                check = await probe_stream(media.gallery[0].download_url)
                item_report["stream_checks"].append({"gallery_index": 1, **check})
        except Exception as exc:
            item_report["extraction"] = {"ok": False, "error": str(exc)}
        report["results"].append(item_report)
    return report


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: diagnose_url.py '<url_or_share_text>'", file=sys.stderr)
        return 2
    raw = " ".join(sys.argv[1:])
    result = asyncio.run(diagnose(raw))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

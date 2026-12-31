from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import httpx

from app.models import SponsorSegment
from app.sanitizer import build_safe_async_client

_YT_SHORT_RE = re.compile(r"/(?:shorts|embed|live)/([A-Za-z0-9_-]{11})")
_BILI_BV_RE = re.compile(r"/(BV[0-9A-Za-z]{10})")


def extract_sponsorblock_target(url: str) -> tuple[str, str] | None:
    """Return ('youtube'|'bilibili', video_id) if SponsorBlock supports the URL."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()

    if host == "youtu.be":
        vid = parsed.path.strip("/").split("/")[0]
        if len(vid) == 11:
            return ("youtube", vid)
    if "youtube.com" in host:
        qs = parse_qs(parsed.query)
        if qs.get("v") and len(qs["v"][0]) == 11:
            return ("youtube", qs["v"][0])
        m = _YT_SHORT_RE.search(parsed.path)
        if m:
            return ("youtube", m.group(1))

    if "bilibili.com" in host:
        m = _BILI_BV_RE.search(parsed.path)
        if m:
            return ("bilibili", m.group(1))
    return None


def merge_sponsor_segments(segments: list[SponsorSegment]) -> list[SponsorSegment]:
    valid = [
        s
        for s in segments
        if s.end_seconds > s.start_seconds >= 0 and (s.end_seconds - s.start_seconds) >= 0.5
    ]
    if not valid:
        return []
    valid.sort(key=lambda s: (s.start_seconds, s.end_seconds))
    merged: list[SponsorSegment] = [valid[0]]
    for cur in valid[1:]:
        prev = merged[-1]
        if cur.start_seconds <= prev.end_seconds + 0.25:
            merged[-1] = SponsorSegment(
                category=prev.category,
                start_seconds=prev.start_seconds,
                end_seconds=max(prev.end_seconds, cur.end_seconds),
            )
        else:
            merged.append(cur)
    return merged


async def fetch_sponsor_segments(url: str) -> list[SponsorSegment]:
    target = extract_sponsorblock_target(url)
    if not target:
        return []
    provider, video_id = target
    api_base = (
        "https://sponsor.ajay.app/api/skipSegments"
        if provider == "youtube"
        else "https://bsbsb.top/api/skipSegments"
    )
    params = {
        "videoID": video_id,
        "categories": '["sponsor","selfpromo","intro","outro"]',
    }
    try:
        async with build_safe_async_client(timeout=3.2) as client:
            resp = await client.get(api_base, params=params)
            if resp.status_code != 200:
                return []
            rows = resp.json()
            if not isinstance(rows, list):
                return []
    except Exception:
        return []

    raw_segs: list[SponsorSegment] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        seg = row.get("segment")
        if isinstance(seg, list) and len(seg) == 2:
            try:
                st, ed = float(seg[0]), float(seg[1])
                raw_segs.append(
                    SponsorSegment(
                        category=str(row.get("category") or "sponsor"),
                        start_seconds=round(st, 3),
                        end_seconds=round(ed, 3),
                    )
                )
            except (TypeError, ValueError):
                continue
    return merge_sponsor_segments(raw_segs)


def compute_keep_intervals(
    total_duration: float,
    segments: list[SponsorSegment],
    clip_start: float | None = None,
    clip_end: float | None = None,
) -> list[tuple[float, float]]:
    """Compute [start, end] intervals to KEEP after subtracting SponsorBlock segments."""
    win_start = max(0.0, clip_start or 0.0)
    win_end = clip_end if (clip_end is not None and clip_end > win_start) else total_duration
    if win_end <= win_start:
        return [(win_start, max(win_start + 0.5, total_duration))]

    merged = merge_sponsor_segments(segments)
    keep: list[tuple[float, float]] = []
    cursor = win_start
    for s in merged:
        if s.end_seconds <= cursor:
            continue
        if s.start_seconds >= win_end:
            break
        if s.start_seconds > cursor + 0.15:
            keep.append((round(cursor, 3), round(min(s.start_seconds, win_end), 3)))
        cursor = max(cursor, s.end_seconds)

    if cursor < win_end - 0.15:
        keep.append((round(cursor, 3), round(win_end, 3)))
    return keep

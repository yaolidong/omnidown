"""Bilibili native danmaku XML fetcher and collision-free ASS subtitle renderer."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from typing import Any

from app.sanitizer import build_safe_async_client, validate_public_url

_CID_RE = re.compile(r"^\d{4,18}$")
_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_COMMENT_URL_CID_RE = re.compile(r"comment\.bilibili\.com/(\d{4,18})\.xml|[?&]oid=(\d{4,18})\b")
_UPGCX_CID_RE = re.compile(r"/upgcxcode/\d+/\d+/(\d{4,18})/")

_BILI_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class DanmakuItem:
    time_sec: float
    mode: int
    font_size: int
    color_int: int
    text: str


def validate_cid(cid: str) -> str:
    clean = str(cid or "").strip()
    if not _CID_RE.fullmatch(clean):
        raise ValueError("无效的 B 站弹幕 cid")
    return clean


def extract_bilibili_cid(info: dict[str, Any]) -> str | None:
    """Discover a Bilibili video cid from yt-dlp metadata, subtitle URLs, or DASH stream URLs."""
    for key in ("cid", "bili_cid"):
        val = str(info.get(key) or "").strip()
        if _CID_RE.fullmatch(val):
            return val

    subs = info.get("subtitles") or {}
    if isinstance(subs, dict):
        for lang, entries in subs.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                u = str(entry.get("url") or "")
                m = _COMMENT_URL_CID_RE.search(u)
                if m:
                    return m.group(1) or m.group(2)

    for fmt in info.get("formats") or ():
        if not isinstance(fmt, dict):
            continue
        u = str(fmt.get("url") or "")
        m = _UPGCX_CID_RE.search(u)
        if m:
            return m.group(1)
    return None


def _decode_danmaku_bytes(raw: bytes | str) -> str:
    if isinstance(raw, str):
        return raw
    if not raw:
        return ""
    for wbits in (-zlib.MAX_WBITS, zlib.MAX_WBITS, zlib.MAX_WBITS | 16):
        try:
            decompressed = zlib.decompress(raw, wbits)
            return decompressed.decode("utf-8", errors="replace")
        except zlib.error:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_bilibili_danmaku_xml(raw: bytes | str) -> list[DanmakuItem]:
    """Parse Bilibili XML danmaku (raw deflate, zlib, gzip, or plain UTF-8) into sorted items."""
    text = _decode_danmaku_bytes(raw)
    if not text.strip():
        return []
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("拒绝包含外部实体声明的 XML 弹幕")
    cleaned = _XML_CTRL_RE.sub("", text)
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError as exc:
        raise ValueError(f"弹幕 XML 解析失败: {exc}") from exc

    items: list[DanmakuItem] = []
    for elem in root.iter("d"):
        p_attr = (elem.attrib.get("p") or "").strip()
        body = _XML_CTRL_RE.sub("", (elem.text or "")).strip()
        if not p_attr or not body:
            continue
        parts = p_attr.split(",")
        if len(parts) < 4:
            continue
        try:
            t_sec = max(0.0, float(parts[0]))
            mode = int(parts[1])
            fsize = int(parts[2])
            color = int(parts[3]) & 0xFFFFFF
        except (TypeError, ValueError):
            continue
        # Supported display modes: 1/2/3 rolling, 4 bottom, 5 top
        if mode not in (1, 2, 3, 4, 5):
            continue
        items.append(
            DanmakuItem(
                time_sec=t_sec,
                mode=mode,
                font_size=max(12, min(64, fsize)),
                color_int=color,
                text=body,
            )
        )
    items.sort(key=lambda it: it.time_sec)
    return items


def _ass_time(seconds: float) -> str:
    cs = max(0, int(round(seconds * 100)))
    total_s, centi = divmod(cs, 100)
    minutes, sec = divmod(total_s, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{sec:02d}.{centi:02d}"


def _escape_ass_text(text: str) -> str:
    return (
        text.replace("\\", r"\\")
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("\r\n", r"\N")
        .replace("\n", r"\N")
        .replace("\r", r"\N")
    )


def _rgb_int_to_ass_bgr(color_int: int) -> str:
    r = (color_int >> 16) & 0xFF
    g = (color_int >> 8) & 0xFF
    b = color_int & 0xFF
    return f"&H{b:02X}{g:02X}{r:02X}&"


def _estimate_text_width(text: str, font_px: float) -> float:
    width = 0.0
    for ch in text:
        width += font_px if ord(ch) > 127 else font_px * 0.56
    return max(font_px, width)


def danmaku_to_ass(
    items: list[DanmakuItem],
    *,
    title: str = "OmniDown Danmaku",
    width: int = 1920,
    height: int = 1080,
    font_name: str = "Noto Sans CJK SC",
    opacity: float = 0.85,
    scroll_duration: float = 10.0,
    fixed_duration: float = 4.0,
    max_area_ratio: float = 0.78,
) -> str:
    """Render Bilibili danmaku items into an Advanced SubStation Alpha (.ass) script with collision avoidance."""
    play_w = max(640, min(3840, int(width)))
    play_h = max(360, min(2160, int(height)))
    base_font = max(24, int(round(play_h / 26.0)))
    line_height = int(round(base_font * 1.18))
    alpha_byte = max(0, min(255, int(round((1.0 - max(0.1, min(1.0, opacity))) * 255))))
    primary_color = f"&H{alpha_byte:02X}FFFFFF"
    outline_color = f"&H{alpha_byte:02X}000000"

    usable_h = max(line_height * 4, int(play_h * max(0.25, min(0.95, max_area_ratio))))
    num_lanes = max(4, usable_h // line_height)

    # Track per-lane rolling occupancy: (tail_clear_time, prev_end_time, prev_speed)
    scroll_lanes: list[tuple[float, float, float]] = [(-1e9, -1e9, 0.0)] * num_lanes
    top_lanes: list[float] = [-1e9] * max(3, num_lanes // 2)
    bottom_lanes: list[float] = [-1e9] * max(3, num_lanes // 2)

    safe_title = re.sub(r"[\r\n]+", " ", str(title or "")).strip() or "OmniDown Danmaku"
    safe_font = re.sub(r"[\r\n,]+", " ", str(font_name or "")).strip() or "Noto Sans CJK SC"

    header = [
        "[Script Info]",
        f"Title: {safe_title}",
        "ScriptType: v4.00+",
        f"PlayResX: {play_w}",
        f"PlayResY: {play_h}",
        "Collisions: Normal",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: R2L,{safe_font},{base_font},{primary_color},&H00FFFFFF,{outline_color},&H80000000,1,0,0,0,100,100,0,0,1,2,0,7,0,0,0,1",
        f"Style: TOP,{safe_font},{base_font},{primary_color},&H00FFFFFF,{outline_color},&H80000000,1,0,0,0,100,100,0,0,1,2,0,8,0,0,0,1",
        f"Style: BTM,{safe_font},{base_font},{primary_color},&H00FFFFFF,{outline_color},&H80000000,1,0,0,0,100,100,0,0,1,2,0,2,0,0,0,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    dialogues: list[str] = []
    for item in items:
        scale = item.font_size / 25.0
        font_px = max(18.0, min(base_font * 1.6, base_font * scale))
        text_w = _estimate_text_width(item.text, font_px)
        escaped = _escape_ass_text(item.text)

        tags: list[str] = []
        if abs(scale - 1.0) > 0.08:
            tags.append(rf"\fs{int(round(font_px))}")
        if item.color_int != 0xFFFFFF:
            tags.append(rf"\c{_rgb_int_to_ass_bgr(item.color_int)}")

        t0 = item.time_sec
        if item.mode == 5:
            # Top fixed danmaku
            t1 = t0 + fixed_duration
            lane_idx = min(range(len(top_lanes)), key=lambda idx: (top_lanes[idx] > t0, top_lanes[idx]))
            top_lanes[lane_idx] = t1
            y = 12 + lane_idx * line_height
            tags.insert(0, rf"\pos({play_w // 2},{y})")
            style = "TOP"
        elif item.mode == 4:
            # Bottom fixed danmaku
            t1 = t0 + fixed_duration
            lane_idx = min(range(len(bottom_lanes)), key=lambda idx: (bottom_lanes[idx] > t0, bottom_lanes[idx]))
            bottom_lanes[lane_idx] = t1
            y = play_h - 16 - lane_idx * line_height
            tags.insert(0, rf"\pos({play_w // 2},{y})")
            style = "BTM"
        else:
            # Rolling right-to-left danmaku with tail-clearance + catch-up collision check
            t1 = t0 + scroll_duration
            distance = play_w + text_w
            speed = distance / scroll_duration
            cur_reach_left = t0 + (play_w / speed)
            chosen_lane = -1
            for idx, (tail_clear, prev_end, _prev_speed) in enumerate(scroll_lanes):
                if t0 >= tail_clear and cur_reach_left >= prev_end:
                    chosen_lane = idx
                    break
            if chosen_lane < 0:
                chosen_lane = min(range(num_lanes), key=lambda idx: scroll_lanes[idx][0])
            tail_clear_time = t0 + ((text_w + 32.0) / speed)
            scroll_lanes[chosen_lane] = (tail_clear_time, t1, speed)
            y = 12 + chosen_lane * line_height
            x_start = play_w
            x_end = -int(round(text_w))
            tags.insert(0, rf"\move({x_start},{y},{x_end},{y})")
            style = "R2L"

        tag_block = "{" + "".join(tags) + "}" if tags else ""
        dialogues.append(
            f"Dialogue: 0,{_ass_time(t0)},{_ass_time(t1)},{style},,0,0,0,,{tag_block}{escaped}"
        )

    return "\n".join(header + dialogues) + "\n"


def _danmaku_endpoints(clean_cid: str) -> list[str]:
    return [
        f"https://comment.bilibili.com/{clean_cid}.xml",
        f"https://api.bilibili.com/x/v1/dm/list.so?oid={clean_cid}",
    ]


async def fetch_bilibili_danmaku_xml(cid: str) -> bytes:
    """Fetch public Bilibili danmaku XML for the given numeric cid."""
    clean_cid = validate_cid(cid)
    urls = _danmaku_endpoints(clean_cid)
    headers = {
        "User-Agent": _BILI_UA,
        "Referer": "https://www.bilibili.com/",
        "Accept": "application/xml, text/xml, */*",
    }
    last_err: Exception | None = None
    async with build_safe_async_client(timeout=15.0) as client:
        for u in urls:
            validate_public_url(u)
            try:
                resp = await client.get(u, headers=headers)
                if resp.status_code == 200 and resp.content:
                    # Reject HTTP 200 JSON/HTML anti-bot payloads so fallback endpoint can succeed.
                    decoded = _decode_danmaku_bytes(resp.content).lstrip()
                    if not decoded.startswith("<"):
                        last_err = ValueError("上游返回非 XML 弹幕响应")
                        continue
                    parse_bilibili_danmaku_xml(resp.content)
                    return resp.content
            except Exception as exc:
                last_err = exc
    raise RuntimeError(f"无法获取 B 站弹幕（cid={clean_cid}）：{last_err or '上游返回空内容'}")

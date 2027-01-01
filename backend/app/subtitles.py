"""Subtitle parsing (SRT/VTT/JSON3/TTML), interval retiming, bilingual merging, and transcript export."""
from __future__ import annotations

import html as html_lib
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

_TIMESTAMP = r"((?:\d{2,}:)?\d{2}:\d{2}[,.]\d{3})"
_TIMING = re.compile(rf"^{_TIMESTAMP}\s*-->\s*{_TIMESTAMP}")
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class SubtitleCue:
    start_ms: int
    end_ms: int
    text: str


def _milliseconds(text: str) -> int:
    parts = re.split(r"[:,.]", text.strip())
    if len(parts) == 3:
        m, s, ms = map(int, parts)
        return (m * 60 + s) * 1000 + ms
    h, m, s, ms = map(int, parts)
    return ((h * 60 + m) * 60 + s) * 1000 + ms


def _parse_ttml_time(raw: str) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    if s.endswith("ms"):
        try:
            return int(round(float(s[:-2])))
        except ValueError:
            return None
    if s.endswith("s"):
        try:
            return int(round(float(s[:-1]) * 1000))
        except ValueError:
            return None
    m = re.fullmatch(r"(\d+):(\d{2}):(\d{2})(?:[.,](\d{1,3}))?", s)
    if m:
        h, mn, sec = int(m.group(1)), int(m.group(2)), int(m.group(3))
        frac = (m.group(4) or "0").ljust(3, "0")[:3]
        return ((h * 60 + mn) * 60 + sec) * 1000 + int(frac)
    return None


def _timestamp(ms: int) -> str:
    ms = max(0, int(ms))
    seconds, fraction = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{fraction:03}"


def _vtt_timestamp(ms: int) -> str:
    return _timestamp(ms).replace(",", ".")


def _clock_label(ms: int) -> str:
    total_sec = max(0, int(ms // 1000))
    minutes, seconds = divmod(total_sec, 60)
    hours, minutes = divmod(minutes, 60)
    if hours > 0:
        return f"{hours:02}:{minutes:02}:{seconds:02}"
    return f"{minutes:02}:{seconds:02}"


def _clean_cue_text(raw: str) -> str:
    lines = []
    for ln in raw.splitlines():
        cleaned = html_lib.unescape(_TAG_RE.sub("", ln))
        cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


def _parse_json3(raw: str) -> list[SubtitleCue]:
    data = json.loads(raw)
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        return []
    cues: list[SubtitleCue] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        segs = ev.get("segs")
        if not isinstance(segs, list):
            continue
        text = "".join(str(seg.get("utf8") or "") for seg in segs if isinstance(seg, dict))
        text = _clean_cue_text(text)
        if not text:
            continue
        start = int(ev.get("tStartMs") or 0)
        dur = int(ev.get("dDurationMs") or 2000)
        end = max(start + 100, start + dur)
        cues.append(SubtitleCue(start_ms=start, end_ms=end, text=text))
    cues.sort(key=lambda c: (c.start_ms, c.end_ms))
    return cues


def _parse_ttml(raw: str) -> list[SubtitleCue]:
    if "<!DOCTYPE" in raw.upper() or "<!ENTITY" in raw.upper():
        return []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    cues: list[SubtitleCue] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1].lower()
        if tag != "p":
            continue
        begin = _parse_ttml_time(elem.attrib.get("begin", ""))
        end = _parse_ttml_time(elem.attrib.get("end", ""))
        if begin is None:
            continue
        if end is None:
            dur = _parse_ttml_time(elem.attrib.get("dur", ""))
            end = begin + (dur if dur is not None else 2000)
        text = _clean_cue_text("".join(elem.itertext()))
        if text and end > begin:
            cues.append(SubtitleCue(start_ms=begin, end_ms=end, text=text))
    cues.sort(key=lambda c: (c.start_ms, c.end_ms))
    return cues


def parse_subtitles(raw_text: str) -> list[SubtitleCue]:
    """Parse SRT, WebVTT, YouTube JSON3, or TTML subtitle content into sorted cues."""
    if not raw_text:
        return []
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff").strip()
    if not text:
        return []

    if text.startswith("{"):
        try:
            cues = _parse_json3(text)
            if cues:
                return cues
        except (ValueError, TypeError):
            pass

    if text.startswith("<") and ("<tt" in text.lower() or "<transcript" in text.lower()):
        cues = _parse_ttml(text)
        if cues:
            return cues

    cues: list[SubtitleCue] = []
    for block in re.split(r"\n\s*\n", text):
        lines = [ln.lstrip("\ufeff") for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        first_up = lines[0].strip().upper()
        if first_up.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        for i, line in enumerate(lines[:2]):
            timing = _TIMING.match(line.strip())
            if timing and i + 1 < len(lines):
                payload = _clean_cue_text("\n".join(lines[i + 1 :]))
                if payload:
                    st = _milliseconds(timing.group(1))
                    ed = _milliseconds(timing.group(2))
                    if ed > st:
                        cues.append(SubtitleCue(start_ms=st, end_ms=ed, text=payload))
                break
    cues.sort(key=lambda c: (c.start_ms, c.end_ms))
    return cues


def cues_to_srt(cues: list[SubtitleCue]) -> str:
    if not cues:
        return ""
    blocks = [
        f"{idx}\n{_timestamp(c.start_ms)} --> {_timestamp(c.end_ms)}\n{c.text}"
        for idx, c in enumerate(cues, start=1)
        if c.text.strip() and c.end_ms > c.start_ms
    ]
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def cues_to_vtt(cues: list[SubtitleCue]) -> str:
    blocks = [
        f"{_vtt_timestamp(c.start_ms)} --> {_vtt_timestamp(c.end_ms)}\n{c.text}"
        for c in cues
        if c.text.strip() and c.end_ms > c.start_ms
    ]
    if not blocks:
        return "WEBVTT\n"
    return "WEBVTT\n\n" + "\n\n".join(blocks) + "\n"


def merge_bilingual_srt(primary_text: str, secondary_text: str) -> str:
    """Align secondary-language subtitle cues onto primary-language cues to produce bilingual SRT."""
    primary = parse_subtitles(primary_text)
    secondary = parse_subtitles(secondary_text)
    if not primary:
        return cues_to_srt(secondary)
    if not secondary:
        return cues_to_srt(primary)

    merged: list[SubtitleCue] = []
    for p in primary:
        p_dur = max(1, p.end_ms - p.start_ms)
        matched: list[tuple[int, str]] = []
        for s in secondary:
            if s.end_ms < p.start_ms - 350:
                continue
            if s.start_ms > p.end_ms + 350:
                break
            overlap = min(p.end_ms, s.end_ms) - max(p.start_ms, s.start_ms)
            s_dur = max(1, s.end_ms - s.start_ms)
            if overlap >= min(p_dur, s_dur) * 0.25 or overlap >= 250:
                matched.append((overlap, s.text))

        if matched:
            matched.sort(key=lambda pair: pair[0], reverse=True)
            sec_lines: list[str] = []
            seen: set[str] = {p.text.strip().lower()}
            for _, stext in matched[:2]:
                norm = stext.strip()
                if norm and norm.lower() not in seen:
                    seen.add(norm.lower())
                    sec_lines.append(norm)
            combined = f"{p.text}\n" + " ".join(sec_lines) if sec_lines else p.text
        else:
            combined = p.text
        merged.append(SubtitleCue(start_ms=p.start_ms, end_ms=p.end_ms, text=combined))

    return cues_to_srt(merged)


def _dedupe_cues(cues: list[SubtitleCue]) -> list[SubtitleCue]:
    out: list[SubtitleCue] = []
    for c in cues:
        norm = re.sub(r"\s+", " ", c.text).strip()
        if not norm:
            continue
        if out and out[-1].text == norm:
            out[-1] = SubtitleCue(out[-1].start_ms, max(out[-1].end_ms, c.end_ms), norm)
            continue
        out.append(SubtitleCue(c.start_ms, c.end_ms, norm))
    return out


def cues_to_markdown(
    cues: list[SubtitleCue],
    *,
    title: str = "",
    author: str = "",
    source_url: str = "",
) -> str:
    """Export cues into a clean, paragraph-grouped Markdown transcript with [MM:SS] timestamps."""
    cleaned = _dedupe_cues(cues)
    header: list[str] = []
    if title:
        header.append(f"# {title.strip()}")
    meta_bits: list[str] = []
    if author:
        meta_bits.append(f"作者：{author.strip()}")
    if source_url and "xsec_token" not in source_url.lower():
        meta_bits.append(f"来源：{source_url.strip()}")
    if meta_bits:
        header.append("> " + " · ".join(meta_bits))

    paragraphs: list[str] = []
    cur_start: int | None = None
    cur_end: int = 0
    cur_parts: list[str] = []
    cur_len = 0

    def _flush() -> None:
        nonlocal cur_start, cur_parts, cur_len
        if cur_parts and cur_start is not None:
            paragraphs.append(f"**[{_clock_label(cur_start)}]** " + " ".join(cur_parts))
        cur_start = None
        cur_parts = []
        cur_len = 0

    for cue in cleaned:
        gap = cue.start_ms - cur_end if cur_start is not None else 0
        if cur_start is not None and (gap > 2500 or cur_len + len(cue.text) > 220):
            _flush()
        if cur_start is None:
            cur_start = cue.start_ms
        cur_parts.append(cue.text)
        cur_len += len(cue.text) + 1
        cur_end = max(cur_end, cue.end_ms)
    _flush()

    sections = []
    if header:
        sections.append("\n\n".join(header))
    if paragraphs:
        sections.append("\n\n".join(paragraphs))
    return "\n\n".join(sections) + ("\n" if sections else "")


def cues_to_text(cues: list[SubtitleCue]) -> str:
    cleaned = _dedupe_cues(cues)
    lines = [f"[{_clock_label(c.start_ms)}] {c.text}" for c in cleaned]
    return "\n".join(lines) + ("\n" if lines else "")


def retime_srt(text: str, intervals: list[tuple[float, float | None]]) -> str:
    cues = parse_subtitles(text)
    output: list[str] = []
    offset = 0
    for start, end in intervals:
        left = round(start * 1000)
        right = round(end * 1000) if end is not None else None
        for cue in cues:
            if right is not None and cue.start_ms >= right:
                break
            a = max(cue.start_ms, left)
            b = min(cue.end_ms, right) if right is not None else cue.end_ms
            if a < b:
                timing = f"{_timestamp(offset + a - left)} --> {_timestamp(offset + b - left)}"
                output.append(f"{len(output) + 1}\n{timing}\n{cue.text}\n")
        if right is not None:
            offset += right - left
    return "\n".join(output)

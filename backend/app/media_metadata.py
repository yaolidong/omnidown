"""FFMETADATA1 generation, ISO-639-2 language normalization, chapter remapping, and fast MP4 metadata/cover remux."""
from __future__ import annotations

import os
import re
import subprocess
from typing import Any

from app.sanitizer import subprocess_proxy_env

_ISO639_1_TO_2: dict[str, str] = {
    "zh": "zho",
    "cn": "zho",
    "en": "eng",
    "ja": "jpn",
    "jp": "jpn",
    "ko": "kor",
    "kr": "kor",
    "fr": "fra",
    "de": "deu",
    "es": "spa",
    "pt": "por",
    "ru": "rus",
    "it": "ita",
    "ar": "ara",
    "hi": "hin",
    "th": "tha",
    "vi": "vie",
    "id": "ind",
    "ms": "msa",
    "nl": "nld",
    "pl": "pol",
    "tr": "tur",
    "uk": "ukr",
    "sv": "swe",
    "no": "nor",
    "da": "dan",
    "fi": "fin",
    "cs": "ces",
    "el": "ell",
    "he": "heb",
}

_VALID_3LETTER_RE = re.compile(r"^[a-z]{3}$")


def normalize_iso639_2(lang: str | None) -> str:
    """Normalize a BCP-47 or ISO language code into a valid 3-letter ISO-639-2 tag for MP4 mov_text."""
    raw = str(lang or "").strip().lower()
    if not raw:
        return "und"
    primary = re.split(r"[-_.\s]+", raw)[0]
    if primary in _ISO639_1_TO_2:
        return _ISO639_1_TO_2[primary]
    if _VALID_3LETTER_RE.fullmatch(primary):
        return primary
    return "und"


def remux_mp4_with_metadata(
    ffmpeg_bin: str,
    input_path: str,
    output_path: str,
    meta_file: str,
    *,
    cover_path: str | None = None,
    timeout: int = 120,
) -> bool:
    """Losslessly remux a local MP4 to embed container metadata, chapters, and optional attached_pic cover."""
    if not ffmpeg_bin or not os.path.isfile(input_path) or not os.path.isfile(meta_file):
        return False

    def _run_cmd(with_cover: bool) -> subprocess.CompletedProcess[str]:
        cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", input_path]
        next_idx = 1
        cover_idx: int | None = None
        if with_cover and cover_path and os.path.isfile(cover_path):
            cmd += ["-i", cover_path]
            cover_idx = next_idx
            next_idx += 1
        cmd += ["-f", "ffmetadata", "-i", meta_file]
        meta_idx = next_idx

        cmd += ["-map", "0:v:0", "-map", "0:a?"]
        if cover_idx is not None:
            cmd += ["-map", f"{cover_idx}:v:0"]
        cmd += ["-map_metadata", str(meta_idx), "-map_chapters", str(meta_idx)]
        cmd += ["-c:v:0", "copy", "-c:a", "copy"]
        if cover_idx is not None:
            cmd += ["-c:v:1", "copy", "-disposition:v:1", "attached_pic"]
        cmd += ["-movflags", "+faststart", output_path]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=subprocess_proxy_env(),
            check=False,
        )

    use_cover = bool(cover_path and os.path.isfile(cover_path))
    proc = _run_cmd(with_cover=use_cover)
    if (proc.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) == 0) and use_cover:
        try:
            if os.path.exists(output_path):
                os.unlink(output_path)
        except OSError:
            pass
        proc = _run_cmd(with_cover=False)

    return proc.returncode == 0 and os.path.isfile(output_path) and os.path.getsize(output_path) > 0


def escape_ffmetadata(value: str) -> str:
    """Escape special characters according to FFmpeg's FFMETADATA1 specification."""
    if not value:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    for ch in text:
        if ch in ("\\", "=", ";", "#"):
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\\n")
        else:
            out.append(ch)
    return "".join(out)


def remap_chapters(
    chapters: list[dict[str, Any]] | None,
    intervals: list[tuple[float, float | None]] | None,
) -> list[dict[str, Any]]:
    """Project original chapters onto retained timeline intervals (clip trim / SponsorBlock cuts)."""
    normalized: list[dict[str, Any]] = []
    for ch in chapters or ():
        if not isinstance(ch, dict):
            continue
        title = str(ch.get("title") or "").strip() or "章节"
        try:
            st = float(ch["start_seconds"])
            ed = float(ch["end_seconds"])
        except (KeyError, TypeError, ValueError):
            continue
        if ed <= st or ed <= 0:
            continue
        normalized.append({"title": title, "start_seconds": max(0.0, st), "end_seconds": ed})

    if not normalized:
        return []
    normalized.sort(key=lambda item: (item["start_seconds"], item["end_seconds"]))

    if not intervals:
        return normalized

    projected: list[dict[str, Any]] = []
    offset = 0.0
    for left, right in intervals:
        seg_start = max(0.0, float(left))
        seg_end = float(right) if right is not None else None
        if seg_end is not None and seg_end <= seg_start:
            continue
        for ch in normalized:
            c_start = ch["start_seconds"]
            c_end = ch["end_seconds"]
            if seg_end is not None and c_start >= seg_end:
                break
            a = max(c_start, seg_start)
            b = min(c_end, seg_end) if seg_end is not None else c_end
            if b - a < 0.05:
                continue
            new_start = round(offset + (a - seg_start), 3)
            new_end = round(offset + (b - seg_start), 3)
            if (
                projected
                and projected[-1]["title"] == ch["title"]
                and abs(projected[-1]["end_seconds"] - new_start) <= 0.05
            ):
                projected[-1]["end_seconds"] = new_end
            else:
                projected.append(
                    {
                        "title": ch["title"],
                        "start_seconds": new_start,
                        "end_seconds": new_end,
                    }
                )
        if seg_end is not None:
            offset += seg_end - seg_start

    return projected


def build_ffmetadata_text(
    *,
    title: str | None = None,
    artist: str | None = None,
    album: str = "OmniDown",
    comment: str | None = None,
    description: str | None = None,
    chapters: list[dict[str, Any]] | None = None,
) -> str:
    """Render an FFMETADATA1 document containing container tags and millisecond chapters."""
    lines = [";FFMETADATA1"]
    tag_pairs = [
        ("title", title),
        ("artist", artist),
        ("album", album),
        ("comment", comment),
        ("description", description),
    ]
    for key, raw_val in tag_pairs:
        if raw_val and str(raw_val).strip():
            lines.append(f"{key}={escape_ffmetadata(str(raw_val).strip())}")

    for ch in chapters or ():
        if not isinstance(ch, dict):
            continue
        try:
            st_ms = max(0, int(round(float(ch["start_seconds"]) * 1000)))
            ed_ms = int(round(float(ch["end_seconds"]) * 1000))
        except (KeyError, TypeError, ValueError):
            continue
        if ed_ms <= st_ms:
            continue
        ch_title = str(ch.get("title") or "章节").strip() or "章节"
        lines.extend(
            [
                "",
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                f"START={st_ms}",
                f"END={ed_ms}",
                f"title={escape_ffmetadata(ch_title)}",
            ]
        )

    return "\n".join(lines) + "\n"


def write_ffmetadata_file(
    dest_dir: str,
    *,
    title: str | None = None,
    artist: str | None = None,
    album: str = "OmniDown",
    comment: str | None = None,
    description: str | None = None,
    chapters: list[dict[str, Any]] | None = None,
) -> str:
    path = os.path.join(dest_dir, "omnidown_meta.ffmeta")
    content = build_ffmetadata_text(
        title=title,
        artist=artist,
        album=album,
        comment=comment,
        description=description,
        chapters=chapters,
    )
    with open(path, "w", encoding="utf-8", newline="\n") as fp:
        fp.write(content)
    return path

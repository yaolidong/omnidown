from __future__ import annotations

from contextlib import contextmanager

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.binaries import get_data_dir
from app.sanitizer import detect_platform

_DB_LOCK = threading.Lock()
_CONN: sqlite3.Connection | None = None

_TEMP_PREFIXES = (
    "omnidown_mux_",
    "omnidown_mp3_",
    "omnidown_job_",
    "omnidown_uge_shot_",
    "omnidown_aria2_",
    "omnidown_hls_",
    "omnidown_gif_",
)


def _db_path() -> Path:
    return get_data_dir() / "omnidown.db"


def _get_conn() -> sqlite3.Connection:
    global _CONN
    if _CONN is not None:
        return _CONN
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS proxy_tokens (
            token TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_proxy_tokens_created ON proxy_tokens(created_at);

        CREATE TABLE IF NOT EXISTS task_media (
            task_id TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_task_media_created ON task_media(created_at);

        CREATE TABLE IF NOT EXISTS transcode_jobs (
            job_id TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_jobs_updated ON transcode_jobs(updated_at);

        CREATE TABLE IF NOT EXISTS download_archive (
            archive_key TEXT PRIMARY KEY,
            platform TEXT NOT NULL,
            media_id TEXT NOT NULL,
            source_url TEXT NOT NULL,
            title TEXT NOT NULL,
            author TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_archive_created ON download_archive(created_at DESC);
        """
    )
    # A legacy row could have come from a probe, even when its URL looks valid.
    # Only an explicit delivery confirmation populates work_key.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(download_archive)")}
        if "work_key" not in columns:
            conn.execute("ALTER TABLE download_archive ADD COLUMN work_key TEXT")
            conn.execute("ALTER TABLE download_archive ADD COLUMN output_key TEXT")
            conn.execute("CREATE INDEX idx_archive_work ON download_archive(work_key)")
            conn.execute("""
                DELETE FROM proxy_tokens WHERE EXISTS (
                    SELECT 1 FROM json_each(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.headers')
                    WHERE lower(key) NOT IN ('user-agent', 'accept', 'accept-language',
                                             'accept-encoding', 'referer', 'origin')
                )
            """)
        if conn.execute('PRAGMA user_version').fetchone()[0] < 1:
            _migrate_confirmed_urls(conn)
            conn.execute('PRAGMA user_version = 1')
    _CONN = conn
    return conn


def reset_db_connection_for_tests() -> None:
    global _CONN
    with _DB_LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except Exception:
                pass
            _CONN = None


def persist_job(job_id: str, state: dict[str, Any], updated_at: float) -> None:
    with _DB_LOCK:
        conn = _get_conn()
        conn.execute("INSERT OR REPLACE INTO transcode_jobs VALUES (?, ?, ?)",
                     (job_id, json.dumps(state, ensure_ascii=False), updated_at))
        conn.commit()


def load_job(job_id: str, max_age: float) -> dict[str, Any] | None:
    with _DB_LOCK:
        row = _get_conn().execute(
            "SELECT payload_json FROM transcode_jobs WHERE job_id=? AND updated_at>=?",
            (job_id, time.time() - max_age),
        ).fetchone()
    return json.loads(row[0]) if row else None


def persist_proxy_token(token: str, payload: dict[str, Any], created_at: float) -> None:
    with _DB_LOCK:
        conn = _get_conn()
        conn.execute(
            "INSERT OR REPLACE INTO proxy_tokens(token, payload_json, created_at) VALUES (?, ?, ?)",
            (token, json.dumps(payload, ensure_ascii=False), created_at),
        )
        conn.commit()


def load_proxy_token(token: str, ttl_seconds: float) -> dict[str, Any] | None:
    now = time.time()
    with _DB_LOCK:
        conn = _get_conn()
        row = conn.execute(
            "SELECT payload_json, created_at FROM proxy_tokens WHERE token = ?",
            (token,),
        ).fetchone()
        if not row:
            return None
        if now - float(row["created_at"]) > ttl_seconds:
            conn.execute("DELETE FROM proxy_tokens WHERE token = ?", (token,))
            conn.commit()
            return None
        try:
            data = json.loads(row["payload_json"])
            data["created_at"] = float(row["created_at"])
            return data
        except Exception:
            return None


def _history_source(url: str) -> str:
    if detect_platform(url) != 'xiaohongshu':
        return url
    parts = urlparse(url)
    match = re.fullmatch(r'/(?:explore|item|discovery/item|user/profile/[^/]+)/([a-fA-F0-9]{16,32})/?', parts.path)
    if match:
        return f'https://www.xiaohongshu.com/explore/{match[1].lower()}'
    if re.fullmatch(r'/user/profile/[^/]+/?', parts.path):
        query = parse_qs(parts.query)
        ids = query.get('note_id', []) + query.get('noteId', [])
        if len(ids) == 1 and re.fullmatch(r'[a-fA-F0-9]{16,32}', ids[0]):
            return f'https://www.xiaohongshu.com/explore/{ids[0].lower()}'
    return parts._replace(query='', fragment='').geturl()


def persist_task_media(task_id: str, payload: dict[str, Any], created_at: float) -> None:
    payload = dict(payload)
    for field in ('source_url', 'resolved_url'):
        if payload.get(field):
            payload[field] = _history_source(payload[field])
    with _DB_LOCK:
        conn = _get_conn()
        conn.execute(
            "INSERT OR REPLACE INTO task_media(task_id, payload_json, created_at) VALUES (?, ?, ?)",
            (task_id, json.dumps(payload, ensure_ascii=False), created_at),
        )
        conn.commit()


def load_task_media(task_id: str, ttl_seconds: float) -> dict[str, Any] | None:
    now = time.time()
    with _DB_LOCK:
        conn = _get_conn()
        row = conn.execute(
            "SELECT payload_json, created_at FROM task_media WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        if now - float(row["created_at"]) > ttl_seconds:
            conn.execute("DELETE FROM task_media WHERE task_id = ?", (task_id,))
            conn.commit()
            return None
        try:
            return json.loads(row["payload_json"])
        except Exception:
            return None


def prune_expired_sqlite_rows(ttl_seconds: float = 14400) -> None:
    cutoff = time.time() - ttl_seconds
    with _DB_LOCK:
        conn = _get_conn()
        conn.execute("DELETE FROM proxy_tokens WHERE created_at < ?", (cutoff,))
        conn.execute("DELETE FROM task_media WHERE created_at < ?", (cutoff,))
        conn.execute("DELETE FROM transcode_jobs WHERE updated_at < ?", (cutoff,))
        conn.commit()


_ID_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("douyin", re.compile(r"/(?:video|note)/(\d{15,22})")),
    ("twitter_x", re.compile(r"/status(?:es)?/(\d+(?:/video/\d+)?)")),
    ("xiaohongshu", re.compile(r"/(?:explore|discovery/item)/([0-9a-fA-F]{16,32})")),
    ("kuaishou", re.compile(r"/(?:short-video|photo)/([A-Za-z0-9_-]{8,32})")),
    ("weibo", re.compile(r"(?:1034:[0-9a-fA-F]{16,40}|/(?:detail|status)/(\d{12,22}))")),
]


def build_archive_key(platform: str, url: str, explicit_id: str | None = None) -> str:
    url = _history_source(url)
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    qs = parse_qs(parsed.query)
    if host == "bilibili.com" or host.endswith(".bilibili.com"):
        bv = re.search(r"/(BV[0-9A-Za-z]{10})(?:/|$)", parsed.path)
        if bv:
            raw = qs.get("p", ["1"])[0]
            part = int(raw) if re.fullmatch(r"[0-9]{1,8}", raw) else 1
            # Keep old, unsuffixed first-page records readable.
            return f"bilibili:{bv[1]}" + (f":p{part}" if part > 1 else "")
    site = detect_platform(url)
    media_id = (explicit_id or "").strip()
    if media_id and site == platform and site != "universal":
        return f"{platform}:{media_id}"

    # A path such as /status/42 is meaningful only on its own platform.
    for tag, pat in _ID_PATTERNS:
        if tag == site and (match := pat.search(parsed.path)):
            return f"{tag}:{match[1] if match.lastindex else match[0]}"

    if (host == "youtube.com" or host.endswith(".youtube.com")) and qs.get("v"):
        return f"youtube:{qs['v'][0]}"
    if host == "youtu.be" and parsed.path.strip("/"):
        return f"youtube:{parsed.path.strip('/')}"
    if site == "weibo" and qs.get("fid"):
        return f"weibo:{qs['fid'][0]}"

    # Unknown sites can route by case, port, repeated query fields or fragment.
    # A false miss costs a repeat download. A false hit silently skips a work.
    # A third-party media ID is optional, site-local metadata. The same exact
    # source must also match when the next client supplies only its URL.
    identity = json.dumps([parsed.scheme, parsed.netloc.lower(), parsed.path,
                           parsed.params, parsed.query, parsed.fragment])
    return f"{platform}:url:{hashlib.sha256(identity.encode()).hexdigest()}"


def _delivery_key(work_key: str, output_key: str | None) -> str:
    identity = json.dumps([work_key, output_key]).encode()
    return "delivery:" + hashlib.sha256(identity).hexdigest()


def _migrate_confirmed_urls(conn: sqlite3.Connection) -> None:
    # 3.5.0 dropped the query from generic URL keys. Recover only the URL
    # actually stored on each delivery. Never promote pre-confirmation rows.
    rows = conn.execute(
        "SELECT archive_key, platform, source_url, work_key, output_key FROM download_archive "
        "WHERE work_key IS NOT NULL AND archive_key LIKE 'delivery:%'"
    ).fetchall()
    for row in rows:
        if not row['source_url'] or not row['platform']:
            continue
        try:
            new_key = build_archive_key(row['platform'], row['source_url'])
        except ValueError:
            continue  # Leave malformed history readable, without using it to skip work.
        if new_key == row['work_key'] or not new_key.startswith(f"{row['platform']}:url:"):
            continue
        conn.execute(
            "UPDATE OR IGNORE download_archive SET archive_key = ?, work_key = ?, "
            "media_id = CASE WHEN media_id = work_key THEN ? ELSE media_id END WHERE archive_key = ?",
            (_delivery_key(new_key, row['output_key']), new_key, new_key, row['archive_key']),
        )


def is_archived(platform: str, url: str, explicit_id: str | None = None) -> bool:
    keys = {build_archive_key(platform, url, explicit_id), build_archive_key(platform, url, None)}
    placeholders = ",".join("?" for _ in keys)
    with _DB_LOCK:
        conn = _get_conn()
        row = conn.execute(
            f"SELECT 1 FROM download_archive WHERE work_key IN ({placeholders}) LIMIT 1",
            tuple(keys),
        ).fetchone()
        return row is not None


def archived_outputs(platform: str, url: str) -> list[str]:
    """Return confirmed delivery specs only. A legacy work flag cannot prove the format."""
    key = build_archive_key(platform, url)
    with _DB_LOCK:
        rows = _get_conn().execute(
            "SELECT output_key FROM download_archive "
            "WHERE work_key = ? AND output_key IS NOT NULL ORDER BY created_at DESC LIMIT 100",
            (key,),
        ).fetchall()
    return [row[0] for row in rows]


def mark_archived(
    *,
    platform: str,
    source_url: str,
    title: str = "",
    author: str = "",
    media_id: str | None = None,
    output_key: str | None = None,
) -> str:
    source_url = _history_source(source_url)
    work_key = build_archive_key(platform, source_url, media_id)
    output_key = output_key or None
    key = _delivery_key(work_key, output_key)
    now = time.time()
    with _DB_LOCK:
        conn = _get_conn()
        conn.execute(
            """
            INSERT OR REPLACE INTO download_archive
            (archive_key, platform, media_id, source_url, title, author, created_at, work_key, output_key)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                key,
                platform,
                media_id or work_key,
                source_url,
                (title or "")[:200],
                (author or "")[:80],
                now,
                work_key,
                output_key,
            ),
        )
        conn.commit()
    return key


def list_archived(limit: int = 100) -> list[dict[str, Any]]:
    with _DB_LOCK:
        conn = _get_conn()
        rows = conn.execute(
            """
            SELECT archive_key, work_key, output_key, platform, media_id, source_url, title, author, created_at
            FROM download_archive
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (max(1, min(limit, 500)),),
        ).fetchall()
    return [dict(r) for r in rows]


def count_archived() -> int:
    with _DB_LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT COUNT(*) AS c FROM download_archive").fetchone()
        return int(row["c"]) if row else 0


def clear_archive() -> int:
    with _DB_LOCK:
        conn = _get_conn()
        cur = conn.execute("DELETE FROM download_archive")
        conn.commit()
        return cur.rowcount or 0


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        if path.is_file():
            return path.stat().st_size
        for root, _, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def get_temp_cache_usage_mb() -> float:
    tmp_root = Path(tempfile.gettempdir())
    total_bytes = 0
    try:
        for child in tmp_root.iterdir():
            if child.name.startswith(_TEMP_PREFIXES):
                total_bytes += _dir_size_bytes(child)
    except OSError:
        pass
    return round(total_bytes / (1024 * 1024), 2)


_ACTIVE_DIRS: dict[Path, int] = {}
_TEMP_LOCK = threading.Lock()


@contextmanager
def active_workspace(path: str | Path):
    """Pin a workspace until all concurrent producers and readers release it."""
    directory = Path(path).resolve()
    with _TEMP_LOCK:
        _ACTIVE_DIRS[directory] = _ACTIVE_DIRS.get(directory, 0) + 1
    try:
        yield directory
    finally:
        with _TEMP_LOCK:
            _ACTIVE_DIRS[directory] -= 1
            if not _ACTIVE_DIRS[directory]:
                del _ACTIVE_DIRS[directory]


def _evict_if_idle(path: Path) -> bool:
    with _TEMP_LOCK:
        if path.resolve() in _ACTIVE_DIRS or path.is_symlink():
            return False
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError:
            return False
        return True


def enforce_temp_cache_quota(max_mb: int = 1536, max_age_sec: int = 7200) -> dict[str, Any]:
    """Prune stale or over-quota temporary transcode/mux directories in /tmp."""
    tmp_root = Path(tempfile.gettempdir())
    now = time.time()
    candidates: list[tuple[float, int, Path]] = []
    removed = 0

    try:
        for child in tmp_root.iterdir():
            if not child.name.startswith(_TEMP_PREFIXES):
                continue
            try:
                mtime = child.stat().st_mtime
            except OSError:
                continue
            if now - mtime > max_age_sec:
                removed += int(_evict_if_idle(child))
            else:
                candidates.append((mtime, _dir_size_bytes(child), child))
    except OSError:
        pass

    candidates.sort(key=lambda t: t[0])  # oldest first
    total_bytes = sum(t[1] for t in candidates)
    quota_bytes = max_mb * 1024 * 1024
    while total_bytes > quota_bytes and candidates:
        _, sz, victim = candidates.pop(0)
        if _evict_if_idle(victim):
            total_bytes -= sz
            removed += 1

    return {"removed_entries": removed, "remaining_mb": round(max(0, total_bytes) / (1024 * 1024), 2)}

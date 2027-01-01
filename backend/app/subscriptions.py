"""Optional creator checks. Include before the static mount, behind OmniDownSecurityMiddleware."""
from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from contextlib import asynccontextmanager, contextmanager, suppress
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app import events as events_mod
from app import nas_library
from app import storage
from app.extractors import playlist
from app.sanitizer import detect_platform
from app.security import OmniDownSecurityMiddleware, is_auth_required, is_loopback_request

MAX_PROFILES = 20
PAGE_SIZE = 50
INTERVAL = 3600
COOLDOWN = 300
TIMEOUT = 90

# Restrict even platform subdomains and path components before invoking the extractor.
_PROFILES = {
    'douyin': r'(?:www\.)?douyin\.com/user/[\w-]+',
    'kuaishou': r'(?:www\.)?kuaishou\.com/profile/[\w-]+',
    'xiaohongshu': r'(?:www\.)?(?:xiaohongshu|rednote)\.com/user/profile/[\w-]+',
    'weibo': r'(?:(?:www\.)?weibo\.com|m\.weibo\.cn)/(?:u/\d+|n/[\w-]+)',
    'bilibili': r'space\.bilibili\.com/\d+(?:/(?:video|upload/video))?',
    'youtube': r'(?:www\.)?youtube\.com/(?:@[\w-]+|(?:channel|c|user)/[\w-]+)(?:/(?:videos|shorts|streams|featured))?',
}
_HOSTS = {
    'douyin': {'www.douyin.com', 'douyin.com'},
    'kuaishou': {'www.kuaishou.com', 'kuaishou.com'},
    'xiaohongshu': {'www.xiaohongshu.com', 'xiaohongshu.com', 'www.rednote.com', 'rednote.com'},
    'bilibili': {'www.bilibili.com', 'bilibili.com', 'm.bilibili.com'},
    'weibo': {'m.weibo.cn', 'weibo.com', 'www.weibo.com'},
    'youtube': {'www.youtube.com', 'youtube.com', 'youtu.be', 'm.youtube.com'},
}


def _profile(url: str) -> str:
    if isinstance(url, str) and len(url) <= 256 and re.fullmatch(r'https://[a-z.]+/[\w@/-]+', url, re.ASCII):
        site = detect_platform(url)
        if site in _PROFILES and re.fullmatch(_PROFILES[site] + '/?', url[8:], re.ASCII) and playlist.is_creator_profile_url(url):
            return url.removesuffix('/')
    raise HTTPException(400, '请填写不带参数的公开 HTTPS 博主主页')


def _work(profile: str, url: str) -> str | None:
    site = detect_platform(profile)
    if len(url) > 4096 or not re.fullmatch(r'https://[a-z.]+/[\x21-\x7e]+', url) or '\\' in url:
        return None
    parts = urlsplit(url)
    if parts.netloc not in _HOSTS[site] or detect_platform(url) != site:
        return None
    if site == 'youtube':
        if parts.netloc == 'youtu.be':
            match = re.fullmatch(r'/([\w-]{11})', parts.path)
        elif parts.path == '/watch':
            match = re.fullmatch(r'v=([\w-]{11})(?:&.*)?', parts.query)
        else:
            match = re.fullmatch(r'/(?:shorts|live)/([\w-]{11})', parts.path)
        return f'https://www.youtube.com/watch?v={match[1]}' if match else None
    if site == 'weibo':
        match = re.fullmatch(r'/(?:detail|status)/(\d{8,22})', parts.path)
        return f'https://m.weibo.cn/detail/{match[1]}' if match else None
    work = playlist._profile_work(profile, url)
    if not work:
        return None
    if site == 'bilibili':
        part = playlist.bilibili_part(parts.query)
        if part is None:
            return None
        return 'https://www.bilibili.com' + parts.path.rstrip('/') + (f'?p={part}' if part > 1 else '')
    if site == 'xiaohongshu':
        query = parse_qs(parts.query, keep_blank_values=True)
        ids = query.get('note_id', []) + query.get('noteId', [])
        if ids and (len(ids) != 1 or ids[0].lower() != work[0].lower()):
            return None
        return f'https://www.xiaohongshu.com/explore/{work[0].lower()}'
    return f'https://www.{site}.com{parts.path.rstrip("/")}'


def _now() -> int:
    return int(time.time())


@contextmanager
def _db():
    # Share storage's connection and lock. Never await or call archive helpers inside.
    with storage._DB_LOCK:
        conn = storage._get_conn()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('''CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT UNIQUE NOT NULL,
                paused INTEGER DEFAULT 0, started INTEGER, checked_at INTEGER,
                result TEXT DEFAULT 'waiting', added INTEGER DEFAULT 0, revision INTEGER DEFAULT 0,
                auto_nas INTEGER DEFAULT 0)''')
            cols = {row[1] for row in conn.execute("PRAGMA table_info(subscriptions)")}
            if 'auto_nas' not in cols:
                conn.execute('ALTER TABLE subscriptions ADD COLUMN auto_nas INTEGER DEFAULT 0')
            conn.execute('''CREATE TABLE IF NOT EXISTS subscription_works (
                profile INTEGER, url TEXT, pending INTEGER, PRIMARY KEY(profile, url))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS subscription_gate (
                id INTEGER PRIMARY KEY, next_start INTEGER, lease INTEGER)''')
            yield conn


def _get(conn, key):
    row = conn.execute('SELECT * FROM subscriptions WHERE id=?', (key,)).fetchone()
    if not row:
        raise HTTPException(404, '订阅不存在')
    return row


def list_profiles():
    with _db() as conn:
        rows = conn.execute('SELECT * FROM subscriptions ORDER BY id DESC').fetchall()
        items = conn.execute('SELECT profile,url FROM subscription_works WHERE pending=1 ORDER BY rowid DESC').fetchall()
    pending = {row['id']: [] for row in rows}
    archived = []
    for key, url in items:
        if storage.is_archived(detect_platform(url), url):
            archived.append((key, url))
        else:
            pending[key].append(url)
    if archived:
        with _db() as conn:
            conn.executemany('UPDATE subscription_works SET pending=0 WHERE profile=? AND url=?', archived)
    return [dict(id=r['id'], url=r['url'], paused=bool(r['paused']), auto_nas=bool(r['auto_nas']),
                 checked_at=r['checked_at'], result=r['result'], added=r['added'], pending=pending[r['id']],
                 next_at=None if r['paused'] else (r['started'] + INTERVAL if r['started'] is not None else _now()))
            for r in rows]


def create_profile(url):
    url = _profile(url)
    with _db() as conn:
        if conn.execute('SELECT count(*) FROM subscriptions').fetchone()[0] >= MAX_PROFILES:
            raise HTTPException(409, '订阅数量已达上限')
        try:
            return conn.execute('INSERT INTO subscriptions(url) VALUES (?)', (url,)).lastrowid
        except sqlite3.IntegrityError:
            raise HTTPException(409, '已订阅该主页') from None


def set_paused(key, paused):
    with _db() as conn:
        _get(conn, key)
        conn.execute('UPDATE subscriptions SET paused=?, revision=revision+1 WHERE id=? AND paused!=?',
                     (paused, key, paused))
    return {'paused': paused}


def set_auto_nas(key, enabled: bool):
    flag = 1 if enabled else 0
    with _db() as conn:
        _get(conn, key)
        conn.execute('UPDATE subscriptions SET auto_nas=? WHERE id=?', (flag, key))
    return {'auto_nas': bool(flag)}


def _validate_selection(conn, row, urls):
    profile = _profile(row['url'])
    if detect_platform(profile) != 'xiaohongshu' or any(_work(profile, url) != url for url in urls):
        raise HTTPException(400, '仅接受此订阅的待下载笔记')
    for url in urls:
        if not conn.execute('SELECT 1 FROM subscription_works WHERE profile=? AND url=? AND pending=1',
                            (row['id'], url)).fetchone():
            raise HTTPException(409, '待下载作品已变化，请更新列表后重新选择')


def _claim(key, now, selection=None):
    with _db() as conn:
        if key is None:
            row = conn.execute('''SELECT * FROM subscriptions WHERE paused=0 AND (started IS NULL OR started<=?)
                                  ORDER BY started,id LIMIT 1''', (now - INTERVAL,)).fetchone()
            if not row:
                return None
        else:
            row = _get(conn, key)
            if row['paused']:
                raise HTTPException(409, '请先恢复订阅')
        cooling = row['started'] is not None and row['started'] + COOLDOWN > now
        if selection is not None:
            _validate_selection(conn, row, selection)
            # Negative keys track manual link refreshes without moving the scheduled check.
            cooling = conn.execute('SELECT 1 FROM subscription_gate WHERE id=? AND next_start>?',
                                   (-key, now)).fetchone()
        gate = conn.execute('SELECT next_start,lease FROM subscription_gate WHERE id=1').fetchone()
        if (gate and max(gate) > now) or cooling:
            if key is None:
                return None
            raise HTTPException(429, '正在检查或请求过于频繁，请稍后再试')
        conn.execute('REPLACE INTO subscription_gate VALUES (1,?,?)', (now + 30, now + TIMEOUT + 30))
        if selection is None:
            conn.execute('UPDATE subscriptions SET started=? WHERE id=?', (now, row['id']))
        else:
            conn.execute('REPLACE INTO subscription_gate VALUES (?,?,0)', (-key, now + COOLDOWN))
        return row


async def check_due(key=None):
    """Claim one due profile globally, or a rate-limited manual refresh."""
    start = _now()
    row = _claim(key, start)
    if row is None:
        return False
    key = row['id']
    works = {}
    fresh_urls: dict[str, str] = {}
    try:
        profile = _profile(row['url'])
        site = detect_platform(profile)
        # Scheduled reads must never inherit the interactive user's account.
        response = await asyncio.wait_for(playlist.inspect_playlist(
            profile, anonymous=True, limit=PAGE_SIZE, skip_downloaded=False), TIMEOUT)
        if response.source_kind in ('profile', 'single'):
            profile_host = urlsplit(profile).netloc
            for entry in response.entries[:PAGE_SIZE]:
                url = _work(profile, entry.url)
                if url:
                    works[url] = works.get(url, False) or entry.already_downloaded or storage.is_archived(site, url)
                    safe_fresh = (
                        '#' not in entry.url
                        and (site != 'xiaohongshu' or urlsplit(entry.url).netloc == profile_host)
                    )
                    if safe_fresh and (url not in fresh_urls or 'xsec_token' in entry.url):
                        fresh_urls[url] = entry.url
    except Exception:
        works.clear()  # Never store external exceptions or partial results.
        fresh_urls.clear()
    newly_added: list[str] = []
    auto_nas_enabled = False
    profile_url = row['url']
    with _db() as conn:
        conn.execute('UPDATE subscription_gate SET lease=0 WHERE id=1 AND lease=?', (start + TIMEOUT + 30,))
        current = conn.execute('SELECT * FROM subscriptions WHERE id=? AND started=? AND revision=? AND paused=0',
                               (key, start, row['revision'])).fetchone()
        if not current:
            return False
        auto_nas_enabled = bool(current['auto_nas'])
        baseline = not conn.execute('SELECT 1 FROM subscription_works WHERE profile=? LIMIT 1', (key,)).fetchone()
        added = 0
        for url, archived in reversed(works.items()):
            pending = not baseline and not archived
            inserted = conn.execute('INSERT OR IGNORE INTO subscription_works VALUES (?,?,?)', (key, url, pending))
            if pending and inserted.rowcount:
                added += inserted.rowcount
                newly_added.append(url)
        result = 'failed' if not works else 'baseline' if baseline else 'ok'
        conn.execute('UPDATE subscriptions SET checked_at=?,result=?,added=? WHERE id=?', (_now(), result, added, key))
    if newly_added:
        events_mod.publish_event(
            'subscription_update',
            {'id': key, 'url': profile_url, 'added': len(newly_added), 'auto_nas': auto_nas_enabled},
        )
        if auto_nas_enabled:
            for canonical_url in newly_added[:10]:
                try:
                    nas_library.enqueue_nas_save(
                        nas_library.NasSaveRequest(
                            url=fresh_urls.get(canonical_url, canonical_url),
                            mode='direct',
                            anonymous=True,
                        )
                    )
                except Exception:
                    continue
    return True


async def _poll():
    while True:
        await asyncio.sleep(30)
        try:
            await check_due()
        except sqlite3.Error:
            continue


def _protected(app):
    return any(m.cls is OmniDownSecurityMiddleware for m in app.user_middleware)


def _sync_worker(app):
    if not hasattr(app.state, 'subscription_task'):
        return  # lifespan disabled
    with _db() as conn:
        active = conn.execute('SELECT 1 FROM subscriptions WHERE paused=0 LIMIT 1').fetchone()
    task = app.state.subscription_task
    if active and (task is None or task.done()):
        app.state.subscription_task = asyncio.create_task(_poll())
    elif not active and task is not None:
        task.cancel()
        app.state.subscription_task = None


@asynccontextmanager
async def _lifespan(app):
    app.state.subscription_task = None
    if _protected(app):
        _sync_worker(app)
    try:
        yield
    finally:
        task = app.state.subscription_task
        app.state.subscription_task = None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def _authorize(request: Request, response: Response):
    # The app middleware verifies the key and Origin. Treat persistence as host-sensitive.
    if not _protected(request.app):
        raise HTTPException(403, '未启用安全中间件')
    if not is_auth_required() and not is_loopback_request(request):
        raise HTTPException(403, '远程管理订阅需先设置服务访问密钥')
    response.headers['Cache-Control'] = 'no-store'


router = APIRouter(prefix='/api/v1/subscriptions', lifespan=_lifespan, dependencies=[Depends(_authorize)])
router.add_api_route('', list_profiles, methods=['GET'])


@router.post('', status_code=201)
async def create(request: Request):
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, '请求格式错误') from None
    if not isinstance(body, dict) or set(body) != {'url'}:
        raise HTTPException(400, '仅接受主页地址')
    key = create_profile(body['url'])
    _sync_worker(request.app)
    return {'id': key}


@router.post('/{key}/check')
async def refresh(key: int):
    if await check_due(key):
        for row in list_profiles():
            if row['id'] == key:
                return row
    raise HTTPException(409, '订阅已变更')


async def _fresh_links(profile, urls):
    response = await asyncio.wait_for(playlist.inspect_playlist(
        profile, anonymous=True, limit=PAGE_SIZE, skip_downloaded=False), TIMEOUT)
    found = {}
    if response.source_kind not in ('profile', 'single'):
        return found
    for entry in response.entries[:PAGE_SIZE]:
        url = entry.url
        safe = _work(profile, url)
        if (safe not in urls or entry.already_downloaded or '#' in url
                or urlsplit(url).netloc != urlsplit(profile).netloc):
            continue
        # Some extractors use a numeric playlist index instead of a note ID.
        if re.fullmatch('[0-9a-fA-F]{16,32}', entry.id or '') and safe.rsplit('/', 1)[1] != entry.id.lower():
            continue
        tokens = parse_qs(urlsplit(url).query, keep_blank_values=True).get('xsec_token')
        if tokens is not None and (len(tokens) != 1 or not tokens[0].strip()):
            continue
        if tokens or safe not in found:
            found[safe] = url
    return found


@router.post('/{key}/resolve')
async def resolve(key: int, request: Request):
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, '请求格式错误') from None
    urls = body.get('urls') if isinstance(body, dict) and set(body) == {'urls'} else None
    if (not isinstance(urls, list) or not 1 <= len(urls) <= PAGE_SIZE
            or not all(isinstance(url, str) and len(url) <= 128 for url in urls) or len(set(urls)) != len(urls)):
        raise HTTPException(400, '请选择 1 至 50 条不同的待下载笔记')
    start = _now()
    row = _claim(key, start, urls)
    try:
        links = await _fresh_links(row['url'], urls)
    except Exception:
        raise HTTPException(502, '暂时无法读取公开主页，请稍后重试') from None
    finally:
        with _db() as conn:
            conn.execute('UPDATE subscription_gate SET lease=0 WHERE id=1 AND lease=?', (start + TIMEOUT + 30,))
    with _db() as conn:
        current = _get(conn, key)
        if current['revision'] != row['revision']:
            raise HTTPException(409, '订阅已变更，请更新列表')
        _validate_selection(conn, current, urls)
    if any(url not in links or storage.is_archived('xiaohongshu', url) for url in urls):
        raise HTTPException(409, '未找到全部所选笔记，请更新列表或从博主主页复制分享链接')
    return {'urls': [links[url] for url in urls]}


@router.post('/{key}/pause')
async def pause(key: int, request: Request):
    result = set_paused(key, True)
    _sync_worker(request.app)
    return result


@router.post('/{key}/resume')
async def resume(key: int, request: Request):
    result = set_paused(key, False)
    _sync_worker(request.app)
    return result


@router.post('/{key}/auto-nas')
async def toggle_auto_nas(key: int, request: Request):
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, '请求格式错误') from None
    if not isinstance(body, dict) or set(body) != {'enabled'} or not isinstance(body['enabled'], bool):
        raise HTTPException(400, '请提供布尔字段 enabled')
    return set_auto_nas(key, body['enabled'])


@router.delete('/{key}')
async def cancel(key: int, request: Request):
    with _db() as conn:
        _get(conn, key)
        conn.execute('DELETE FROM subscription_gate WHERE id=?', (-key,))
        conn.execute('DELETE FROM subscription_works WHERE profile=?', (key,))
        conn.execute('DELETE FROM subscriptions WHERE id=?', (key,))
    _sync_worker(request.app)
    return {'deleted': True}

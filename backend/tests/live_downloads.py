"""Opt-in real downloads, separate from deterministic tests and the release workflow.

Run with `python -m pytest -q -s tests/live_downloads.py` in an isolated backend.
Public samples can expire or be region restricted. Never log media URLs or cookies.
"""
import asyncio
import io
import os
import subprocess
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from app import storage
from app.binaries import resolve_ffmpeg
from app.main import app

# Public, parameter-free pages. No user account, session headers or API keys.
SAMPLES = {
    'douyin': 'https://www.douyin.com/video/6950251282489675042',
    'xiaohongshu': 'https://www.xiaohongshu.com/explore/6411cf99000000001300b6d9',
    'kuaishou': 'https://www.kuaishou.com/short-video/3xzgftrr5zvdp7q',
    'weibo': 'https://m.weibo.cn/detail/4189191225395228',
    'bilibili': 'https://www.bilibili.com/video/BV12c2LzDEwF',
    'twitter_x': 'https://x.com/CTVJLaidlaw/status/1600649710662213632',
    # Keep the initial failures visible. Exercise a second public sample on
    # affected sites to distinguish an expired post from platform-wide errors.
    'bilibili_alt': 'https://www.bilibili.com/video/BV1ovJa6TEF2',
    'xiaohongshu_share': 'https://xhslink.com/o/1KKZx7hj7wC',
    'douyin_alt': 'https://www.douyin.com/video/7712805665609092367',
    'kuaishou_alt': 'https://www.kuaishou.com/short-video/3xwz4s2cwj8dyda',
}


def report(message):
    # Only call with fixture identifiers, counters or a fixed error category.
    print(message, flush=True)
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf8') as summary:
            print('-', message, file=summary)


async def probe_failed_stream(site, path):
    # Diagnose only after a failed full download, so probing cannot consume a
    # single-use link or turn a failed download into a passing sample.
    from app.proxy import _extract_token_from_url, store

    entry = store.get(_extract_token_from_url(path) or '')
    if not entry:
        return
    mode = 'HLS' if entry.is_hls or entry.target_url.partition('?')[0].endswith('.m3u8') else 'file'
    targets = [(mode, entry.target_url), ('audio', entry.audio_url_for_mux)]
    for label, url in targets:
        if not url:
            continue
        headers = {**entry.headers, 'Range': 'bytes=0-1023', 'Accept-Encoding': 'identity'}
        try:
            async with entry.client(timeout=12) as client:
                async with client.stream('GET', url, headers=headers) as response:
                    chunk = await anext(response.aiter_raw(chunk_size=1024), b'')
                    report(f'{site} post-failure {label} probe HTTP {response.status_code}, {len(chunk)} bytes')
        except httpx.TimeoutException:
            report(f'{site} post-failure {label} probe timed out')
        except (httpx.HTTPError, ValueError):
            report(f'{site} post-failure {label} probe unavailable')


@pytest.fixture
def anonymous(tmp_path, monkeypatch):
    monkeypatch.setenv('OMNIDOWN_DATA_DIR', str(tmp_path))
    storage.reset_db_connection_for_tests()
    try:
        with TestClient(app, follow_redirects=False) as client:
            yield client
    finally:
        storage.reset_db_connection_for_tests()


@pytest.mark.live
@pytest.mark.parametrize('site', SAMPLES)
def test_download_and_decode(site, anonymous, tmp_path):
    report(f'{site} extracting')
    res = anonymous.post('/api/v1/extract', json={'text': SAMPLES[site], 'check_sponsorblock': False})
    assert res.status_code == 200
    items = res.json()['items']
    if len(items) != 1:
        errors = res.json()['errors']
        reason = errors[0]['error'].lower() if errors else ''
        # Extractors prepend help text mentioning login even for unrelated failures.
        reason = reason.partition('）：')[-1] if '）：' in reason else reason
        categories = ('private/reserved', '403', '404', '412', '429', '352', 'timeout', 'timed out',
                      'rate limit', 'initial state', 'restricted', 'not available', 'unsupported url',
                      'no downloadable', 'no video formats', 'cookie', 'login', '登录', '验证码', 'extractor')
        category = next((s for s in categories if s in reason), 'unavailable')
        report(f'{site} extraction failed ({category})')
        pytest.fail(f'{site} extraction failed ({category})', pytrace=False)
    item = items[0]
    video = next((v for v in item['variants'] if not v['is_audio_only']), None)
    path = video['download_url'] if video else item.get('zip_download_url')
    if not path or not path.startswith(('/api/v1/stream?', '/api/v1/zip?')):
        pytest.fail(f'{site} no video or gallery output', pytrace=False)
    kind = 'video' if video else 'gallery'
    report(f'{site} extracted {kind}')
    response = anonymous.get(path)
    if response.status_code != 200:
        category = f'HTTP {response.status_code}'
        if response.status_code == 504 and b'FFmpeg processing timed out' in response.content:
            category += ', FFmpeg timeout'
        report(f'{site} download failed ({category})')
        if video and response.status_code == 504:
            asyncio.run(probe_failed_stream(site, path))
        pytest.fail(f'{site} download failed ({category})', pytrace=False)
    data = response.content
    size = len(data)
    report(f'{site} received {size} bytes, validating {kind}')
    assert size > 0
    if 'content-length' in response.headers:
        assert size == int(response.headers['content-length'])
    if video:
        output = tmp_path / 'download.bin'
        output.write_bytes(data)
        # Decode the entire video track. No network or external media references.
        cmd = [resolve_ffmpeg(), '-nostdin', '-v', 'error', '-xerror', '-abort_on', 'empty_output',
               '-protocol_whitelist', 'file', '-i', str(output), '-map', '0:V:0', '-an', '-f', 'null', '-']
        result = subprocess.run(cmd, timeout=180, capture_output=True)
        assert result.returncode == 0
    else:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            assert archive.testzip() is None
            assert len(archive.infolist()) == sum(1 + bool(g['live_video_url']) for g in item['gallery'])
    report(f'{site} downloaded and validated {size} bytes')

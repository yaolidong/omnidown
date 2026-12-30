"""Opt-in real downloads, separate from deterministic tests and the release workflow.

Run with `python -m pytest -q -s tests/live_downloads.py` in an isolated backend.
Public samples can expire or be region restricted. Never log media URLs or cookies.
"""
import io
import subprocess
import zipfile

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
}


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
    res = anonymous.post('/api/v1/extract', json={'text': SAMPLES[site], 'check_sponsorblock': False})
    assert res.status_code == 200
    items = res.json()['items']
    if len(items) != 1:
        errors = res.json()['errors']
        reason = errors[0]['error'].lower() if errors else ''
        category = next((s for s in ('private/reserved', '403', '404', '429', 'timeout', 'cookie', 'login', '登录', '验证码')
                         if s in reason), 'unavailable')
        pytest.fail(f'{site} extraction failed ({category})', pytrace=False)
    item = items[0]
    video = next((v for v in item['variants'] if not v['is_audio_only']), None)
    path = video['download_url'] if video else item.get('zip_download_url')
    if not path or not path.startswith(('/api/v1/stream?', '/api/v1/zip?')):
        pytest.fail(f'{site} no video or gallery output', pytrace=False)
    print(f'{site} extracted', flush=True)
    response = anonymous.get(path)
    assert response.status_code == 200
    data = response.content
    size = len(data)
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
    print(f'{site} downloaded and validated {size} bytes', flush=True)

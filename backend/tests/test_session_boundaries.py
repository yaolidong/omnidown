import logging
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import cookies, security
from app.main import app

client = TestClient(app)


def test_cancellation_has_independent_bounded_quota(monkeypatch):
    monkeypatch.setenv('OMNIDOWN_RATE_LIMIT_PER_MIN', '5')
    security.reset_rate_limiter_for_tests()
    try:
        for _ in range(5):
            assert client.post('/api/v1/jobs', json={}).status_code == 422
        assert client.post('/api/v1/jobs', json={}).status_code == 429
        for _ in range(5):
            assert client.delete('/api/v1/jobs/missing').status_code == 404
        assert client.delete('/api/v1/jobs/missing').status_code == 429
        assert client.get('/api/v1/jobs/missing').status_code == 404
    finally:
        security.reset_rate_limiter_for_tests()


def test_access_log_keeps_route_and_status_but_no_query():
    from uvicorn.logging import AccessFormatter
    logger = logging.getLogger('uvicorn.access')
    record = logger.makeRecord(logger.name, logging.INFO, '', 1, '%s - "%s %s HTTP/%s" %d',
                               ('127.0.0.1:123', 'GET', '/api/v1/stream?token=fixture&ticket=one&filename=private', '1.1', 200), None)
    assert logger.filter(record)
    rendered = AccessFormatter('%(request_line)s %(status_code)s', use_colors=False).format(record)
    assert 'GET /api/v1/stream HTTP/1.1' in rendered and '200' in rendered
    assert 'fixture' not in rendered and 'private' not in rendered and 'ticket' not in rendered


def test_scope_less_platform_cookies_are_not_persisted_or_imported(monkeypatch, tmp_path):
    monkeypatch.setenv('OMNIDOWN_DATA_DIR', str(tmp_path))
    resp = client.post('/api/v1/settings/cookies', json={'platform': 'universal', 'cookie': 'example=testing'})
    assert resp.status_code == 400
    with patch('yt_dlp.cookies.extract_cookies_from_browser', return_value=[
        SimpleNamespace(domain='vimeo.com', name='example', value='one'),
        SimpleNamespace(domain='example.com', name='example', value='two'),
        SimpleNamespace(domain='google.com', name='SID', value='do-not-capture'),
    ]):
        result = client.post('/api/v1/settings/browser-cookies/import', json={'browser':'chrome'}).json()
    assert result['total_platforms_imported'] == 0
    assert not cookies._cookie_file().exists()
    cookies._write_raw({'universal':'example=legacy', 'weibo':'existing=private'})
    status = cookies.list_cookie_status()
    assert not status['universal']['configured']
    assert 'exis' not in status['weibo']['preview'] and 'vate' not in status['weibo']['preview']
    assert cookies.get_cookie('universal', {'universal':'example=once'}) == 'example=once'


def test_bilibili_and_youtube_are_domain_scoped_and_isolated(monkeypatch, tmp_path):
    from pathlib import Path

    monkeypatch.setenv('OMNIDOWN_DATA_DIR', str(tmp_path))
    with patch('yt_dlp.cookies.extract_cookies_from_browser', return_value=[
        SimpleNamespace(domain='.bilibili.com', name='SESSDATA', value='bili-secret'),
        SimpleNamespace(domain='.youtube.com', name='__Secure-1PSID', value='yt-secret'),
        SimpleNamespace(domain='.google.com', name='HSID', value='google-secret'),
        SimpleNamespace(domain='.vimeo.com', name='vuid', value='vimeo-secret'),
    ]):
        result = client.post('/api/v1/settings/browser-cookies/import', json={'browser': 'chrome'}).json()

    assert result['total_platforms_imported'] == 2
    assert result['cookies']['bilibili']['configured'] is True
    assert result['cookies']['youtube']['configured'] is True
    assert result['cookies']['universal']['configured'] is False
    assert cookies.get_cookie('bilibili') == 'SESSDATA=bili-secret'
    assert cookies.get_cookie('youtube') == '__Secure-1PSID=yt-secret'
    assert cookies.get_cookie('universal') is None
    assert 'google-secret' not in (cookies.get_cookie('youtube') or '')

    # Shortlinks must write Netscape cookies for canonical target domains, not shortlink hosts.
    bili_domains = cookies.cookie_domains_for('bilibili', 'https://b23.tv/abc123')
    assert bili_domains == ('bilibili.com',)
    yt_domains = cookies.cookie_domains_for('youtube', 'https://youtu.be/dQw4w9WgXcQ')
    assert yt_domains == ('youtube.com',)
    ck_path = cookies.write_netscape_cookie_tempfile('SESSDATA=bili-secret', bili_domains)
    try:
        content = Path(ck_path).read_text(encoding='utf-8')
        assert '.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tbili-secret' in content
        assert 'b23.tv' not in content
    finally:
        Path(ck_path).unlink(missing_ok=True)

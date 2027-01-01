import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from playwright.async_api import BrowserType, Error

from app import diagnostics
from app.main import app


@pytest.mark.parametrize('available', ['chromium', None, 'chrome', 'msedge', 'missing'])
def test_sniff_and_diagnostics_share_sandboxed_channels(monkeypatch, available, tmp_path):
    attempts = []
    browser = AsyncMock()
    context = browser.new_context.return_value
    page = context.new_page.return_value
    page.url = 'https://93.184.216.34/'
    page.on = lambda *args: None
    page.remove_listener = lambda *args: None
    page.title.return_value = 'Fixture'
    page.evaluate.return_value = [page.url + 'clip.mp4']
    proxy = {'server': 'http://127.0.0.1:8888'}
    monkeypatch.setattr('app.sanitizer.playwright_proxy_config', lambda: proxy)
    monkeypatch.setattr('tempfile.tempdir', str(tmp_path))

    async def launch(self, **kwargs):
        attempts.append(kwargs)
        channel = kwargs.get('channel')
        if channel != available:
            if channel in ('chrome', 'msedge'):
                raise Error(f"BrowserType.launch: Chromium distribution '{channel}' is not found at /private/secret")
            raise Error("Executable doesn't exist at /private/secret\nCall log: token")
        return browser

    monkeypatch.setattr(BrowserType, 'launch', launch)
    order = ['chromium', None, 'chrome', 'msedge']
    expected = order if available == 'missing' else order[:order.index(available) + 1]
    assert asyncio.run(diagnostics._has_chromium()) is (available != 'missing')
    assert [kw.get('channel') for kw in attempts] == expected
    attempts.clear()
    response = TestClient(app).post('/api/v1/uge/sniff', json={'url': page.url, 'mobile': True, 'wait_ms': 500})
    assert [kw.get('channel') for kw in attempts] == expected
    for kwargs in attempts:
        assert kwargs == dict(headless=True, chromium_sandbox=True, proxy=proxy, channel=kwargs.get('channel'))
    if available == 'missing':
        assert response.status_code == 503
        detail = response.json()['detail']
        assert all(word in detail for word in ('Chrome', 'Edge', 'Chromium', '安装'))
        assert not any(word in detail for word in ('/private', 'Call log', 'token'))
    else:
        assert response.status_code == 200
        assert response.json()['extractor_engine'] == 'uge_playwright_sniffer'
        assert browser.close.await_count == 2
        assert 'storage_state' not in browser.new_context.call_args.kwargs
        assert browser.new_context.call_args.kwargs['is_mobile']
        context.route.assert_awaited_once()
        page.goto.assert_awaited_once_with(page.url, wait_until='domcontentloaded', timeout=16000)
        page.wait_for_timeout.assert_awaited_once_with(500)


@pytest.mark.parametrize('site', ['douyin', 'xiaohongshu'])
async def test_detail_fallbacks_use_isolated_chrome_without_a_managed_browser(monkeypatch, site):
    from app.extractors import douyin, xiaohongshu
    browser = AsyncMock()
    ctx = browser.new_context.return_value
    page = ctx.new_page.return_value
    page.url = 'https://93.184.216.34/player'
    page.on = lambda *_: None
    page.evaluate.return_value = None
    attempts = []

    async def launch(self, **kwargs):
        attempts.append(kwargs.get('channel'))
        if kwargs.get('channel') != 'chrome':
            raise Error("Executable doesn't exist at /private/fixture")
        assert kwargs['chromium_sandbox'] is True
        return browser

    monkeypatch.setattr(BrowserType, 'launch', launch)
    extractor = douyin if site == 'douyin' else xiaohongshu
    assert await extractor._tier2_playwright(page.url, page.url, None) is None
    assert attempts == ['chromium', None, 'chrome']
    assert browser.new_context.call_args.kwargs['service_workers'] == 'block'
    browser.close.assert_awaited_once()


def test_root_launch_failure_explains_container_requirements_without_exposing_log(monkeypatch):
    launch = AsyncMock(side_effect=Error('BrowserType.launch: process closed\nRunning as root without --no-sandbox is not supported. /private/fixture'))
    monkeypatch.setattr(BrowserType, 'launch', launch)
    response = TestClient(app).post('/api/v1/uge/sniff', json={'url': 'https://93.184.216.34/'})
    launch.assert_awaited_once()
    assert response.status_code == 503
    assert '非 root' in response.text and '沙箱' in response.text
    assert 'fixture' not in response.text and '--no-sandbox' not in response.text


def test_launch_failure_is_private_and_does_not_retry_without_sandbox(monkeypatch):
    launch = AsyncMock(side_effect=Error('Sandbox failed /private/secret\nCall log: token'))
    monkeypatch.setattr(BrowserType, 'launch', launch)
    client = TestClient(app)
    assert client.post('/api/v1/uge/sniff', json={'url': 'http://127.0.0.1/'}).status_code == 400
    launch.assert_not_awaited()
    response = client.post('/api/v1/uge/sniff', json={'url': 'https://93.184.216.34/'})
    launch.assert_awaited_once()
    assert response.status_code == 502
    assert 'secret' not in response.text and 'Call log' not in response.text

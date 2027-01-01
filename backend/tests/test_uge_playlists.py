"""Isolated rendered page with a master, alternate audio, segments and unrelated media."""
import os
import shutil
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.async_api import BrowserContext, BrowserType

from app import accelerator, proxy
from app.extractors.uge_sniffer import sniff_webpage_media
from app.main import app


ORIGIN = 'https://93.184.216.34'


def entries(variants):
    return [proxy.store.get(proxy._extract_token_from_url(v['download_url'])) for v in variants]


def test_selected_full_videos_survive_import_even_without_extension():
    streams = [ORIGIN + '/play?id=1', ORIGIN + '/part1.mp4', ORIGIN + '/segment1.mp4']
    res = TestClient(app).post('/api/v1/uge/import', json={'page_url': ORIGIN + '/watch', 'streams': streams})
    assert res.status_code == 200
    assert [e.target_url for e in entries(res.json()['variants'])] == streams[:2]


async def test_signed_page_referer_stays_on_origin_across_redirects_and_tools():
    headers = {'Referer': ORIGIN + '/watch?ticket=fixture#private', 'Cookie': 'test-only'}
    seen = []
    def serve(req):
        seen.append((req.headers.get('referer'), req.headers.get('cookie')))
        if req.url.host == '93.184.216.34':
            return httpx.Response(302, headers={'Location': 'https://93.184.216.35/play'})
        return httpx.Response(200, content=b'data')
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve), follow_redirects=True,
                                 event_hooks=accelerator.scoped_headers(ORIGIN, headers)) as client:
        await client.get(ORIGIN + '/master.m3u8', headers=headers)
    assert seen == [(headers['Referer'], 'test-only'), (ORIGIN + '/', None)]
    assert proxy._ffmpeg_headers_arg(headers) == 'Referer: ' + ORIGIN + '/\r\n'
    assert 'fixture' not in proxy._ffmpeg_headers_arg({'referer': 'https://fixture:private@example.org/watch'})


@pytest.mark.parametrize('blocked', [False, True])
async def test_hls_rendition_fallback_is_scoped_and_preserves_failure(tmp_path, monkeypatch, blocked):
    seen = []
    def serve(req):
        seen.append(req.url.path)
        if req.url.path == '/master':
            return httpx.Response(200, text='#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=500\nhttps://93.184.216.35/sd\n'
                                  '#EXT-X-STREAM-INF:BANDWIDTH=2200\nhd\n')
        if req.url.path == '/hd':
            return httpx.Response(403)
        assert req.headers.get('referer') == ORIGIN + '/'
        assert 'cookie' not in req.headers
        if req.url.path == '/sd':
            if blocked:
                return httpx.Response(403)
            return httpx.Response(200, text='#EXTM3U\n#EXTINF:1,\nmedia.ts\n#EXT-X-ENDLIST\n')
        return httpx.Response(200, content=b'checked-media')
    monkeypatch.setattr(accelerator, 'build_safe_async_client', lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(serve), **kwargs))
    work = accelerator.concurrent_hls_prefetch_ts(ORIGIN + '/master', {
        'Referer': ORIGIN + '/watch?ticket=fixture', 'Cookie': 'test-only'}, str(tmp_path))
    if blocked:
        with pytest.raises(accelerator.MediaError):
            await work
        assert not list(tmp_path.iterdir())
    else:
        assert Path(await work).read_bytes() == b'checked-media'
    assert seen == ['/master', '/hd', '/sd'] + ([] if blocked else ['/media.ts'])


def test_import_selected_extensionless_hls_keeps_order_and_legacy_import():
    body = {'page_url': ORIGIN + '/watch', 'streams': [ORIGIN + '/direct.mp4', ORIGIN + '/play?sig=abc']}
    client = TestClient(app)
    old = client.post('/api/v1/uge/import', json=body)
    assert old.status_code == 200
    assert [e.is_hls for e in entries(old.json()['variants'])] == [False, False]
    response = client.post('/api/v1/uge/import', json={**body, 'hls_indices': [1]})
    assert response.status_code == 200
    variants = response.json()['variants']
    assert [e.is_hls for e in entries(variants)] == [False, True]
    assert [e.target_url for e in entries(variants)] == body['streams']
    assert [v['quality'] for v in variants] == ['Direct', 'HLS']
    for invalid in ([-1], [2], [True], ['1']):
        assert client.post('/api/v1/uge/import', json={**body, 'hls_indices': invalid}).status_code in (400, 422)


@pytest.fixture
def offline_chrome(monkeypatch, tmp_path):
    monkeypatch.setattr('tempfile.tempdir', str(tmp_path))
    launch = BrowserType.launch
    open_page = BrowserContext.new_page
    responses = {}
    requests = []
    mac = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
    chrome = os.getenv('CHROME_BIN') or shutil.which('google-chrome')
    if not chrome and Path(mac).is_file():
        chrome = mac

    async def launch_browser(self, **kwargs):
        if chrome:
            kwargs.pop('channel', None)
            kwargs['executable_path'] = chrome
        elif not Path(self.executable_path).is_file() and not os.getenv('CI'):
            pytest.skip('Chromium unavailable')
        return await launch(self, **kwargs)

    async def new_page(self):
        page = await open_page(self)

        async def respond(route):
            url = route.request.url
            requests.append(url)
            if url not in responses:
                return await route.abort()
            status, mime, body = responses[url]
            await route.fulfill(status=status, content_type=mime, body=body,
                                headers={'content-length': str(len(body.encode()))})

        await page.route('**/*', respond)
        return page

    monkeypatch.setattr(BrowserType, 'launch', launch_browser)
    monkeypatch.setattr(BrowserContext, 'new_page', new_page)
    return responses, requests


async def test_rendered_player_groups_master_without_dropping_independent_streams(offline_chrome):
    responses, requests = offline_chrome
    hls = 'application/vnd.apple.mpegurl'
    playlist = '#EXTM3U\n#EXTINF:4,\nchunk-1.ts\n#EXT-X-ENDLIST\n'
    # The player requests renditions first. The master itself deliberately has no suffix.
    resources = {
        '/media/hd.m3u8?profile=1': (200, hls, playlist),
        '/media/audio.m3u8': (200, hls, playlist),
        '/media/master?sig=abc': (200, hls, '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI="audio.m3u8"\n'
                                  '#EXT-X-STREAM-INF:BANDWIDTH=1200000,AUDIO="a"\nhd.m3u8?profile=1\n'),
        '/media/chunk-1.ts': (200, 'video/mp2t', 'x' * 9000),
        '/media/init.mp4': (200, 'video/mp4', 'x' * 9000),
        '/media/video.m4s': (200, 'video/mp4', 'x' * 9000),
        '/media/stream.mpd': (200, 'application/dash+xml', 'x' * 9000),
        '/media/not-a-video.mp4': (200, 'text/html', 'x' * 9000),
        '/error.m3u8': (404, hls, 'not found'),
        '/login.m3u8': (200, 'text/html', '<html>sign in</html>'),
        '/ads/banner.mp4': (200, 'video/mp4', 'x' * 9000),
        '/other/master.m3u8': (200, hls, playlist),
        '/other/movie.mp4': (200, 'video/mp4', 'x' * 10000),
    }
    responses.update({ORIGIN + path: body for path, body in resources.items()})
    page = ORIGIN + '/watch'
    responses[page] = (200, 'text/html', '''<title>Player</title>
        <meta property="og:video" content="https://93.184.216.34/error.m3u8">
        <script>Promise.all(%s.map(u => fetch(u).then(r => r.text())))</script>''' % list(resources))
    result = await sniff_webpage_media(page, wait_ms=700)
    assert set(requests).issuperset(responses)
    variants = result.model_dump()['variants']
    recorded = {e.target_url: (e.is_hls, v['filesize']) for e, v in zip(entries(variants), variants)}
    assert recorded == {
        ORIGIN + '/media/master?sig=abc': (True, None),
        ORIGIN + '/other/master.m3u8': (True, None),
        ORIGIN + '/other/movie.mp4': (False, 10000),
    }
    assert len(variants) == 3


async def test_page_redirect_cannot_rebind_saved_credentials(offline_chrome, monkeypatch):
    responses, requests = offline_chrome
    start = ORIGIN + '/watch'
    other = 'https://93.184.216.35/player'
    responses[start] = (200, 'text/html', '<script>location.replace("' + other + '")</script>')
    responses[other] = (200, 'text/html', '<meta property="og:video" content="' + other + '.mp4">')
    monkeypatch.setattr('app.extractors.uge_sniffer.get_cookie', lambda *args: 'session=test-only')
    media = await sniff_webpage_media(start, wait_ms=700)
    assert other in requests
    [entry] = entries(media.model_dump()['variants'])
    assert entry.target_url == other + '.mp4'
    assert 'cookie' not in {k.lower() for k in entry.headers}

"""Run the shipped popup and injected function in an isolated, offline Chrome."""
import os
import shutil
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright


EXT = Path(__file__).resolve().parents[2] / 'browser_extension'
CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
SERVER = 'https://service.test'
MEDIA = 'https://cdn.test/movie.mp4?token=private'


@pytest.fixture(scope='module')
def browser():
    with sync_playwright() as playwright:
        exe = os.getenv('CHROME_BIN') or shutil.which('google-chrome')
        if not exe and Path(CHROME).is_file():
            exe = CHROME
        if not exe and not Path(playwright.chromium.executable_path).is_file() and not os.getenv('CI'):
            pytest.skip('Chromium unavailable')
        instance = playwright.chromium.launch(
            executable_path=exe, headless=True,
            args=['--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND'],
        )
        yield instance
        instance.close()


@pytest.fixture
def popup(browser):
    context = browser.new_context(service_workers='block', viewport={'width': 360, 'height': 600})
    posts = []
    errors = []

    def route(r):
        url = r.request.url
        if url == SERVER + '/api/v1/health':
            r.fulfill(json={'version': 'test'})
        elif url == SERVER + '/api/v1/uge/import':
            posts.append((r.request.headers, r.request.post_data_json))
            r.fulfill(json={'title': '已导入', 'variants': []})
        elif url == SERVER + '/watch?page=secret':
            r.fulfill(content_type='text/html', body='<title>Example</title>')
        elif url in [SERVER + '/' + f for f in ('popup.html', 'popup.css', 'popup.js', 'icons/icon-48.png')]:
            r.fulfill(path=EXT / url.split('/', 3)[3])
        else:
            errors.append(url)
            r.abort()

    context.route('**/*', route)
    p = context.new_page()
    p.on('pageerror', lambda e: errors.append(str(e)))
    p.set_default_timeout(2500)
    p.add_init_script('''
      window.saved = {serverUrl: location.origin};
      window.session = {access: {server: location.origin, key: 'fixture'}};
      window.tab = {id: 7, url: location.origin + '/watch?page=secret'};
      window.messages = [];
      const storage = obj => ({get: async () => structuredClone(obj), remove: async () => {},
                               set: async change => Object.assign(obj, change)});
      Object.assign(window.chrome, {
        storage: {local: storage(saved), session: storage(session)},
        tabs: {query: async () => [structuredClone(tab)],
               onUpdated: {addListener: fn => window.tabUpdated = fn}},
        scripting: {executeScript: async ({func}) => [{documentId: 'doc',
          result: frames[0].eval('(' + func.toString() + ')()')}]},
        runtime: {sendMessage: async msg => {
          messages.push(msg);
          if (window.hold) await new Promise(resolve => window.resumeCapture = resolve);
          return {ok: true, cookie: 'test=only'};
        }}
      });
    ''')
    try:
        p.goto(SERVER + '/popup.html')
        p.wait_for_selector('#status-line.ok')
        p.evaluate('''() => new Promise(resolve => {
          const frame = document.createElement('iframe');
          frame.hidden = true; frame.src = tab.url; frame.onload = () => resolve(true);
          document.body.append(frame);
        })''')
        yield p, posts
    finally:
        context.close()
        assert not errors


def sniff(p, urls, dom='', *, current=None, playing=True):
    p.evaluate('''([urls, html, current, playing]) => {
      const w = frames[0];
      w.document.body.innerHTML = html;
      if (current) {
        const video = w.document.createElement('video');
        Object.defineProperties(video, {
          currentSrc: {value: current}, paused: {value: !playing}, readyState: {value: playing ? 4 : 0},
        });
        w.document.body.prepend(video);
      }
      w.performance.getEntriesByType = () => urls.map(u => typeof u === 'string' ? {name:u} : u);
    }''', [urls, dom, current, playing])
    p.click('#btn-sniff')
    p.wait_for_selector('#btn-sniff:enabled')


def test_many_local_then_exactly_forty(popup):
    p, posts = popup
    urls = [f'https://cdn.test/{i}.mp4?token=private' for i in range(45)]
    p.click('.toggle-row')
    sniff(p, urls)
    assert not posts and not p.evaluate('messages')
    boxes = p.locator('#candidates input')
    assert boxes.count() == 45 and p.is_disabled('#btn-import')
    assert 'private' not in p.inner_text('body') and 'page=secret' not in p.inner_text('body')
    boxes.evaluate_all('els => els.slice(5).forEach(el => el.click())')
    assert boxes.first.is_disabled()
    boxes.last.uncheck()
    boxes.first.check()
    p.evaluate('''() => {const b=document.querySelector('#btn-import'); b.click(); b.click()}''')
    p.wait_for_selector('#result-box .res-title')
    assert len(posts) == 1
    headers, body = posts[0]
    assert headers['x-omnidown-key'] == 'fixture'
    assert body['streams'] == urls[:1] + urls[5:44]
    assert body['cookie'] == 'test=only' and not p.is_checked('#chk-auto-cookie')
    assert p.evaluate('messages') == [{'type': 'OMNIDOWN_CAPTURE_COOKIES', 'url': body['page_url'],
                                      'grant': {'url': body['page_url'], 'server': SERVER}}]
    assert 'private' not in p.evaluate('JSON.stringify([saved, session])')


def test_sources_and_filters(popup):
    p, posts = popup
    playlist = 'https://live.test/play?sig=private'
    network = 'https://live.test/manifest?format=m3u8'
    bad = ['s.ts', 'a.m4s', 'clip.mpd', 'ads/ad.mp4', 'segment-1.mp4', 'init.mp4',
           'error.html?next=.mp4', 'chunk_2.m4a', 'unknown', 'stats/pixel.mp4']
    sniff(p, [MEDIA + '#t=2', network, 'https://ads.test/ad.mp4', 'https://doubleclick.net/x.mp4',
              'ftp://cdn.test/v.mp4', 'https://cdn.test/bad.mp4?segment=2',
              {'name': 'https://cdn.test/404.mp4', 'responseStatus': 404},
              {'name': 'https://cdn.test/login.mp4', 'contentType': 'text/html'},
              *[{'name': 'https://cdn.test/' + x, 'initiatorType': 'video'} for x in bad]],
          f'<video preload="none" src="{MEDIA}"></video><video preload="none"><source src="{playlist}" '
          'type="application/vnd.apple.mpegurl"></video>')
    rows = p.locator('#candidates label').all_inner_texts()
    assert len(rows) == 3 and 'cdn.test' in rows[0] and 'MP4' in rows[0]
    assert all('HLS' in row for row in rows[1:])
    p.locator('#candidates input').nth(1).check()
    p.click('#btn-import')
    p.wait_for_selector('#result-box .res-title')
    assert posts[0][1]['streams'] == [playlist] and posts[0][1]['cookie'] is None
    assert posts[0][1]['hls_indices'] == [0]  # indices refer to the selected subset only
    assert not p.evaluate('messages')


def test_extensionless_and_ambiguous_resources(popup):
    p, posts = popup
    sniff(p, [MEDIA, 'https://live.test/hls/playlist?sig=private',
              {'name': 'https://live.test/play', 'contentType': 'application/x-mpegURL'},
              'https://live.test/segment-1.m4s?format=hls', 'https://live.test/manifest.mpd?type=hls',
              'https://live.test/manifest?format=mpd', 'https://live.test/chunk-123.mp4',
              'https://live.test/playlist.m3u8/00001.mp4',
              {'name': 'https://live.test/unknown', 'initiatorType': 'audio'}])
    rows = p.locator('#candidates label').all_inner_texts()
    assert len(rows) == 3 and 'playlist' in rows[1] and 'HLS' in rows[1] and 'HLS' in rows[2]
    assert not posts


@pytest.mark.parametrize('change', ['reload', 'server', 'key'])
def test_discard_before_send(popup, change):
    p, posts = popup
    sniff(p, [MEDIA, 'https://cdn.test/live.m3u8'])
    p.locator('#candidates input').first.check()
    p.click('.toggle-row')
    if change == 'reload':
        p.evaluate("tabUpdated(7, {status:'loading'})")
    else:
        p.click('.settings-summary')
        p.fill('#input-server' if change == 'server' else '#input-api-key', 'https://other.test')
    assert p.is_hidden('#picker') and not p.is_checked('#chk-auto-cookie')
    p.evaluate("document.querySelector('#btn-import').click()")
    assert not posts and not p.evaluate('messages')


def test_revoke_before_import_and_save_new_key(popup):
    p, posts = popup
    p.click('.toggle-row')
    sniff(p, [MEDIA, 'https://cdn.test/live.m3u8'])
    p.locator('#candidates input').last.check()
    p.click('.toggle-row')
    p.click('#btn-import')
    p.wait_for_selector('#result-box .res-title')
    assert posts[0][1]['cookie'] is None and not p.evaluate('messages')
    assert posts[0][1]['streams'] == ['https://cdn.test/live.m3u8']
    p.click('.toggle-row')
    p.click('.settings-summary')
    p.fill('#input-api-key', 'replacement')
    sniff(p, [MEDIA])
    assert len(posts) == 1 and not p.evaluate('messages')
    p.click('#btn-save-server')
    p.wait_for_selector('#btn-save-server:enabled')
    sniff(p, [MEDIA])
    assert len(posts) == 2 and posts[1][0]['x-omnidown-key'] == 'replacement'
    assert posts[1][1]['cookie'] is None and not p.evaluate('messages')


@pytest.mark.parametrize('path,mime,playing,format_label', [
    ('/play?id=1', 'Video/MP4; codecs="avc1"', True, 'MP4'),
    ('/Play?Sig=AbC', 'VIDEO/WebM', False, 'WEBM'),
    ('/watchStream', '', True, '视频'),
    ('/part1.mp4', '', True, 'MP4'),
    ('/Part1.MP4?Sig=AbC', 'video/mp4', False, 'MP4'),
    ('/Live', 'application/vnd.apple.mpegurl', True, 'HLS'),
])
def test_current_video_with_preview(popup, path, mime, playing, format_label):
    p, posts = popup
    url = SERVER + path
    sniff(p, [SERVER + '/preview.mp4', {'name': url, 'contentType': mime},
              SERVER + '/part2.mp4'], current=path, playing=playing)
    assert not posts
    rows = p.locator('#candidates label').all_inner_texts()
    assert len(rows) == 2 and 'video' in rows[0] and format_label in rows[0]
    assert 'preview.mp4' in rows[1] and 'Sig=' not in rows[0]
    p.locator('#candidates input').first.check()
    p.click('#btn-import')
    p.wait_for_selector('#result-box .res-title')
    assert len(posts) == 1 and posts[0][1]['streams'] == [url]
    assert posts[0][1]['hls_indices'] == ([0] if format_label == 'HLS' else [])


@pytest.mark.parametrize('path,mime', [('/unknown', ''), ('/a.ts', 'video/mp4'),
    ('/a.m4s', 'video/mp4'), ('/init.mp4', 'video/mp4'), ('/ads/part1.mp4', 'video/mp4'),
    ('/play', 'video/mp2t'), ('/failed', 'text/html'), ('blob:https://service.test/id', '')])
def test_unresolved_video_never_auto_sends_preview(popup, path, mime):
    p, posts = popup
    p.click('.toggle-row')
    sniff(p, [SERVER + '/preview.mp4', {'name': path, 'contentType': mime}],
          current=path, playing=path != '/unknown')
    assert not posts and not p.evaluate('messages')
    rows = p.locator('#candidates label').all_inner_texts()
    assert len(rows) == 1 and 'preview.mp4' in rows[0] and p.is_disabled('#btn-import')


def test_declared_hls_with_generic_response(popup):
    p, posts = popup
    url = SERVER + '/Live?Sig=AbC'
    sniff(p, [{'name': url, 'contentType': 'application/octet-stream'}],
          f'<video preload="none"><source src="{url}" type="application/x-mpegURL"></video>')
    assert len(posts) == 1 and posts[0][1]['streams'] == [url]
    assert posts[0][1]['hls_indices'] == [0]


def test_single(popup):
    p, posts = popup
    sniff(p, [MEDIA, MEDIA + '#fragment'])
    assert len(posts) == 1 and posts[0][1]['streams'] == [MEDIA]
    assert posts[0][1]['cookie'] is None


@pytest.mark.parametrize('mutation', ["tab.id++", "tab.url += 'x'", "saved.serverUrl='https://other.test'",
                                      "session.access.key='new'", "document.querySelector('#chk-auto-cookie').click()",
                                      "document.querySelector('#input-api-key').dispatchEvent(new Event('input'))",
                                      "document.querySelector('#input-server').dispatchEvent(new Event('input'))"])
def test_change_during_capture(popup, mutation):
    p, posts = popup
    sniff(p, [MEDIA, 'https://cdn.test/live.m3u8'])
    p.locator('#candidates input').first.check()
    p.click('.toggle-row')
    p.evaluate('window.hold=true')
    p.click('#btn-import')
    p.wait_for_function('!!window.resumeCapture')
    p.evaluate(f'() => {{ {mutation}; resumeCapture() }}')
    p.wait_for_selector('#btn-sniff:enabled')
    assert not posts and not p.is_checked('#chk-auto-cookie')

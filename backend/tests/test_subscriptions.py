"""Offline subscription contract. Never use the installed profile or service database."""
import asyncio
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from app import cookies, storage
from app.extractors import playlist
from app.models import PlaylistEntryItem, PlaylistInspectResponse
from app.security import OmniDownSecurityMiddleware

BASE = '/api/v1/subscriptions'
HOME = 'https://www.douyin.com/user/fixture'
WORK = 'https://www.douyin.com/video/729000000000000000'
KEY = {'X-OmniDown-Key': 'fixture'}
WEB = Path(__file__).parents[1] / 'web'


def result(*urls):
    return PlaylistInspectResponse(is_playlist=True, source_kind='profile', playlist_title='SECRET',
        total_count=len(urls), entries=[PlaylistEntryItem(index=i, id=str(i), title='SECRET', url=url)
                                       for i, url in enumerate(urls, 1)])


@pytest.fixture
def service(monkeypatch):
    from app import subscriptions as sub
    now = [10000]
    calls = []
    replies = []

    async def inspect(url, **options):
        calls.append(url)
        assert options['limit'] <= 50
        assert options['anonymous'] is True and not options.get('cookies')
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    with TemporaryDirectory(dir=Path.cwd()) as directory:
        monkeypatch.setenv('OMNIDOWN_DATA_DIR', directory)
        monkeypatch.setenv('OMNIDOWN_API_KEY', 'fixture')
        monkeypatch.setattr(storage, '_CONN', None)
        monkeypatch.setattr(cookies, '_read_raw', lambda: pytest.fail('credential read'))
        monkeypatch.setattr(playlist, 'inspect_playlist', inspect)
        monkeypatch.setattr(sub, '_now', lambda: now[0])
        app = FastAPI()
        app.add_middleware(OmniDownSecurityMiddleware)
        app.include_router(sub.router)
        try:
            yield app, sub, calls, replies, now
        finally:
            storage.reset_db_connection_for_tests()


def test_security_and_profile_boundary(service, monkeypatch):
    app, sub, calls, _, _ = service
    with TestClient(app) as client:
        assert client.get(BASE).status_code == 401
        assert client.post(BASE, json={'url': HOME}).status_code == 401
        client.headers.update(KEY)
        assert client.post(BASE, headers={'Origin': 'https://evil.example'}, json={'url': HOME}).status_code == 403
        for url in [HOME + '?token=SECRET', HOME + '#SECRET', HOME + ';SECRET', HOME + '/..',
                    HOME.replace('https:', 'http:'), HOME.replace('.com', '.com:8080'),
                    HOME.replace('www', 'SECRET@www'), HOME.replace('www', 'anything'),
                    'https://127.0.0.1/user/a', WORK + '1', 'https://www.youtube.com/@a%3FSECRET',
                    'https://www.douyin.com/collection/123']:
            response = client.post(BASE, json={'url': url})
            assert response.status_code == 400 and 'SECRET' not in response.text
        assert client.post(BASE, json={'url': HOME, 'cookies': 'SECRET'}).status_code == 400
        assert client.get(BASE).json() == [] and not calls
        monkeypatch.delenv('OMNIDOWN_API_KEY')
        assert client.get(BASE).status_code == 200  # testclient is loopback
    with TestClient(app, base_url='http://192.168.1.2', client=('192.168.1.3', 1234)) as lan:
        assert lan.get(BASE).status_code == 403
        assert lan.post(BASE, json={'url': HOME}).status_code == 403


def test_router_fails_closed_and_idle_worker_restarts(service):
    app, sub, calls, replies, now = service
    bare = FastAPI()
    bare.include_router(sub.router)
    with TestClient(bare) as client:
        assert client.post(BASE, json={'url': HOME}).status_code == 403
    with TestClient(app, headers=KEY) as client:
        assert app.state.subscription_task is None
        key = client.post(BASE, json={'url': HOME}).json()['id']
        assert app.state.subscription_task is not None
        assert not calls
    assert app.state.subscription_task is None
    with TestClient(app, headers=KEY) as client:
        assert app.state.subscription_task is not None
        replies.append(result(WORK + '1'))
        client.portal.call(sub.check_due)
        assert calls == [HOME]
        assert client.post(f'{BASE}/{key}/pause').is_success
        assert app.state.subscription_task is None
        assert client.post(f'{BASE}/{key}/resume').is_success
        assert app.state.subscription_task is not None
        assert client.delete(f'{BASE}/{key}').is_success
        assert app.state.subscription_task is None


def test_baseline_restart_archive_and_private_failure(service):
    app, sub, calls, replies, now = service
    one, two, three = [WORK + str(i) for i in range(3)]
    replies.extend([result(one), result(two + '?signature=SECRET', two, one, three,
                    'https://www.youtube.com/watch?v=abcdefghijk'), RuntimeError('SECRET'), result(), result(two)])
    with TestClient(app, headers=KEY) as client:
        created = client.post(BASE, json={'url': HOME + '/'})
        assert created.status_code == 201
        path = BASE + '/' + str(created.json()['id'])
        assert client.post(BASE, json={'url': HOME}).status_code == 409
        assert client.post(path + '/check').json()['result'] == 'baseline'
        assert client.get(BASE).json()[0]['pending'] == []
        assert client.post(path + '/check').status_code == 429
        storage.mark_archived(platform='douyin', source_url=three)
    storage.reset_db_connection_for_tests()
    with TestClient(app, headers=KEY) as client:
        now[0] += 3600
        client.portal.call(sub.check_due)
        row = client.get(BASE).json()[0]
        assert row['pending'] == [two] and row['added'] == 1 and row['checked_at'] == now[0]
        for _ in range(2):
            now[0] += 3600
            failed = client.post(path + '/check').json()
            assert failed['result'] == 'failed' and failed['pending'] == [two] and not failed['added']
        now[0] += 3600
        assert client.post(path + '/check').json()['added'] == 0
        assert 'SECRET' not in client.get(BASE).text
        assert 'SECRET' not in '\n'.join(storage._get_conn().iterdump())
        storage.mark_archived(platform='douyin', source_url=two)
        assert client.get(BASE).json()[0]['pending'] == []
        assert client.post(path + '/pause').json()['paused']
        now[0] += 86400
        client.portal.call(sub.check_due)
        assert client.post(path + '/check').status_code == 409
        assert not client.post(path + '/resume').json()['paused']
        assert client.delete(path).is_success and client.get(BASE).json() == []
        assert calls == [HOME] * 5


async def test_inflight_pause_and_limit(service, monkeypatch):
    _, sub, _, _, now = service
    entered, finish = asyncio.Event(), asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await finish.wait()
        return result(WORK + '1')

    monkeypatch.setattr(playlist, 'inspect_playlist', blocked)
    sub.create_profile(HOME)
    job = asyncio.create_task(sub.check_due())
    await asyncio.wait_for(entered.wait(), 2)
    now[0] += 301
    assert not await sub.check_due()
    row = sub.list_profiles()[0]
    sub.set_paused(row['id'], True)
    finish.set()
    await job
    assert sub.list_profiles()[0]['checked_at'] is None
    monkeypatch.setattr(sub, 'MAX_PROFILES', 1)
    with pytest.raises(sub.HTTPException) as exc:
        sub.create_profile(HOME + '2')
    assert exc.value.status_code == 409


async def test_real_inspector_without_credentials(monkeypatch):
    from app import subscriptions as sub
    import tempfile

    with TemporaryDirectory(dir=Path.cwd()) as directory:
        monkeypatch.setenv('OMNIDOWN_DATA_DIR', directory)
        monkeypatch.setattr(tempfile, 'tempdir', directory)
        monkeypatch.setattr(storage, '_CONN', None)
        monkeypatch.setattr(cookies, '_read_raw', lambda: pytest.fail('credential read'))
        monkeypatch.setattr(playlist, 'validate_public_url', lambda url: None)
        monkeypatch.setattr(sub, '_now', lambda: 10000)
        seen = []

        def fixture(url, cookie_file, limit):
            seen.append((url, cookie_file, limit))
            return {'entries': [{'id': str(i), 'url': WORK + str(i)} for i in range(2)]}

        monkeypatch.setattr(playlist, '_inspect_sync', fixture)
        try:
            sub.create_profile(HOME)
            await sub.check_due()
            assert seen == [(HOME, None, 50)]
            assert not list(Path(directory).glob('omnidown_ck_*'))
            assert sub.list_profiles()[0]['result'] == 'baseline'
        finally:
            storage.reset_db_connection_for_tests()


BILI = 'https://space.bilibili.com/123'
BV = 'https://www.bilibili.com/video/BV1234567890'
XHS = 'https://www.xiaohongshu.com/user/profile/abc123'
NOTE = 'https://www.xiaohongshu.com/explore/' + 'a' * 24
OTHER = NOTE[:-1] + 'b'
SIGNED = XHS + '/' + 'a' * 24 + '?xsec_token=SECRET%2B1&xsec_source=pc_user'


def test_parts_keep_archive_identity(service):
    _, sub, _, replies, now = service
    for query in ['p', 'p=', 'p=0', 'p=-1', 'p=1.2', 'p=123456789', 'p=2&p=2', 'p=&p=2',
                  'p=2&%70=3', 'P=2', 'p=+2', 'p[]=2', 't=0;p=2']:
        assert sub._work(BILI, BV + '?' + query) is None, query
    assert sub._work(BILI, BV + '?p=1') == BV
    sub.create_profile(BILI)
    replies.extend([result(BV), result(BV + '?p=1', BV + '?foo=SECRET&p=2', BV + '?p=3')])
    asyncio.run(sub.check_due())
    storage.mark_archived(platform='bilibili', source_url=BV)
    now[0] += 3600
    asyncio.run(sub.check_due())
    storage.reset_db_connection_for_tests()
    assert sub.list_profiles()[0]['pending'] == [BV + '?p=2', BV + '?p=3']
    storage.mark_archived(platform='bilibili', source_url=BV + '?p=2')
    assert sub.list_profiles()[0]['pending'] == [BV + '?p=3']


def test_resolve_selected_only_after_restart(service, caplog):
    app, sub, calls, replies, now = service
    key = sub.create_profile(XHS)
    path = f'{BASE}/{key}/resolve'
    body = {'urls': [NOTE]}
    replies.extend([result(OTHER), result(NOTE + '?xsec_token=OLD', OTHER)])
    for _ in range(2):
        asyncio.run(sub.check_due())
        now[0] += 3600
    storage.reset_db_connection_for_tests()
    with TestClient(app) as client:
        assert client.post(path, json=body).status_code == 401
        client.headers.update(KEY)
        for urls in [[], [OTHER], [NOTE, NOTE], [SIGNED], [BV], [NOTE + str(i) for i in range(51)]]:
            assert client.post(path, json={'urls': urls}).status_code in (400, 409)
        assert calls == [XHS, XHS]
        replies.append(result(NOTE, OTHER + '?xsec_token=UNRELATED', SIGNED))
        answer = client.post(path, json=body)
        assert answer.status_code == 200 and answer.json() == {'urls': [SIGNED]}
        assert answer.headers['cache-control'] == 'no-store'
        assert client.post(path, json=body).status_code == 429
        for reply in [result(OTHER, SIGNED.replace('https:', 'http:'), SIGNED.replace('www.', 'user@www.'),
                             SIGNED.replace('www.', 'evil.'), SIGNED + '&note_id=' + 'b' * 24,
                             SIGNED.replace('xiaohongshu.com', 'rednote.com'),
                             SIGNED.replace('abc123', 'other')), RuntimeError('<html>SECRET</html>')]:
            now[0] += 3600
            replies.append(reply)
            failure = client.post(path, json=body)
            assert failure.status_code in (409, 502) and 'SECRET' not in failure.text
        assert calls == [XHS] * 5
        storage.reset_db_connection_for_tests()
        assert client.get(BASE).json()[0]['pending'] == [NOTE]
        dump = '\n'.join(storage._get_conn().iterdump()) + caplog.text + client.get(BASE).text
        assert all(word not in dump for word in ['xsec_token', 'SECRET', 'UNRELATED', 'OLD'])


def test_offline_panel(monkeypatch):
    assert (WEB / 'subscriptions.js').is_file()
    with TemporaryDirectory(dir=Path.cwd()) as tmp:
        monkeypatch.setenv('TMPDIR', tmp)
        with sync_playwright() as pw:
            mac_chrome = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
            exe = (
                os.getenv('CHROME_BIN')
                or shutil.which('google-chrome')
                or (mac_chrome if Path(mac_chrome).exists() else None)
            )
            browser = pw.chromium.launch(executable_path=exe)
            page = browser.new_page(offline=True, viewport={'width': 360, 'height': 740})
            page.set_default_timeout(3000)
            page.set_content('<main></main>')
            page.add_style_tag(path=str(WEB / 'styles.css'))
            page.add_script_tag(path=str(WEB / 'subscriptions.js'))
            assert not page.locator('main').inner_html()
            page.evaluate('''([url, work]) => {
              window.events = [];
              window.panel = OmniSubscriptions.mount({root: document.querySelector('main'),
                apiFetch: async (path, opts) => {
                  events.push([path, opts?.method || 'GET']);
                  return Response.json([{id:1,url,paused:false,pending:[work],result:'ok',added:1}]);
                }, onExtract: urls => events.push(urls), toast: () => {}});
            }''', [HOME, WORK + '1'])
            page.get_by_role('checkbox').check()
            assert page.evaluate('events') == [[BASE, 'GET']]
            page.get_by_role('button', name='加入解析队列').click()
            assert page.evaluate('events[1]') == [WORK + '1']
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.evaluate('panel.destroy()')
            assert not page.locator('main').inner_html()
            page.evaluate('''([url, note, other, signed]) => {
              window.events = [];
              window.panel = OmniSubscriptions.mount({root: document.querySelector('main'),
                apiFetch: async (path, opts) => {
                  if (!opts.method) return Response.json([{id:2,url,pending:[note,other],result:'ok'}]);
                  events.push([path, opts.method, JSON.parse(opts.body)]);
                  if (events.length === 1) return new Response('SECRET', {status:409});
                  return Response.json({urls:[events.length === 2 ? other + '?xsec_token=SECRET' : signed]});
                }, onExtract: urls => events.push(urls)});
            }''', [XHS, NOTE, OTHER, SIGNED])
            page.get_by_role('checkbox').first.check()
            enqueue = page.get_by_role('button', name='加入解析队列')
            enqueue.click()
            request = [BASE + '/2/resolve', 'POST', {'urls': [NOTE]}]
            assert page.evaluate('events') == [request]
            assert '主页' in page.get_by_role('status').inner_text()
            assert page.get_by_role('checkbox').first.is_checked()
            enqueue.click()
            page.wait_for_function('!document.querySelector("input[type=checkbox]").disabled')
            assert page.evaluate('events') == [request, request]
            enqueue.click()
            page.wait_for_function('events.length === 4')
            assert page.evaluate('events') == [request, request, request, [SIGNED]]
            assert 'SECRET' not in page.content()
            browser.close()

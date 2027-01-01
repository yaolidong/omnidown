"""Drive the actual PWA against a small, deterministic in-process server."""
import os
import shutil
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import Request
from playwright.sync_api import expect, sync_playwright

from app import security

ROOT = Path(__file__).resolve().parents[1] / "web"


def sample():
    variants = [
        {"label": name, "id": name, "quality": name, "format": fmt,
         "is_audio_only": fmt == "m4a", "download_url": f"/api/v1/stream?token={name}"}
        for name, fmt in (("1080p", "mp4"), ("720p", "mp4"), ("AAC", "m4a"))
    ]
    return {"task_id": "t1", "source_url": "https://example.org/watch", "title": "Test",
            "author": "Test", "platform": "universal", "media_kind": "video",
            "variants": variants, "audio_extract_url": "/api/v1/audio?token=audio"}


@pytest.fixture(scope="module")
def chromium_launch():
    with sync_playwright() as pw:
        mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        executable = os.getenv("CHROME_BIN") or shutil.which("google-chrome")
        if not executable and Path(mac).is_file():
            executable = mac
        if not executable and not Path(pw.chromium.executable_path).is_file():
            if os.getenv("CI"):
                pytest.fail("Install Chromium with playwright install chromium")
            pytest.skip("Chromium unavailable")
        yield pw.chromium, executable


@pytest.fixture(scope="module")
def browser(chromium_launch):
    chromium, executable = chromium_launch
    instance = chromium.launch(executable_path=executable)
    yield instance
    instance.close()


@pytest.fixture
def origin(monkeypatch):
    # Chromium can send <a download> outside Playwright's page routing.
    # Only serve the fixture bytes, never map a request path to disk.
    monkeypatch.setattr(security, "_TICKETS", {})
    downloads = []

    class Stream(BaseHTTPRequestHandler):
        def log_request(self, code="-", size="-"):
            # Keep bearer tickets out of the HTTP access log.
            self.log_message("%s %s %s", self.command, urlsplit(self.path).path, code)

        def do_GET(self):
            target = urlsplit(self.path)
            if target.path != "/api/v1/stream":
                return self.send_error(404)
            downloads.append((self.path, self.headers))
            if "ticket" in parse_qs(target.query):
                request = Request({"type": "http", "method": "GET", "path": target.path,
                                   "query_string": target.query.encode(), "headers": []})
                if not security._redeem_ticket(request):
                    return self.send_error(401)
            body = b"test media"
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            filename = ('Test_Test.webm' if parse_qs(target.query).get('filename') == ['Test_Test.webm']
                        else 'Test_Test.mp4')
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Stream) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", downloads
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def web(browser, origin):
    context = browser.new_context(service_workers="block", viewport={"width": 390, "height": 844})
    yield from serve_web(context, origin)


def serve_web(context, origin):
    page = context.new_page()
    page.set_default_timeout(3000)
    calls, errors = [], []
    config = {"items": [sample()], "stream": 200}
    page.on("pageerror", lambda error: errors.append(str(error)))

    def serve(route):
        target = urlsplit(route.request.url)
        path = target.path
        if path == "/api/v1/stream" and route.request.resource_type != "fetch":
            return route.continue_()
        if path.startswith("/api/"):
            calls.append((path, parse_qs(target.query)))
            if config.get("handler") and config["handler"](path, route):
                return
            if path.endswith("/extract"):
                return route.fulfill(json={"items": config["items"], "errors": []})
            if path.endswith("/stream"):
                return route.fulfill(status=config["stream"], body=b"test media", content_type="video/mp4")
            return route.fulfill(json={"ok": True})
        file = ROOT / (path.lstrip("/") or "index.html")
        if file.is_file() and file.resolve().is_relative_to(ROOT):
            return route.fulfill(path=file)
        return route.fulfill(status=404)

    page.context.route("**/*", serve)
    try:
        page.goto(origin[0] + "/")
        yield page, config, calls
    finally:
        page.context.close()
    assert not errors


def extract(page):
    page.locator("#url-input").fill("https://example.org/watch")
    page.locator("#btn-extract").click()
    expect(page.locator(".task-card .is-primary").first).to_be_visible(timeout=2500)


SOURCE_KEY = '[["media:main",["mp4","1080p","source"]]]'


def test_search_queue_combines_terms_and_status_without_searching_query_parameters(web):
    page, config, _ = web
    config['items'] = [
        {**sample(), 'author': 'Alice', 'title': 'Ocean Light', 'source_url': 'https://example.org/t1?sig=hidden-value'},
        {**sample(), 'author': '田野', 'title': '冬至', 'task_id': 't2'},
    ]
    extract(page)
    search = page.get_by_role('searchbox', name='搜索队列')
    search.fill('alice LIGHT')
    expect(page.locator('.task-card')).to_have_count(1)
    expect(page.locator('.task-card')).to_contain_text('Ocean Light')
    search.fill('hidden-value')
    expect(page.locator('.task-card')).to_have_count(0)
    expect(page.locator('#queue-empty')).to_contain_text('未找到匹配的任务')
    search.fill('田野')
    page.locator('[data-filter="completed"]').click()
    expect(page.locator('.task-card')).to_have_count(0)
    page.locator('[data-filter="all"]').click()
    expect(page.locator('.task-card')).to_have_count(1)
    search.fill('')
    expect(page.locator('.task-card')).to_have_count(2)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_subscription_never_serializes_a_temporary_share_url(web):
    page, config, _ = web
    share = 'https://www.xiaohongshu.com/explore/6411cf99000000001300b6d9?xsec_token=private-fixture'
    config['items'] = [{**sample(), 'platform':'xiaohongshu', 'source_url':share, 'resolved_url':share}]
    page.locator('#url-input').fill(share)
    page.locator('#btn-extract').click()
    page.wait_for_function("() => localStorage.getItem('omnidown_queue_v3')?.includes('6411cf99')")
    assert not page.evaluate('Object.values(localStorage).some(s => s.includes("private-fixture"))')


@pytest.mark.parametrize('failed', [False, True])
def test_short_note_link_and_failure_messages_keep_signatures_out_of_history(web, failed):
    page, config, _ = web
    source = 'https://xhslink.com/o/note42'
    signed = source + '?xsec_token=ephemeral-test-value'
    def serve(path, route):
        if path != '/api/v1/extract':
            return False
        assert route.request.post_data_json['text'] == signed
        if failed:
            route.fulfill(json={'items': [], 'errors': [{'url': signed, 'platform': 'xiaohongshu',
                'error': '无法解析 ' + signed, 'hint': '重试 ' + signed}]})
        else:
            route.fulfill(json={'items': [dict(sample(), platform='xiaohongshu', source_url=signed,
                resolved_url='https://xhslink.cn/o/note42?xsec_token=ephemeral-test-value')], 'errors': []})
        return True
    config['handler'] = serve
    page.locator('#url-input').fill(signed)
    page.locator('#btn-extract').click()
    page.wait_for_function("() => localStorage.omnidown_queue_v3?.includes('note42')")
    assert not page.evaluate('Object.values(localStorage).some(s => s.includes("ephemeral-test-value"))')
    page.reload()
    saved = page.evaluate('JSON.parse(localStorage.omnidown_queue_v3)[0]')
    assert saved['source_url'] == source
    if failed:
        assert saved['_error'] and saved['error']
    else:
        assert saved['resolved_url'] == 'https://xhslink.cn/o/note42'
        assert saved['variants'][0]['download_url'] == sample()['variants'][0]['download_url']


def test_subscription_panel_queues_only_selected_work_and_does_not_clear_draft(web):
    page, config, calls = web
    url = 'https://www.douyin.com/video/7290000000000000001'
    queued = []
    def handle(path, route):
        if path == '/api/v1/subscriptions':
            route.fulfill(json=[{'id':1, 'url':'https://www.douyin.com/user/fixture', 'result':'ok', 'checked_at':1,
                                 'added':2, 'pending':[url, url[:-1] + '2']}])
            return True
        if path == '/api/v1/extract':
            queued.append(route.request.post_data_json['text'])
        return False
    config['handler'] = handle
    assert not any('subscriptions' in path for path, _ in calls)
    page.locator('#url-input').fill('正在编辑的地址')
    page.locator('#btn-subscriptions').click()
    panel = page.locator('#modal-subscriptions')
    panel.get_by_role('checkbox').first.check()
    panel.get_by_role('button', name='加入解析队列').click()
    expect(panel).to_be_hidden()
    expect(page.locator('.task-card')).to_have_count(1)
    expect(page.locator('#url-input')).to_have_value('正在编辑的地址')
    assert queued == [url]
    assert not any(path.endswith('/stream') for path, _ in calls)


def test_two_tabs_keep_additions_progress_and_deletion(web):
    page, config, _ = web
    other = page.context.new_page()
    other.goto(page.url)
    # Both tabs stay open. Only the foreground tab receives animation frames
    # reliably on headless Linux, and the queue lock can outlive a DOM update.
    page.bring_to_front()
    extract(page)
    config['items'] = [dict(sample(), task_id='t2', title='Second')]
    other.bring_to_front()
    extract(other)
    other.wait_for_function('JSON.parse(localStorage.omnidown_queue_v3 || "[]").length === 2')
    page.bring_to_front()
    page.reload()
    expect(page.locator('.task-card')).to_have_count(2, timeout=900)
    other.bring_to_front()
    other.reload()
    other.locator('[data-task-id="t1"] .card-more-menu summary').click()
    other.locator('[data-task-id="t1"] [data-action="toggle-studio"]').click()
    page.bring_to_front()
    with page.expect_download():
        page.locator('[data-task-id="t1"] .is-primary').click()
    expect(page.locator('[data-action="confirm-save"]')).to_be_visible()
    other.bring_to_front()
    other.locator('[data-task-id="t2"] [data-action="select-format"]').select_option('1')
    other.evaluate("navigator.locks.request('omnidown_queue_v3', () => true)")
    other.reload()
    expect(other.locator('[data-task-id="t1"] [data-action="confirm-save"]')).to_be_visible(timeout=900)
    other.locator('[data-task-id="t1"] [data-action="remove"]').click()
    expect(other.locator('.task-card')).to_have_count(1)
    page.bring_to_front()
    with page.expect_download():
        page.locator('[data-task-id="t2"] .is-primary').click()
    expect(page.locator('[data-task-id="t2"] [data-action="confirm-save"]')).to_be_visible()
    page.evaluate("navigator.locks.request('omnidown_queue_v3', () => true)")
    page.reload()
    expect(page.locator('[data-task-id="t1"]')).to_have_count(0)
    expect(page.locator('[data-task-id="t2"] [data-action="confirm-save"]')).to_be_visible()


@pytest.mark.parametrize('outputs', [None, [SOURCE_KEY]])
def test_archive_survives_reload_and_manual_choice(web, outputs):
    page, config, _ = web
    item = config['items'][0]
    item.update(already_downloaded=True)
    if outputs is not None:
        item.update(archived_outputs=outputs)
    extract(page)
    for _ in range(2):
        batch = expect(page.locator('#btn-download-all'))
        if outputs is None:
            batch.to_be_enabled(timeout=700)
        else:
            batch.to_be_disabled(timeout=700)
        expect(page.locator('.archive-pill')).to_be_visible()
        page.reload()
    page.locator('[data-action="select-format"]').select_option('1')
    page.locator('[data-action="select-format"]').select_option('0')
    expect(page.locator('#btn-download-all')).to_be_enabled()


@pytest.mark.parametrize('mode', ['mp3', 'h264_mp4'])
@pytest.mark.parametrize('automatic', [True, False], ids=['auto', 'batch-after-reload'])
def test_legacy_archive_hint_allows_download(web, mode, automatic):
    page, config, _ = web
    config['items'][0].update(already_downloaded=True)
    if mode == 'mp3':
        page.locator('[data-preset="audio"]').click()
    else:
        page.locator('label[for="toggle-h264"]').click()
    if automatic:
        page.locator('label[for="toggle-auto-download"]').click()
    else:
        extract(page)
        page.reload()
        expect(page.locator('.archive-pill')).to_be_visible()
        expect(page.locator('#btn-download-all')).to_be_enabled(timeout=700)
    with page.expect_request('**/api/v1/jobs') as request:
        if automatic:
            extract(page)
        else:
            page.locator('#btn-download-all').click()
    assert request.value.post_data_json['mode'] == mode


@pytest.mark.parametrize('change', ['audio', 'quality', 'force', 'empty'])
def test_archive_requires_exact_current_output(web, change):
    page, config, _ = web
    item = config['items'][0]
    item.update(already_downloaded=True, archived_outputs=[] if change == 'empty' else [SOURCE_KEY])
    if change == 'quality':
        item['variants'].pop(0)
    extract(page)
    if change == 'audio':
        page.locator('[data-preset="audio"]').click()
    if change == 'force':
        page.locator('label[for="toggle-h264"]').click()
    expect(page.locator('#btn-download-all')).to_be_enabled(timeout=700)
    page.reload()
    expect(page.locator('#btn-download-all')).to_be_enabled()


@pytest.mark.parametrize('change', ['audio', 'force'])
def test_completed_task_can_request_different_output(web, change):
    page, _, _ = web
    extract(page)
    with page.expect_download():
        page.locator('#btn-download-all').click()
    page.locator('[data-action="confirm-save"]').click()
    expect(page.locator('.task-card.is-done')).to_have_count(1)
    if change == 'audio':
        page.locator('[data-preset="audio"]').click()
    else:
        page.locator('label[for="toggle-h264"]').click()
    expect(page.locator('#btn-download-all')).to_be_enabled(timeout=700)
    page.reload()
    expect(page.locator('#btn-download-all')).to_be_enabled()


def confirm_source_with_h264_available(web):
    page, config, _ = web

    def jobs(path, route):
        if path.endswith('/jobs'):
            route.fulfill(json={'job_id': 'second'})
        elif path.endswith('/jobs/second'):
            route.fulfill(json={'status': 'completed', 'download_url': '/api/v1/stream?token=encoded'})
        else:
            return False
        return True

    config['handler'] = jobs
    config['items'][0].update(archived_outputs=[])
    extract(page)
    with page.expect_download():
        page.locator('#btn-download-all').click()
    page.locator('[data-action="confirm-save"]').click()
    expect(page.locator('.task-card.is-done')).to_be_visible()


def test_confirmed_outputs_survive_h264_round_trip(web):
    page, _, _ = web
    confirm_source_with_h264_available(web)
    toggle = page.locator('label[for="toggle-h264"]')
    toggle.click()
    with page.expect_download():
        page.locator('#btn-download-all').click()
    page.locator('[data-action="confirm-save"]').click()
    expect(page.locator('.task-card.is-done')).to_be_visible()
    toggle.click()
    batch = page.locator('#btn-download-all')
    before_reload = batch.is_disabled()
    page.reload()
    assert (before_reload, batch.is_disabled()) == (True, True)


@pytest.mark.parametrize('explicit_remove', [False, True], ids=['clear-history', 'remove-card'])
def test_stale_tab_removal_during_active_download(web, explicit_remove):
    page, _, _ = web
    confirm_source_with_h264_available(web)
    other = page.context.new_page()
    other.goto(page.url)
    expect(other.locator('.task-card.is-done')).to_be_visible()
    pending = []
    page.route('**/api/v1/jobs/second', pending.append)
    page.bring_to_front()
    page.locator('label[for="toggle-h264"]').click()
    with page.expect_request('**/api/v1/jobs/second'):
        page.locator('#btn-download-all').click()
    page.wait_for_function("JSON.parse(localStorage.omnidown_queue_v3)[0]._jobId === 'second'")
    other.bring_to_front()
    other.locator('[data-action="remove"]' if explicit_remove else '#btn-clear-history').click()
    rows = other.evaluate("navigator.locks.request('omnidown_queue_v3', "
                          "() => JSON.parse(localStorage.omnidown_queue_v3))")
    try:
        if explicit_remove:
            assert rows == []
            expect(other.locator('.task-card')).to_have_count(0)
        else:
            assert len(rows) == 1 and rows[0]['_progress']['active']
            expect(other.locator('.task-card')).to_have_count(1)
            expect(other.locator('.task-card.is-done')).to_have_count(0, timeout=900)
            expect(other.locator('[data-action="resume"]')).to_be_visible(timeout=900)
    finally:
        pending.pop().fallback()
    expect(page.locator('[data-action="confirm-save"]')).to_be_visible()
    other.reload()
    if explicit_remove:
        expect(other.locator('.task-card')).to_have_count(0)
    else:
        expect(other.locator('[data-action="confirm-save"]')).to_be_visible()


@pytest.mark.parametrize('members', [('main',) * 4, ('one', 'one', 'two', 'one'), (None,) * 4])
def test_bili_codec_delivery(web, members):
    page, config, _ = web
    item = config['items'][0]
    item.update(platform='bilibili', source_url='https://www.bilibili.com/video/BV1234567890',
                archived_outputs=[SOURCE_KEY], variants=[
                    dict(id=str(i), label=c, quality='720p' if i == 3 else '1080p', format='mp4',
                         vcodec=c, member_id=members[i], audio_id='a', download_url=f'/api/v1/stream?token=v{i}')
                    for i, c in enumerate(['avc1.64', 'hev1', 'av01', 'avc1'])])
    marks = []

    def serve(path, route):
        if path.endswith('/mark'):
            marks.append(route.request.post_data_json['output_key'])

    config['handler'] = serve
    extract(page)
    batch = page.locator('#btn-download-all')
    expect(batch).to_be_enabled(timeout=1000)
    for i in range(3):
        if i:
            page.locator('[data-action="select-format"]').select_option(str(i))
        with page.expect_download():
            batch.click()
        page.locator('[data-action="confirm-save"]').click()
        if members[0] == 'main':
            expect(page.locator('.task-card.is-done')).to_have_count(1)
            assert marks == ['[["media:main",["mp4","1080p","source","avc1.64","a"]]]']
            page.locator('#btn-clear-history').click()
            item.update(archived_outputs=marks.copy(), task_id='fresh')
            extract(page)
            expect(batch).to_be_disabled()
            page.locator('[data-action="select-format"]').select_option('1')
            expect(batch).to_be_enabled()
            return
        if members[0] and i == 2:
            expect(page.locator('.task-card.is-done')).to_have_count(1)
            assert len(marks) == 1 and 'hev1' in marks[0] and 'av01' in marks[0]
        else:
            expect(page.locator('.task-card.is-done')).to_have_count(0)
            assert not marks


@pytest.mark.parametrize('change', ['partial', 'manual', 'track', 'codec'])
def test_bili_exact_skip_requires_complete_automatic_match(web, change):
    page, config, _ = web
    item = config['items'][0]
    item.update(platform='bilibili', archived_outputs=['[["media:main",["mp4","1080p","source","avc1","a"]]]'])
    item['variants'][0].update(member_id='main', vcodec='hev1' if change == 'codec' else 'avc1',
                               audio_id='b' if change == 'track' else 'a')
    item['variants'][1].update(member_id='main')
    if change == 'partial':
        item['raw_metadata'] = {'clip_count': 2}
    if change == 'manual':
        page.locator('[data-preset="manual"]').click()
    extract(page)
    expect(page.locator('#btn-download-all')).to_be_enabled(timeout=900)


def test_browser_archive_key_round_trip(web, tmp_path, monkeypatch):
    from app import storage

    monkeypatch.setenv('OMNIDOWN_DATA_DIR', str(tmp_path))
    monkeypatch.setattr(storage, '_CONN', None)
    page, config, _ = web
    item = config['items'][0]

    def serve(path, route):
        if path.endswith('/mark'):
            storage.mark_archived(**route.request.post_data_json)
            route.fulfill(json={'ok': True})
            return True

    config['handler'] = serve
    try:
        extract(page)
        with page.expect_download():
            page.locator('#btn-download-all').click()
        page.locator('[data-action="confirm-save"]').click()
        expect(page.locator('.task-card.is-done')).to_have_count(1)
        keys = storage.archived_outputs(item['platform'], item['source_url'])
        assert keys == [SOURCE_KEY]
        item.update(archived_outputs=keys, already_downloaded=True, task_id='fresh')
        page.locator('#btn-clear-history').click()
        extract(page)
        expect(page.locator('#btn-download-all')).to_be_disabled()
        page.reload()
        expect(page.locator('#btn-download-all')).to_be_disabled(timeout=800)
    finally:
        storage.reset_db_connection_for_tests()


def hold_queue_lock(page):
    other = page.context.new_page()
    other.goto(page.url)
    other.evaluate('''() => new Promise(ready => {
        navigator.locks.request('omnidown_queue_v3', () => new Promise(release => {
            window.releaseQueue = release;
            ready();
        }));
    })''')
    page.bring_to_front()
    return other


def wait_for_pending_write(page):
    page.wait_for_function('''async () => (await navigator.locks.query()).pending
        .some(lock => lock.name === 'omnidown_queue_v3')''')


def test_pending_remove_cannot_start_an_untracked_download(web):
    page, _, calls = web
    item = sample()
    item.update(_dlTargetUrl=item['variants'][0]['download_url'], _dlFilename='test.mp4',
                _dlOpts={'isVideo': True}, _progress={'active': True, 'pct': 15})
    restore_task(page, item)
    expect(page.locator('[data-action="resume"]')).to_be_enabled()
    other = hold_queue_lock(page)
    downloads = []
    page.on('download', downloads.append)
    try:
        page.locator('[data-action="remove"]').click()
        wait_for_pending_write(page)
        # Use the native button click method, which honors disabled controls.
        page.evaluate('''() => {
            document.querySelector('[data-action="resume"]')?.click();
            document.querySelector('#btn-resume-all').click();
            document.querySelector('#btn-download-all').click();
        }''')
        page.locator('[data-filter="video"]').click()
        assert page.locator('.task-card .is-primary').is_disabled()
        assert page.locator('#btn-download-all').is_disabled()
    finally:
        other.evaluate('window.releaseQueue()')
    expect(page.locator('.task-card')).to_have_count(0)
    assert page.evaluate("navigator.locks.request('omnidown_queue_v3', "
                         "() => JSON.parse(localStorage.omnidown_queue_v3))") == []
    assert not downloads and not any(p.endswith(('/stream', '/jobs')) for p, _ in calls)


def test_queue_add_retries_after_storage_quota_recovered(web):
    page, _, _ = web
    # Fill only this test origin until Chromium itself refuses another record.
    page.evaluate('''() => {
        let i = 0;
        for (const size of [1048576, 65536, 4096, 256]) {
            try {
                while (i < 100) localStorage.setItem('pad' + i++, 'x'.repeat(size));
            } catch (error) {
                if (error.name !== 'QuotaExceededError') throw error;
            }
        }
    }''')
    extract(page)
    assert page.evaluate('localStorage.omnidown_queue_v3') is None
    page.evaluate("Object.keys(localStorage).filter(k => k.startsWith('pad')).forEach(k => localStorage.removeItem(k))")
    page.locator('[data-action="select-format"]').select_option('1')
    rows = page.evaluate("navigator.locks.request('omnidown_queue_v3', "
                         "() => JSON.parse(localStorage.omnidown_queue_v3 || '[]'))")
    assert [(it['task_id'], it['_selectedChoiceIdx']) for it in rows] == [('t1', 1)]
    page.reload()
    expect(page.locator('[data-action="select-format"]')).to_have_value('1')


@pytest.mark.parametrize('action', ['remove', 'clear-history'])
def test_queue_deletion_is_visible_only_after_commit(web, action):
    page, _, _ = web
    if action == 'remove':
        extract(page)
    else:
        confirm_source_with_h264_available(web)
    other = hold_queue_lock(page)
    try:
        page.locator('[data-action="remove"]' if action == 'remove' else '#btn-clear-history').click()
        wait_for_pending_write(page)
        page.locator('[data-filter="video"]').click()
        assert page.evaluate('JSON.parse(localStorage.omnidown_queue_v3).length') == 1
        assert page.locator('.task-card').count() == 1
    finally:
        other.evaluate('window.releaseQueue()')
    expect(page.locator('.task-card')).to_have_count(0)
    assert page.evaluate('JSON.parse(localStorage.omnidown_queue_v3)') == []
    page.reload()
    expect(page.locator('.task-card')).to_have_count(0)


def test_stale_tab_cannot_restore_deleted_task(web):
    page, _, _ = web
    extract(page)
    other = page.context.new_page()
    other.goto(page.url)
    expect(other.locator('.task-card')).to_have_count(1)
    page.bring_to_front()
    page.locator('[data-action="remove"]').click()
    expect(page.locator('.task-card')).to_have_count(0)
    assert page.evaluate('JSON.parse(localStorage.omnidown_queue_v3)') == []
    other.bring_to_front()
    other.locator('[data-action="select-format"]').select_option('1')
    assert other.evaluate("navigator.locks.request('omnidown_queue_v3', "
                          "() => JSON.parse(localStorage.omnidown_queue_v3))") == []
    page.bring_to_front()
    page.reload()
    expect(page.locator('.task-card')).to_have_count(0, timeout=700)


def test_playlist_reselect_overrides_exact_archive(web):
    page, config, _ = web
    item = config['items'][0]
    item.update(already_downloaded=True, archived_outputs=[SOURCE_KEY])

    def serve(path, route):
        if path.endswith('/inspect'):
            route.fulfill(json={'is_playlist': True, 'entries': [dict(
                index=1, title='Test', url=item['source_url'], already_downloaded=True)]})
            return True

    config['handler'] = serve
    page.locator('#url-input').fill(item['source_url'])
    page.locator('#btn-playlist').click()
    page.locator('#btn-pl-skip-done').click()
    page.locator('[data-pl-idx="0"]').check()
    page.locator('#btn-pl-confirm').click()
    expect(page.locator('.task-card')).to_have_count(1)
    expect(page.locator('#btn-download-all')).to_be_enabled(timeout=800)
    with page.expect_download():
        page.locator('#btn-download-all').click()


@pytest.mark.parametrize('mode', ['mux_mp4', 'gif', 'mp3'])
def test_studio_selected_clip_and_subtitles(web, mode):
    page, config, _ = web
    config['items'][0]['subtitles'] = [dict(token='sub', label='English', lang='en', download_url='/api/v1/subtitle?token=sub')]
    extract(page)
    page.locator('[data-action="select-format"]').select_option('1')
    page.locator('.card-more-menu summary').click()
    page.locator('[data-action="toggle-studio"]').click()
    page.locator('.studio-start').fill('00:02')
    page.locator('.studio-end').fill('00:07')
    sub = page.locator('.studio-sub')
    sub.select_option('sub')
    page.locator('.studio-mode').select_option(mode)
    if mode != 'mux_mp4':
        expect(sub).to_be_disabled(timeout=700)
        expect(sub).to_have_value('')
        sub.evaluate("s => s.value = 'sub'")
    with page.expect_request('**/api/v1/jobs') as request:
        page.locator('[data-action="run-studio"]').click()
    job = request.value.post_data_json
    assert (job['token'], job['start_time'], job['end_time']) == ('720p', '00:02', '00:07')
    assert job['subtitle_token'] == ('sub' if mode == 'mux_mp4' else None)


def test_resume_legacy_audio_job_drops_subtitle(web):
    page, _, _ = web
    item = sample()
    payload = dict(mode='mp3', token='720p', subtitle_token='obsolete', start_time='00:02')
    item.update(_dlTargetUrl=item['variants'][1]['download_url'], _dlFilename='song.mp3',
                _dlOpts={'jobPayload': payload}, _progress={'active': True})
    restore_task(page, item)
    with page.expect_request('**/api/v1/jobs') as request:
        page.locator('[data-action="resume"]').click()
    body = request.value.post_data_json
    assert body['token'] == '720p' and body['start_time'] == '00:02'
    assert body.get('subtitle_token') is None


def test_manual_and_batch_use_the_same_choice(web):
    page, _, calls = web
    page.locator('label[for="toggle-auto-download"]').click()
    page.locator('[data-preset="manual"]').click()
    extract(page)
    expect(page.locator("#toggle-auto-download")).to_be_disabled()
    assert not any(path.endswith("/stream") for path, _ in calls)
    page.locator('[data-action="select-format"]').select_option("1")
    with page.expect_download():
        page.locator("#btn-download-all").click()
    assert [params["token"] for path, params in calls if path.endswith("/stream")] == [["720p"]]
    expect(page.locator('[data-action="confirm-save"]')).to_be_visible()
    assert not any(path.endswith("/mark") for path, _ in calls)
    page.locator('[data-action="confirm-save"]').click()
    expect(page.locator(".task-card.is-done")).to_have_count(1)
    assert sum(path.endswith("/mark") for path, _ in calls) == 1


def test_site_preset_survives_reload_allows_explicit_choice_and_reset(web):
    page, config, _ = web
    config['items'][0]['platform'] = 'bilibili'
    page.locator('#btn-open-prefs').click()
    page.locator('#site-presets summary').click()
    site = page.locator('[data-site-preset="bilibili"]')
    site.select_option('audio')
    page.locator('#btn-save-prefs').click()
    page.reload()
    extract(page)
    primary = page.locator('.task-card .is-primary').first
    expect(primary).to_contain_text('MP3')
    page.locator('.task-card select').first.select_option(index=1)
    expect(primary).to_contain_text('720p')
    page.locator('#btn-open-prefs').click()
    page.locator('#site-presets').evaluate('el => el.open = true')
    expect(site).to_have_value('audio')
    site.select_option('')
    page.locator('#btn-save-prefs').click()
    expect(primary).to_contain_text('720p')
    config['items'][0]['task_id'] = 'new'
    extract(page)
    expect(primary).to_contain_text('1080p')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_manual_site_is_excluded_from_automatic_download(web):
    page, config, calls = web
    config['items'][0]['platform'] = 'twitter_x'
    page.evaluate('''() => localStorage.setItem('omnidown_prefs_v3', JSON.stringify({
        autoDownload: true, preset: 'best', sitePresets: { twitter_x: 'manual' }
    }))''')
    page.reload()
    extract(page)
    expect(page.locator('.task-card .is-primary').first).to_contain_text('1080p')
    assert not any(path.endswith(('/stream', '/jobs', '/download-ticket')) for path, _ in calls)


def test_audio_preset_prioritizes_mp3(web):
    page, _, _ = web
    page.locator('[data-preset="audio"]').click()
    extract(page)
    expect(page.locator(".task-card .is-primary").first).to_contain_text("MP3")


def test_error_no_blind_second_handoff(web):
    page, config, calls = web
    config["stream"] = 403
    extract(page)
    page.locator(".task-card .is-primary").first.click()
    expect(page.locator('[data-action="retry"]')).to_be_visible()
    assert not any(path.endswith("/mark") for path, _ in calls)
    assert sum(path.endswith("/stream") for path, _ in calls) == 1
    page.locator("#btn-clear-history").click()
    expect(page.locator('[data-action="retry"]')).to_be_visible()


STREAM = "/api/v1/stream?token=1080p&filename=Test_Test.mp4"


def check_native_download(download, origin, ticket=None):
    base, downloads = origin
    path = STREAM + (f"&ticket={ticket}" if ticket else "")
    assert download.url == base + path
    assert download.failure() is None
    assert download.suggested_filename == "Test_Test.mp4"
    assert download.path().read_bytes() == b"test media"
    [(requested, headers)] = downloads
    assert requested == path
    assert "X-OmniDown-Key" not in headers and "Authorization" not in headers


def test_large_handoff_is_not_completion(web, origin):
    page, config, calls = web
    config["items"][0]["variants"][0]["filesize"] = 1024 ** 3
    extract(page)
    with page.expect_download() as saved:
        page.locator(".task-card .is-primary").first.click()
    check_native_download(saved.value, origin)
    assert not any(path.endswith(("/mark", "/stream", "/download-ticket")) for path, _ in calls)
    expect(page.locator(".task-card.is-done")).to_have_count(0)
    page.locator("#btn-clear-history").click()
    expect(page.locator('[data-action="confirm-save"]')).to_be_visible()


@pytest.mark.parametrize('status, change', [
    (403, {'vcodec': 'hev1', 'id': 'hevc'}), (404, {'audio_id': 'b'}),
    (410, {'width': 1440}), (410, {'height': 1088}), (410, {}),
])
def test_refresh_bili_selection(web, status, change):
    page, config, calls = web
    item = config['items'][0]
    variant = item['variants'][0]
    variant.update(member_id='main', vcodec='avc1', width=1920, height=1080, audio_id='a')
    item.update(platform='bilibili', variants=[variant])
    extract(page)
    variant.update(change, download_url='/api/v1/stream?token=fresh')
    if not change:
        item['variants'].insert(0, dict(variant, vcodec='hev1', download_url='/api/v1/stream?token=wrong'))
        variant['id'] = 'new-avc'

    def serve(path, route):
        if path.endswith('/stream') and 'token=1080p' in route.request.url:
            route.fulfill(status=status, body='expired')
            return True

    config['handler'] = serve
    page.locator('#btn-download-all').click()
    if change:
        expect(page.locator('.progress-label-text')).to_contain_text('重新选择', timeout=1500)
    else:
        expect(page.locator('[data-action="confirm-save"]')).to_be_visible()
    tokens = [q['token'][0] for p, q in calls if p.endswith('/stream')]
    assert tokens == (['1080p'] if change else ['1080p', 'fresh'])


@pytest.mark.parametrize('expired', [False, True])
def test_shared_video_url_preserves_selected_audio_through_confirmation(web, expired):
    page, config, _ = web
    item = config['items'][0]
    base = item['variants'][0]
    item.update(platform='bilibili', variants=[dict(base, id=lang, audio_id=lang, label=lang,
                                                   member_id='main') for lang in ('zh', 'en')])
    marked = []
    def serve(path, route):
        if path.endswith('/mark'):
            marked.append(route.request.post_data_json['output_key'])
        if expired and path.endswith('/stream') and 'token=1080p' in route.request.url:
            route.fulfill(status=410, body='expired')
            return True
    config['handler'] = serve
    extract(page)
    picker = page.locator('[data-action="select-format"]')
    picker.select_option('1')
    page.wait_for_function('() => JSON.parse(localStorage.omnidown_queue_v3)[0]._selectedChoiceIdx === 1')
    page.reload()
    if expired:
        for v in item['variants']:
            v['download_url'] = '/api/v1/stream?token=fresh'
        item['variants'].reverse()
    with page.expect_download():
        page.locator('.task-card .is-primary').first.click()
    confirm = page.locator('[data-action="confirm-save"]')
    expect(confirm).to_be_visible()
    expect(picker).to_have_value('0' if expired else '1')
    page.reload()
    confirm.click()
    expect(page.locator('.task-card.is-done')).to_have_count(1)
    assert marked == ['[["media:main",["mp4","1080p","source","","en"]]]']


@pytest.mark.parametrize('count', [2, 1])
def test_clip_count_browser_restart(chromium_launch, origin, tmp_path, count):
    chromium, executable = chromium_launch

    def launch():
        context = chromium.launch_persistent_context(tmp_path, executable_path=executable, service_workers='block')
        return contextmanager(serve_web)(context, origin)

    with launch() as (page, config, _):
        item = config['items'][0]
        item.update(raw_metadata={'clip_count': count, 'private': 'discard'})
        extract(page)
        with page.expect_download():
            page.locator('#btn-download-all').click()
        expect(page.locator('[data-action="confirm-save"]')).to_be_visible()
    with launch() as (page, _, calls):
        page.locator('[data-action="confirm-save"]').click()
        expect(page.locator('[data-action="confirm-save"]')).to_have_count(0)
        assert sum(p.endswith('/mark') for p, _ in calls) == int(count == 1)
        assert page.evaluate('JSON.parse(localStorage.omnidown_queue_v3)[0].raw_metadata') == {'clip_count': count}


def test_clip_count_reextract_same_source(web):
    page, config, calls = web
    item = config['items'][0]
    item['raw_metadata'] = {'clip_count': 2}
    extract(page)
    item.update(task_id='again', raw_metadata={})
    extract(page)
    expect(page.locator('.task-card')).to_have_count(2)
    with page.expect_download():
        page.locator('.task-card .is-primary').first.click()
    page.locator('[data-action="confirm-save"]').click()
    expect(page.locator('[data-action="confirm-save"]')).to_have_count(0)
    assert not any(p.endswith('/mark') for p, _ in calls)


@pytest.mark.parametrize('metadata', [{}, {'clip_count': 1}])
def test_clip_count_refresh(web, metadata):
    page, config, calls = web
    item = config['items'][0]
    item['raw_metadata'] = {'clip_count': 2}
    extract(page)
    item['raw_metadata'] = metadata
    item['variants'][0]['download_url'] = '/api/v1/stream?token=fresh'

    def serve(path, route):
        if path.endswith('/stream') and 'token=1080p' in route.request.url:
            route.fulfill(status=410, body='expired')
            return True

    config['handler'] = serve
    with page.expect_download():
        page.locator('#btn-download-all').click()
    page.locator('[data-action="confirm-save"]').click()
    expect(page.locator('[data-action="confirm-save"]')).to_have_count(0)
    assert not any(p.endswith('/mark') for p, _ in calls)


@pytest.mark.parametrize('status', [410, 502])
def test_refresh_expired_variant_preserves_quality(web, status):
    page, config, calls = web
    extract(page)
    page.locator('[data-action="select-format"]').select_option("1")
    config["items"][0]["variants"][1]["download_url"] = "/api/v1/stream?token=fresh720"
    def serve(path, route):
        if path.endswith("/stream") and "token=720p" in route.request.url:
            route.fulfill(status=status, body="expired", headers={"X-OmniDown-Error": "expired"} if status == 502 else {})
            return True
    config["handler"] = serve
    with page.expect_download():
        page.locator("#btn-download-all").click()
    assert [params["token"][0] for path, params in calls if path.endswith("/stream")] == ["720p", "fresh720"]
    assert sum(path.endswith("/extract") for path, _ in calls) == 2


def test_reload_pauses_without_dropping_existing_job(web):
    page, config, calls = web
    item = sample()
    item.update({"_jobId": "a" * 32, "_dlTargetUrl": item["audio_extract_url"],
                 "_dlFilename": "sound.mp3", "_dlOpts": {"isVideo": False},
                 "_progress": {"active": True, "pct": 72}})
    page.evaluate("x => localStorage.setItem('omnidown_queue_v3',JSON.stringify([x]))", item)
    def serve(path, route):
        if path.endswith("a" * 32):
            route.fulfill(json={"status": "completed", "download_url": "/api/v1/stream?token=done"})
            return True
    config["handler"] = serve
    page.reload()
    expect(page.locator('[data-action="resume"]')).to_be_visible()
    page.locator("#btn-clear-history").click()
    with page.expect_download():
        page.locator('[data-action="resume"]').click()
    assert not any(path.endswith("/jobs") for path, _ in calls)


def test_html_and_bad_range_are_never_saved(web):
    page, config, _ = web
    def serve(path, route):
        if path.endswith("/stream"):
            route.fulfill(status=200, body="<html>login</html>", content_type="text/html")
            return True
    config["handler"] = serve
    extract(page)
    page.locator(".task-card .is-primary").first.click()
    expect(page.locator('[data-action="retry"]')).to_be_visible()
    expect(page.locator('[data-action="confirm-save"]')).to_have_count(0)


def test_legacy_key_removed_and_large_download_uses_ticket(web, origin):
    page, config, calls = web
    issued = []
    page.evaluate("() => localStorage.setItem('omnidown_prefs_v3',JSON.stringify({apiKey:'fixture'}))")
    page.reload()
    assert "apiKey" not in page.evaluate("() => JSON.parse(localStorage.omnidown_prefs_v3)")
    def serve(path, route):
        if path.endswith("download-ticket"):
            assert "api_key" not in route.request.post_data
            assert route.request.headers.get("x-omnidown-key") == "fixture"
            assert route.request.method == "POST"
            assert route.request.post_data_json == {"path": STREAM}
            result = security.issue_ticket(STREAM)
            issued.append(result["ticket"])
            route.fulfill(json=result)
            return True
    config["handler"] = serve
    config["items"][0]["variants"][0]["filesize"] = 1024 ** 3
    extract(page)
    with page.expect_download() as saved:
        page.locator(".task-card .is-primary").first.click()
    [ticket] = issued
    check_native_download(saved.value, origin, ticket)
    assert page.request.get(saved.value.url).status == 401
    expect(page.locator('[data-action="confirm-save"]')).to_be_visible()
    assert not any(path.endswith(("/mark", "/stream")) for path, _ in calls)
    assert sum(path.endswith("/download-ticket") for path, _ in calls) == 1


def test_ticket_scope_and_expiry(web, origin, monkeypatch):
    page, _, _ = web
    base, _ = origin
    ticket = security.issue_ticket(STREAM)["ticket"]
    url = f"{base}{STREAM}&ticket={ticket}"
    assert page.request.get(url.replace("1080p", "720p")).status == 401
    assert page.request.get(url.replace("Test_Test", "other")).status == 401
    assert page.request.get(url).body() == b"test media"
    monkeypatch.setattr(security, "_TICKET_TTL", 0)
    expired = security.issue_ticket(STREAM)["ticket"]
    assert page.request.get(f"{base}{STREAM}&ticket={expired}").status == 401


def test_cancel_pending_ticket_prevents_handoff(web, origin):
    page, config, calls = web
    page.evaluate("sessionStorage.setItem('omnidown_session', 'fixture')")
    page.reload()
    config["items"][0]["variants"][0]["filesize"] = 1024 ** 3
    pending, downloads = [], []
    page.on("download", downloads.append)

    def hold_ticket(path, route):
        if path.endswith("/download-ticket"):
            pending.append(route)
            return True

    config["handler"] = hold_ticket
    extract(page)
    with page.expect_request("**/download-ticket"):
        page.locator(".task-card .is-primary").first.click()
    with page.expect_event("requestfailed", predicate=lambda r: r.url.endswith("/download-ticket")):
        page.locator('[data-action="cancel"]').click()
    expect(page.locator('[data-action="cancel"]')).to_have_count(0)
    assert len(pending) == 1
    expect(page.locator('[data-action="confirm-save"]')).to_have_count(0)
    assert not downloads and not origin[1]
    assert not any(path.endswith(("/mark", "/stream")) for path, _ in calls)


def restore_task(page, item):
    page.evaluate("x => localStorage.setItem('omnidown_queue_v3', JSON.stringify([x]))", item)
    page.reload()


@pytest.mark.parametrize('output', ['audio', 'subtitle', 'clip'])
def test_partial_save_keeps_main_task_pending(web, output):
    page, _, calls = web
    item = sample()
    item.update(_handedOff=True, _dlTargetUrl=item['audio_extract_url'], _dlFilename='sound.mp3',
                _progress={'active': False})
    if output == 'clip':
        item.update(_dlTargetUrl=item['variants'][0]['download_url'], _dlFilename='clip.mp4',
                    _dlOpts={'jobPayload': {'mode': 'h264_mp4', 'start_seconds': 1}})
    if output == 'subtitle':
        item.update(_dlTargetUrl='/api/v1/subtitle?token=sub', _dlFilename='subtitle.srt')
    restore_task(page, item)
    page.locator('[data-action="confirm-save"]').click()
    expect(page.locator('.task-card.is-done')).to_have_count(0)
    expect(page.locator('#btn-download-all')).to_be_enabled()
    assert not any(p.endswith('/mark') for p, _ in calls)


def test_old_confirmation_and_changed_choice(web):
    page, _, _ = web
    restore_task(page, dict(sample(), _completed=True, already_downloaded=True))
    expect(page.locator('#btn-download-all')).to_be_enabled(timeout=800)
    with page.expect_download():
        page.locator('#btn-download-all').click()
    page.locator('[data-action="confirm-save"]').click()
    expect(page.locator('.task-card.is-done')).to_have_count(1)
    page.reload()
    expect(page.locator('#btn-download-all')).to_be_disabled()
    page.locator('[data-action="select-format"]').select_option('1')
    expect(page.locator('#btn-download-all')).to_be_enabled()


def test_cancel_not_acknowledged(web):
    page, config, _ = web
    item = sample()
    item.update(_jobId='existing', _dlTargetUrl=item['audio_extract_url'], _progress={'active': True})
    statuses = [503, 200]

    def serve(path, route):
        if path.endswith('/existing'):
            assert route.request.method == 'DELETE'
            route.fulfill(status=statuses.pop(0), json={'status': 'cancelled'})
            return True

    config['handler'] = serve
    restore_task(page, item)
    page.locator('[data-action="cancel"]').click()
    expect(page.locator('.progress-label-text')).to_contain_text('取消未确认', timeout=1000)
    assert page.evaluate('JSON.parse(localStorage.omnidown_queue_v3)[0]._jobId') == 'existing'
    page.reload()
    page.locator('[data-action="cancel"]').click()
    expect(page.locator('[data-action="cancel"]')).to_have_count(0)
    assert not statuses


@pytest.mark.parametrize('with_members', [False, True])
def test_no_switch_to_other_member(web, with_members):
    page, config, calls = web
    variants = config['items'][0]['variants']
    variants[1].update(quality='1080p')
    if with_members:
        variants[1].update(member_id='second')
        variants[0].update(member_id='first')
    extract(page)
    page.locator('[data-action="select-format"]').select_option('1')
    variants.pop(1)
    config['stream'] = 410
    page.locator('#btn-download-all').click()
    expect(page.locator('.progress-label-text')).to_contain_text('重新选择', timeout=1200)
    assert [q['token'] for p, q in calls if p.endswith('/stream')] == [['720p']]
    expect(page.locator('#btn-download-all')).to_be_disabled()


@pytest.mark.parametrize('prop', ['download_url', 'live_video_url'])
def test_gallery_refresh_by_identity_and_partial_save(web, prop):
    page, config, calls = web
    gallery = [dict(index=i, member_id=f'image{i}', download_url=f'/api/v1/stream?token=image{i}',
                    live_video_url=f'/api/v1/stream?token=live{i}') for i in (1, 2)]
    config['items'][0].update(media_kind='gallery', variants=[], gallery=gallery,
                              zip_download_url='/api/v1/zip?token=all')
    extract(page)
    old = gallery[1][prop]
    gallery[0]['index'], gallery[1]['index'] = 2, 1
    gallery[1][prop] = '/api/v1/stream?token=fresh'

    def serve(path, route):
        if old in route.request.url:
            route.fulfill(status=410, body='expired')
            return True

    config['handler'] = serve
    with page.expect_download() as download:
        page.locator(f'[data-dl-url="{old}"]').click()
    assert download.value.path().read_bytes() == b'test media'
    assert [q['token'] for p, q in calls if p.endswith('/stream')][-1] == ['fresh']
    page.locator('[data-action="confirm-save"]').click()
    expect(page.locator('.task-card.is-done')).to_have_count(0)
    expect(page.locator('#btn-download-all')).to_be_enabled()
    assert not any(p.endswith('/mark') for p, _ in calls)


def test_no_universal_cookie_slot(web):
    page, _, _ = web
    page.locator('#btn-open-cookies').click()
    expect(page.locator('[data-save-cookie="douyin"]')).to_be_visible()
    expect(page.locator('[data-save-cookie="universal"]')).to_have_count(0)


def test_refresh_native_and_clear_h264(web, origin):
    page, config, _ = web
    v = config['items'][0]['variants'][0]
    v.update(filesize=1024 ** 3, format='webm', download_url=v['download_url'] + '&h264=true')
    extract(page)
    with page.expect_download() as first:
        page.locator('.task-card .is-primary').first.click()
    assert first.value.failure() is None
    assert parse_qs(urlsplit(first.value.url).query) == {'token': ['1080p'], 'filename': ['Test_Test.webm']}
    v.update(download_url='/api/v1/stream?token=renewed')
    with page.expect_download() as second:
        page.locator('[data-action="refresh-download"]').click()
    assert second.value.failure() is None
    assert first.value.suggested_filename == second.value.suggested_filename == 'Test_Test.webm'
    assert second.value.path().read_bytes() == b'test media'
    assert 'token=renewed' in second.value.url and len(origin[1]) == 2


def test_mixed_members_require_zip_and_each_video(web):
    page, config, _ = web
    item = config['items'][0]
    item['variants'][0]['member_id'] = 'one'
    item['variants'][1]['member_id'] = 'two'
    item.update(gallery=[{'index': 1, 'member_id': 'picture', 'download_url': '/api/v1/image'}],
                zip_download_url='/api/v1/zip?token=images')
    marks = []

    def serve(path, route):
        if path.endswith('/mark'):
            marks.append(route.request.post_data_json)
        if path.endswith('/zip'):
            route.fulfill(body=b'zip', content_type='application/zip')
            return True

    config['handler'] = serve
    extract(page)
    for idx in ('0', '1'):
        page.locator('[data-action="select-format"]').select_option(idx)
        with page.expect_download():
            page.locator('.task-card .is-primary').first.click()
        page.locator('[data-action="confirm-save"]').click()
        assert not marks
        expect(page.locator('.task-card.is-done')).to_have_count(0)
    page.locator('.card-more-menu summary').click()
    with page.expect_download():
        page.locator('[data-dl-q="ZIP"]').click()
    page.locator('[data-action="confirm-save"]').click()
    expect(page.locator('.task-card.is-done')).to_have_count(1)
    assert len(marks) == 1
    assert all(s in marks[0]['output_key'] for s in ('one', 'two', 'picture', 'mp4', '720p', 'zip'))


@pytest.mark.parametrize("changed", [False, True, 'bad_blob', 'date', 'no_crypto'])
def test_persistent_bytes_are_checked_before_append(web, changed, tmp_path):
    page, config, _ = web
    item = sample()
    item.update({"_cacheKey": "original", "_dlTargetUrl": item["variants"][0]["download_url"],
                 "_dlFilename": "resume.mp4", "_dlOpts": {"isVideo": True, "forceH264": False},
                 "_progress": {"active": True, "pct": 50}})
    if changed == 'no_crypto':
        page.add_init_script("Object.defineProperty(crypto, 'subtle', {value: undefined})")
    page.evaluate("""([x, mode]) => new Promise((resolve,reject) => {
      localStorage.setItem("omnidown_queue_v3",JSON.stringify([x]));
      const open = indexedDB.open("omnidown-parts",1);
      open.onupgradeneeded = () => open.result.createObjectStore("parts");
      open.onsuccess = () => {
        const tx = open.result.transaction("parts","readwrite");
        tx.objectStore("parts").put({
          data:new Blob([mode === 'bad_blob' ? 'xyz' : 'abc']), offset:0, total:6,
          validator:mode === 'date' ? 'Sun, 06 Nov 1994 08:49:37 GMT' : '"v1"',
          sha256:'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad'
        },["original",0]);
        tx.oncomplete = resolve;
        tx.onerror = reject;
      };
    })""", [item, changed])
    ranges = []
    def serve(path, route):
        if not path.endswith("/stream"):
            return False
        headers = route.request.headers
        ranges.append((headers.get("range"), headers.get("if-range")))
        if headers.get("range"):
            route.fulfill(status=206, body=b"def", headers={
               "Content-Type": "video/mp4", "Content-Range": "bytes 3-5/6",
               "ETag": '"v2"' if changed else '"v1"'})
        else:
            route.fulfill(status=200, body=b"UVWXYZ", content_type="video/mp4")
        return True
    config["handler"] = serve
    page.reload()
    with page.expect_download() as saved:
        page.locator('[data-action="resume"]').click()
    saved.value.save_as(tmp_path / "test.mp4")
    if isinstance(changed, str):
        assert ranges == [(None, None)]
        assert (tmp_path / 'test.mp4').read_bytes() == b'UVWXYZ'
        return
    assert ranges[0] == ("bytes=3-", '"v1"')
    assert (tmp_path / "test.mp4").read_bytes() == (b"UVWXYZ" if changed else b"abcdef")
    assert len(ranges) == (2 if changed else 1)

import asyncio
import sqlite3

import pytest

from app import extractors, storage
from app.extractors import twitter_x as vx, universal_ytdlp as yt
from app.models import ArchiveMarkRequest


@pytest.fixture(autouse=True)
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(tmp_path))
    storage.reset_db_connection_for_tests()
    yield
    storage.reset_db_connection_for_tests()


PAGE = "https://www.bilibili.com/video/BV1234567890"
POST = "https://x.com/test/status/1234567890000000001"


@pytest.mark.parametrize('route', [
    '/explore/6411cf99000000001300b6d9?xsec_token=fixture',
    '/user/profile/author/6411cf99000000001300b6d9?xsec_token=fixture',
    '/user/profile/author?note_id=6411cf99000000001300b6d9&xsec_token=fixture',
])
def test_note_signature_not_kept_in_task_history_proxy_or_archive(route):
    import time
    from app import proxy
    clean = 'https://www.xiaohongshu.com/explore/6411cf99000000001300b6d9'
    signed = 'https://www.xiaohongshu.com' + route + '&xsec_source=share'
    record = {'source_url': signed, 'resolved_url': signed, 'platform': 'xiaohongshu'}
    storage.persist_task_media('sample', record, time.time())
    assert record['source_url'] == signed
    storage.mark_archived(platform='xiaohongshu', source_url=signed)
    tok = proxy.register_proxy_token('https://example.org/film.mp4', headers={'Referer': signed})
    assert proxy.store.get(tok).headers['Referer'] == signed
    storage.reset_db_connection_for_tests()
    task = storage.load_task_media('sample', 60)
    assert task['source_url'] == task['resolved_url'] == clean
    assert storage.list_archived()[0]['source_url'] == clean
    assert storage.is_archived('xiaohongshu', clean)
    assert storage.load_proxy_token(tok, 60) is None


def test_proxy_share_query_is_ephemeral_but_public_media_tokens_survive():
    from app import proxy
    public = 'https://example.org/v.mp4?token=delivery-fixture'
    signed = 'https://xhslink.cn/o/42?xsec_token=ephemeral-test-value'
    for field in ('target_url', 'source_page_url', 'cover_target_url', 'audio_url_for_mux'):
        params = {'target_url': public, field: signed}
        tok = proxy.register_proxy_token(**params)
        assert getattr(proxy.store.get(tok), field) == signed
        assert storage.load_proxy_token(tok, 60) is None
    tok = proxy.register_proxy_token(public, headers={'Referer': 'https://www.xiaohongshu.com/'})
    assert storage.load_proxy_token(tok, 60)['target_url'] == public


def test_legacy_page_collision_and_sensitive_cache():
    db = sqlite3.connect(storage._db_path())
    db.executescript('''
        CREATE TABLE download_archive(archive_key TEXT PRIMARY KEY, platform TEXT, media_id TEXT,
            source_url TEXT, title TEXT, author TEXT, created_at REAL);
        CREATE TABLE proxy_tokens(token TEXT PRIMARY KEY, payload_json TEXT, created_at REAL);
        INSERT INTO proxy_tokens VALUES ('login', '{"headers":{"cOoKiE":"secret"}}', 1);
        INSERT INTO proxy_tokens VALUES ('public', '{"headers":{"Referer":"public"}}', 1);
    ''')
    db.execute("INSERT INTO download_archive VALUES (?,?,?,?,?,?,?)",
               ('bilibili:BV1234567890', 'universal', 'old', PAGE + '?p=2', 'legacy', '', 1))
    db.commit()
    db.close()
    assert storage.list_archived()[0]['title'] == 'legacy'
    assert not storage.is_archived('universal', PAGE)
    assert not storage.is_archived('universal', PAGE + '?p=2')
    assert [r[0] for r in storage._get_conn().execute('SELECT token FROM proxy_tokens')] == ['public']
    storage.mark_archived(platform='universal', source_url=PAGE + '?p=2')
    storage.reset_db_connection_for_tests()
    assert storage.is_archived('universal', PAGE + '?p=2')
    assert not storage.is_archived('universal', PAGE)
    assert storage.count_archived() == 2


def test_upgrade_keeps_only_the_exact_confirmed_url_from_an_old_shared_key():
    source = 'https://media.example/watch?id=101'
    spec = '[["media:main",["mp4","720p","source"]]]'
    old_key = 'universal:60d4e786652eb492'
    db = sqlite3.connect(storage._db_path())
    db.execute('''CREATE TABLE download_archive(archive_key TEXT PRIMARY KEY, platform TEXT,
        media_id TEXT, source_url TEXT, title TEXT, author TEXT, created_at REAL,
        work_key TEXT, output_key TEXT)''')
    db.executemany('INSERT INTO download_archive VALUES (?,?,?,?,?,?,?,?,?)', [
        ('delivery:old', 'universal', old_key, source, 'saved', 'test', 1, old_key, spec),
        ('probe', 'universal', old_key, source + '0', 'legacy', '', 2, None, None),
    ])
    db.commit()
    db.close()
    assert storage.archived_outputs('universal', source) == [spec]
    assert storage.is_archived('universal', source)
    assert not storage.is_archived('universal', source + '0')
    assert not storage.is_archived('universal', 'https://media.example/watch?id=102')
    storage.mark_archived(platform='universal', source_url=source, output_key=spec)
    storage.reset_db_connection_for_tests()
    assert storage.count_archived() == 2
    assert storage.archived_outputs('universal', source) == [spec]


def test_output_records_are_idempotent_per_work():
    for spec in ('mp4', 'audio', 'audio'):
        req = ArchiveMarkRequest(source_url=PAGE, output_key=spec)
        assert req.output_key == spec
        storage.mark_archived(**req.model_dump())
    assert storage.is_archived('universal', PAGE)
    assert {r['output_key'] for r in storage.list_archived()} == {'mp4', 'audio'}
    assert storage.count_archived() == storage.clear_archive() == 2
    assert not storage.is_archived('universal', PAGE)


@pytest.mark.parametrize('first, second', [
    ('/watch?id=101', '/watch?id=102'),
    ('/Show/A', '/Show/a'),
    ('/watch#/clip/1', '/watch#/clip/2'),
    ('/status/123?episode=1', '/status/123?episode=2'),
    ('/watch?url=/video/123456789012345&n=1', '/watch?url=/video/123456789012345&n=2'),
])
def test_distinct_generic_sources_do_not_share_a_delivery(first, second):
    origin = 'https://media.example'
    storage.mark_archived(platform='universal', source_url=origin + first, output_key='mp4')
    storage.reset_db_connection_for_tests()
    assert storage.is_archived('universal', origin + first)
    assert not storage.is_archived('universal', origin + second)
    assert not storage.is_archived('universal', 'https://media.example:8443' + first)


def test_universal_ids_are_local_to_a_site_and_do_not_expose_queries():
    first = 'https://one.example/watch?user_data=private'
    second = 'https://two.example/watch?user_data=private'
    storage.mark_archived(platform='universal', media_id='123', source_url=first)
    assert storage.is_archived('universal', first, '123')
    assert not storage.is_archived('universal', second, '123')
    assert 'private' not in storage.build_archive_key('universal', first)


def test_output_evidence_returned_on_extract_is_scoped_to_source(monkeypatch):
    url = 'https://media.example/watch?id=101'
    spec = '[["media:main",["mp4","720p","source"]]]'
    storage.mark_archived(platform='universal', source_url=url, media_id='101', output_key=spec)
    storage.mark_archived(platform='universal', source_url=url)
    storage.mark_archived(platform='universal', source_url=url + '0', output_key='unrelated')
    monkeypatch.setattr(yt, 'validate_public_url', lambda url: None)
    monkeypatch.setattr(yt, 'register_proxy_token', lambda *a, **kw: 'test_token')
    monkeypatch.setattr(yt, '_extract_sync', lambda *args: {
        'id': '101', 'title': 'sample', 'url': 'https://cdn.example/video.mp4', 'height': 720,
    })

    def extract(source):
        return asyncio.run(extractors.dispatch_extract(source, 'universal')).model_dump()

    item = extract(url)
    assert item['already_downloaded']
    assert item.get('archived_outputs') == [spec]
    assert extract(url + '1').get('archived_outputs') == []
    storage.clear_archive()
    assert extract(url).get('archived_outputs') == []


def tweet(items, url=POST):
    return vx.build_media_from_vxtwitter({'media_extended': items}, source_url=url, resolved_url=url)


def test_vx_tokens_and_reordered_members(monkeypatch):
    durations = []

    def token(url, **kwargs):
        if kwargs['content_type'] == 'video/mp4':
            durations.append(kwargs['duration_seconds'])
        return 'test_token'

    monkeypatch.setattr(vx, 'register_proxy_token', token)
    items = [{'type': 'video', 'url': f'https://video.twimg.com/ext_tw_video/{i}/vid/720/a.mp4?sig=secret',
              'duration_millis': i * 1500} for i in (1, 2)]
    items.extend({'type': 'image', 'url': f'https://pbs.twimg.com/media/{i}.jpg?sig=secret'} for i in (3, 4))
    first = tweet(items)
    assert durations == [1.5, 3.0]
    second = tweet([dict(i, url=i['url'].replace('secret', 'other')) for i in reversed(items)])
    for attr in ('variants', 'gallery'):
        ids = [v.member_id for v in getattr(first, attr)]
        assert all(i and 'secret' not in i and 'https' not in i for i in ids)
        assert len(set(ids)) == 2
        assert ids == [v.member_id for v in reversed(getattr(second, attr))]
    assert tweet(items, POST + '/video/2').variants[0].member_id == first.variants[1].member_id


def test_vx_missing_clip():
    with pytest.raises((ValueError, RuntimeError)):
        tweet([{'type': 'video', 'url': 'https://video.twimg.com/first.mp4'}], POST + '/video/2')


def test_vx_video_index_is_the_media_position(monkeypatch):
    monkeypatch.setattr(vx, 'register_proxy_token', lambda *a, **kw: 'test_token')
    items = [
        {'type': 'image', 'url': 'https://pbs.twimg.com/media/one.jpg'},
        {'type': 'image', 'url': 'https://pbs.twimg.com/media/two.jpg'},
        {'type': 'video', 'url': 'https://video.twimg.com/clip.mp4', 'duration_millis': 40000},
    ]
    selected = tweet(items, POST + '/video/3')
    assert len(selected.variants) == 1
    assert selected.gallery == []
    assert selected.duration_seconds == 40
    with pytest.raises((ValueError, RuntimeError)):
        tweet(items, POST + '/video/2')


@pytest.mark.parametrize('kind', ['playlist', 'multi_video'])
def test_ytdlp_same_format_members(monkeypatch, kind):
    entries = [dict(id=i, url='https://cdn.example/video.mp4?sig=secret', height=720) for i in ('one', 'two')]
    monkeypatch.setattr(yt, 'validate_public_url', lambda url: None)
    monkeypatch.setattr(yt, 'register_proxy_token', lambda *a, **kw: 'test_token')
    monkeypatch.setattr(yt, '_extract_sync', lambda *args: {'_type': kind, 'entries': entries})

    def ids():
        return [v.member_id for v in asyncio.run(yt.extract_with_ytdlp(PAGE)).variants]

    original = ids()
    assert all(original) and len(set(original)) == 2
    entries.reverse()
    assert ids() == original[::-1]
    entries.pop()
    assert ids() == [None]


def test_bili_unavailable_clip_still_counts_toward_delivery(monkeypatch):
    entries = [dict(id='first', url='https://cdn.example/video.mp4', height=720), None]
    monkeypatch.setattr(yt, 'validate_public_url', lambda url: None)
    monkeypatch.setattr(yt, 'register_proxy_token', lambda *a, **kw: 'test_token')
    monkeypatch.setattr(yt, '_extract_sync', lambda *args: {'_type': 'multi_video', 'entries': entries})
    item = asyncio.run(yt.extract_with_ytdlp(PAGE))
    assert item.raw_metadata['clip_count'] == 2


def test_bili_single_entry_formats_share_member_and_identify_audio(monkeypatch):
    formats = [dict(format_id=str(i), url=f'https://cdn.example/{i}', height=h,
                    vcodec=c, acodec='none', ext='mp4')
               for i, (h, c) in enumerate([(1080, 'avc1.64'), (1080, 'hev1'),
                                           (1080, 'av01'), (720, 'avc1')])]
    formats.append(dict(format_id='a', url='https://cdn.example/audio?sig=secret',
                        vcodec='none', acodec='aac', ext='m4a'))
    monkeypatch.setattr(yt, 'validate_public_url', lambda url: None)
    monkeypatch.setattr(yt, 'register_proxy_token', lambda *a, **kw: 'test_token')
    monkeypatch.setattr(yt, '_extract_sync', lambda *args: {'formats': formats})

    def videos():
        return [v for v in asyncio.run(yt.extract_with_ytdlp(PAGE)).variants if not v.is_audio_only]

    first = videos()
    assert len(first) == 4 and {v.member_id for v in first} == {'main'}
    track = first[0].audio_id
    assert track and 'secret' not in track and all(v.audio_id == track for v in first)
    formats[-1]['format_id'] = 'b'
    assert videos()[0].audio_id != track


def test_x_fallback_requires_evidence_of_second_clip(monkeypatch):
    async def unavailable(*args):
        return None

    entries = [dict(id='parent', url=f'https://cdn.example/{i}.mp4?sig=secret', duration=i) for i in (1, 2)]
    monkeypatch.setattr(vx, '_fetch_vxtwitter', unavailable)
    monkeypatch.setattr(vx, 'validate_public_url', lambda url: None)
    monkeypatch.setattr(yt, 'validate_public_url', lambda url: None)
    monkeypatch.setattr(yt, 'register_proxy_token', lambda *a, **kw: 'test_token')
    monkeypatch.setattr(yt, '_extract_sync', lambda *args: {'_type': 'playlist', 'entries': entries})
    whole = asyncio.run(vx.extract_twitter_x(POST))
    assert len({v.member_id for v in whole.variants}) == 2
    selected = asyncio.run(vx.extract_twitter_x(POST + '/video/2'))
    assert selected.duration_seconds == 2
    assert selected.variants[0].member_id == whole.variants[1].member_id
    entries.pop()
    with pytest.raises(ValueError):
        asyncio.run(vx.extract_twitter_x(POST + '/video/2'))

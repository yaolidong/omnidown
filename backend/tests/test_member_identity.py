import asyncio
import sqlite3

import pytest

from app import storage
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


def test_output_records_are_idempotent_per_work():
    for spec in ('mp4', 'audio', 'audio'):
        req = ArchiveMarkRequest(source_url=PAGE, output_key=spec)
        assert req.output_key == spec
        storage.mark_archived(**req.model_dump())
    assert storage.is_archived('universal', PAGE)
    assert {r['output_key'] for r in storage.list_archived()} == {'mp4', 'audio'}
    assert storage.count_archived() == storage.clear_archive() == 2
    assert not storage.is_archived('universal', PAGE)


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

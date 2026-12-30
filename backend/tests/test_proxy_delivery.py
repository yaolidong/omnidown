import io
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import accelerator, proxy, storage
from app.models import ExtractedMedia, GalleryImage, TranscodeJobCreateRequest
from app.sanitizer import build_safe_async_client

BASE = 'https://93.184.216.34'
OTHER = 'https://93.184.216.35'
JPEG = b'\xff\xd8\xff\xe0JFIF'
MP4 = b'\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isommp42'
app = FastAPI()
app.include_router(proxy.router)
client = TestClient(app)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('OMNIDOWN_DATA_DIR', str(tmp_path))
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setattr(proxy, 'store', proxy._TokenStore())
    monkeypatch.setattr(proxy, 'resolve_ffmpeg', lambda: 'ffmpeg')
    storage.reset_db_connection_for_tests()
    yield
    storage.reset_db_connection_for_tests()


def upstream(monkeypatch, handler):
    def build(**kw):
        return build_safe_async_client(transport=httpx.MockTransport(handler), **kw)
    for module in (proxy, accelerator):
        monkeypatch.setattr(module, 'build_safe_async_client', build)


def gallery(monkeypatch, image, live=None):
    def url(path, mime):
        token = proxy.register_proxy_token(BASE + path, content_type=mime)
        return f'/api/v1/stream?token={token}'
    item = GalleryImage(index=1, preview_url='', download_url=url('/image', 'image/jpeg'),
                        live_video_url=url('/live', 'video/mp4') if live is not None else None)
    proxy.register_task_media(ExtractedMedia(task_id='gallery', platform='xiaohongshu', platform_label='XHS',
        source_url=BASE, resolved_url=BASE, title='test', author='demo', media_kind='gallery',
        gallery=[item], extractor_engine='sample', created_at='test'))
    upstream(monkeypatch, lambda req: image if req.url.path == '/image' else live)
    return client.get('/api/v1/zip?task_id=gallery')


@pytest.mark.parametrize('mime,body', [('application/json', b'{}'), ('image/jpeg', b'<html>'),
    ('application/octet-stream', b'denied'), ('Application/Problem+JSON', JPEG), ('image/png', MP4)])
def test_zip_rejects_invalid_media(monkeypatch, mime, body):
    r = gallery(monkeypatch, httpx.Response(200, content=body, headers={'content-type': mime}))
    assert r.status_code == 502 and '0/1' in r.json()['detail']


def test_zip_live_signature(monkeypatch):
    r = gallery(monkeypatch, httpx.Response(200, content=JPEG), httpx.Response(200, content=MP4))
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert z.read('01_image.jpg') == JPEG and z.read('01_live.mp4') == MP4
    r = gallery(monkeypatch, httpx.Response(200, content=JPEG), httpx.Response(200, content=JPEG))
    assert r.status_code == 502 and '1/2' in r.json()['detail']


@pytest.mark.parametrize('status', [403, 404, 410, 500])
async def test_zip_and_embedded_subtitle_status(monkeypatch, status, tmp_path):
    r = gallery(monkeypatch, httpx.Response(200, content=JPEG), httpx.Response(status))
    sub = proxy.register_proxy_token(BASE + '/sub')
    job = proxy._TranscodeJob('test')
    req = TranscodeJobCreateRequest(token='maintoken', subtitle_token=sub, use_aria2=False)
    await proxy._process_job(job, proxy.ProxyEntry(BASE, {}, 'f.mp4'), req, None, None, 'ffmpeg',
                             str(tmp_path / 'job'))
    assert job.error_code == ('processing' if status == 500 else 'expired')
    assert r.status_code == (502 if status == 500 else 410)


@pytest.mark.parametrize('stage', ['manifest', 'segment', 'dash', 'corrupt'])
def test_mux_status(monkeypatch, stage):
    def serve(req):
        if stage == 'segment' and req.url.path == '/list':
            return httpx.Response(200, text='#EXTM3U\n#EXTINF:1,\ns.ts\n#EXT-X-ENDLIST')
        return httpx.Response(404)
    upstream(monkeypatch, serve)
    error = 'Server returned 403 Forbidden' if stage == 'dash' else 'Invalid data in /404/file'
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 1, stderr=error))
    hls = stage in ('manifest', 'segment')
    tok = proxy.register_proxy_token(BASE + '/list', is_hls=hls, audio_url_for_mux=None if hls else OTHER)
    result = client.get('/api/v1/stream', params={'token': tok})
    assert result.status_code == (502 if stage == 'corrupt' else 410)


@pytest.mark.parametrize('route', ['stream', 'audio', 'gif'])
async def test_workspace_pinned_until_disconnect(monkeypatch, route, tmp_path):
    token = proxy.register_proxy_token(BASE, audio_url_for_mux=OTHER)
    def run(cmd, **kwargs):
        path = Path(cmd[-1])
        path.write_bytes(b'media')
        storage.enforce_temp_cache_quota(max_age_sec=-1)
        assert path.exists()
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(proxy, 'verify_media_output', AsyncMock())
    async def disconnect(message):
        storage.enforce_temp_cache_quota(max_age_sec=-1)
        assert list(tmp_path.glob('omnidown_*/*.*'))
        raise BrokenPipeError
    scope = dict(type='http', asgi={'spec_version': '2.4'}, method='GET', path='/api/v1/' + route, headers=[],
                 query_string=f'token={token}'.encode(), http_version='1.1', scheme='http')
    with pytest.raises(BrokenPipeError):
        await app(scope, AsyncMock(), disconnect)
    assert not list(tmp_path.glob('omnidown_*'))
    assert not any(p.parent == tmp_path.resolve() for p in storage._ACTIVE_DIRS)


@pytest.mark.parametrize('key', ['cOoKie', 'Authorization', 'Proxy-Authorization', 'X-Api-Key', 'X-Token'])
def test_private_headers_memory_only(key):
    headers = {key: 'secret'}
    token = proxy.register_proxy_token(BASE, headers=headers)
    assert proxy.store.get(token).headers == headers
    assert storage.load_proxy_token(token, 3600) is None
    storage.persist_proxy_token(token, dict(headers=headers, target_url=BASE, filename='x'), time.time())
    assert proxy._TokenStore().get(token) is None


def test_cross_origin_redirect_and_tools(monkeypatch):
    headers = {'Cookie': 'secret', 'Authorization': 'secret', 'X-Api-Key': 'secret'}
    def serve(req):
        if str(req.url).startswith(BASE):
            assert req.headers['cookie'] == 'secret'
            return httpx.Response(302, headers={'Location': OTHER})
        assert 'secret' not in req.headers.values()
        return httpx.Response(200, stream=httpx.ByteStream(b'media'), headers={'Set-Cookie': 'secret'})
    upstream(monkeypatch, serve)
    tok = proxy.register_proxy_token(BASE, headers=headers)
    r = client.get('/api/v1/stream', params={'token': tok})
    assert r.content == b'media' and 'secret' not in r.headers.values()
    assert 'secret' not in proxy._ffmpeg_headers_arg(headers)


@pytest.mark.parametrize('requested,returned,valid', [('bytes=2-', '2-4', False),
    ('bytes=2-4', '2-4', True), ('bytes=2-10', '2-5', True), ('bytes=-2', '4-5', True)])
def test_range_boundaries(requested, returned, valid):
    headers = httpx.Headers({'content-range': f'bytes {returned}/6', 'etag': '"ok"'})
    assert proxy._matches_range(requested, '"ok"', headers) is valid
    assert proxy._matches_range(requested, None, headers) is valid

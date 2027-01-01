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
from PIL import Image

from app import accelerator, media_validation, proxy, storage
from app.models import ExtractedMedia, GalleryImage, TranscodeJobCreateRequest
from app.sanitizer import build_safe_async_client
from app.binaries import resolve_ffmpeg
from app.subtitles import retime_srt


def test_retime_srt_boundaries():
    text = ('1\r\n00:00:00,100 --> 00:00:01,000\r\nleft\r\n\r\n'
            '2\n00:00:01,500 --> 00:00:04,500\nline\ntwo\n\n'
            '3\n00:00:02,000 --> 00:00:03,000\nad\n\n'
            '4\n00:00:04,000 --> 00:00:04,000\nzero\n')
    assert retime_srt(text, [(1, 2), (3, 4)]) == (
        '1\n00:00:00,500 --> 00:00:01,000\nline\ntwo\n\n'
        '2\n00:00:01,000 --> 00:00:02,000\nline\ntwo\n')
    assert retime_srt(text, [(5, 6)]) == ''

BASE = 'https://93.184.216.34'
OTHER = 'https://93.184.216.35'


def image_bytes(fmt):
    buf = io.BytesIO()
    Image.new('RGB', (32, 32), 'red').save(buf, fmt)
    return buf.getvalue()


JPEG = image_bytes('JPEG')
BAD_JPEG = b'\xff\xd8\xff\xe0JFIF'
BAD_MP4 = b'\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isommp42'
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


@pytest.mark.parametrize('origin_date,etag,usable', [
    (None, None, False),
    ('not-a-date', None, False),
    ('Wed, 21 Oct 2015 07:28:59 GMT', None, False),
    ('Wed, 21 Oct 2015 07:29:00 GMT', None, True),
    ('Wed, 21 Oct 2015 07:30:00 GMT', 'W/"v1"', False),
    ('Wed, 21 Oct 2015 07:30:00 GMT', '"v1"', False),
])
def test_proxied_resume_uses_origin_date_not_server_clock(monkeypatch, origin_date, etag, usable):
    modified = 'Wed, 21 Oct 2015 07:28:00 GMT'
    def origin(request):
        headers = {'Last-Modified': modified, 'Content-Type': 'video/mp4'}
        if origin_date:
            headers['Date'] = origin_date
        if etag:
            headers['ETag'] = etag
        if request.headers.get('range'):
            assert request.headers['range'] == 'bytes=3-'
            headers['Content-Range'] = 'bytes 3-5/6'
            return httpx.Response(206, content=b'def', headers=headers)
        return httpx.Response(200, content=b'abcdef', headers=headers)

    upstream(monkeypatch, origin)
    token = proxy.register_proxy_token(BASE + '/file', filename='sample.mp4', content_type='video/mp4')
    url = f'/api/v1/stream?token={token}'
    first = client.get(url)
    assert first.content == b'abcdef'
    assert first.headers.get('etag') == etag
    assert first.headers.get('last-modified') == (modified if usable else None)
    resumed = client.get(url, headers={'Range': 'bytes=3-', 'If-Range': modified})
    assert resumed.status_code == (206 if usable else 416)
    if usable:
        assert resumed.content == b'def' and resumed.headers['last-modified'] == modified
    if etag == '"v1"':
        by_etag = client.get(url, headers={'Range': 'bytes=3-', 'If-Range': etag})
        assert by_etag.status_code == 206 and by_etag.content == b'def'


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
    ('application/octet-stream', b'denied'), ('Application/Problem+JSON', JPEG), ('image/png', BAD_MP4),
    ('image/jpeg', BAD_JPEG), ('image/jpeg', b'\xff\xd8\xff\xe0FAKEJPEG'),
    ('image/png', image_bytes('PNG')[:-20]),
    ('image/jpeg', JPEG[:-10]), ('image/webp', image_bytes('WEBP')[:-6])])
def test_zip_rejects_invalid_media(monkeypatch, mime, body):
    r = gallery(monkeypatch, httpx.Response(200, content=body, headers={'content-type': mime}))
    assert r.status_code == 502 and '0/1' in r.json()['detail']


@pytest.mark.parametrize('fmt', ['PNG', 'GIF', 'WEBP'])
def test_zip_images(monkeypatch, fmt):
    data = image_bytes(fmt)
    r = gallery(monkeypatch, httpx.Response(200, content=data))
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert z.read('01_image.' + fmt.lower()) == data


def animation_bytes(fmt):
    buf = io.BytesIO()
    Image.new('RGB', (32, 32), 'red').save(buf, fmt, save_all=True, duration=100,
        append_images=[Image.new('RGB', (32, 32), 'blue')], lossless=True)
    return buf.getvalue()


@pytest.mark.parametrize('fmt', ['GIF', 'WEBP', 'PNG'])
def test_zip_animation(monkeypatch, fmt):
    data = animation_bytes(fmt)
    with Image.open(io.BytesIO(data)) as image:
        assert image.n_frames == 2
    r = gallery(monkeypatch, httpx.Response(200, content=data))
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert z.read('01_image.' + fmt.lower()) == data


@pytest.mark.parametrize('fmt,keep_trailer', [('GIF', False), ('GIF', True), ('WEBP', True)])
def test_zip_animation_rejects_broken_second_frame(monkeypatch, fmt, keep_trailer):
    data = bytearray(animation_bytes(fmt))
    if fmt == 'GIF':
        del data[-20:]
        if keep_trailer:
            data.extend(b'\x00;')
    else:
        # Damage the second lossless bitstream without changing RIFF chunk lengths.
        start = data.rindex(b'VP8L')
        size = int.from_bytes(data[start + 4:start + 8], 'little')
        data[start + 8 + size - 1] ^= 0xff
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        image.seek(1)
        with pytest.raises(OSError):
            image.load()
    r = gallery(monkeypatch, httpx.Response(200, content=bytes(data)))
    assert r.status_code == 502 and '0/1' in r.json()['detail']


def test_zip_animation_rejects_missing_gif_trailer(monkeypatch):
    data = animation_bytes('GIF')[:-1]
    r = gallery(monkeypatch, httpx.Response(200, content=data))
    assert r.status_code == 502 and '0/1' in r.json()['detail']


@pytest.mark.parametrize('limit,minimum', [('_MAX_FRAMES', 2), ('_MAX_TOTAL_PIXELS', 2 * 32 * 32)])
def test_animation_budget(monkeypatch, limit, minimum):
    data = animation_bytes('GIF')
    monkeypatch.setattr(media_validation, limit, minimum)
    assert media_validation.gallery_decodes(data, '.gif')
    monkeypatch.setattr(media_validation, limit, minimum - 1)
    assert not media_validation.gallery_decodes(data, '.gif')


@pytest.mark.parametrize('mode', ['gif', 'mp3', 'wav', 'flac', 'opus', 'm4a'])
def test_reject_non_mp4_subtitle(monkeypatch, mode):
    worker = AsyncMock()
    monkeypatch.setattr(proxy, '_run_async_ffmpeg_job', worker)
    request_id = 'a' * 32
    r = client.post('/api/v1/jobs', json=dict(request_id=request_id, mode=mode,
        token=proxy.register_proxy_token(BASE), subtitle_token=proxy.register_proxy_token(OTHER)))
    assert r.status_code == 400 and '字幕' in r.json()['detail']
    assert proxy.store.get_job(request_id) is None
    worker.assert_not_called()


def test_zip_webp_without_pillow_plugin(monkeypatch):
    data = image_bytes('WEBP')
    monkeypatch.setattr(Image, 'registered_extensions', lambda: {})
    r = gallery(monkeypatch, httpx.Response(200, content=data))
    assert r.status_code == 200


def test_zip_live_signature(monkeypatch, tmp_path):
    path = tmp_path / 'live.mp4'
    subprocess.run([resolve_ffmpeg(), '-v', 'error', '-f', 'lavfi', '-i', 'color=size=32x32:duration=1',
                    '-movflags', '+faststart', str(path)], check=True)
    MP4 = path.read_bytes()
    for bad in (BAD_MP4, MP4[:-100]):
        r = gallery(monkeypatch, httpx.Response(200, content=JPEG), httpx.Response(200, content=bad))
        assert r.status_code == 502 and '验证通过 1/2' in r.json()['detail']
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


@pytest.fixture
def local_clip(tmp_path, monkeypatch):
    clip = tmp_path / 'sample.mp4'
    subprocess.run([
        resolve_ffmpeg(), '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
        'color=size=160x96:rate=25:duration=2', '-f', 'lavfi', '-i',
        'anullsrc=r=48000:cl=stereo:d=2', '-c:v', 'libx264', '-c:a', 'aac',
        '-movflags', '+faststart', str(clip),
    ], check=True)
    # Permit only the generated local fixture in place of an upstream request.
    def check_source(url):
        assert url == str(clip)
        return url
    monkeypatch.setattr(proxy, 'validate_public_url', check_source)
    return str(clip)


@pytest.mark.parametrize('route,params,mime', [
    ('stream', {}, 'video/mp4'), ('audio', {'format': 'wav'}, 'audio/wav'),
    ('gif', {'width': 200, 'fps': 6}, 'image/gif'),
])
def test_export_delivers_decodable_file_before_cleanup(local_clip, tmp_path, route, params, mime):
    token = proxy.register_proxy_token(
        local_clip, filename='sample.mp4', content_type='video/mp4', duration_seconds=2,
        audio_url_for_mux=local_clip if route == 'stream' else None,
    )
    result = client.get('/api/v1/' + route, params={'token': token, **params})
    assert result.status_code == 200
    assert result.headers['content-type'] == mime
    assert len(result.content) == int(result.headers['content-length']) > 0
    subprocess.run([resolve_ffmpeg(), '-v', 'error', '-xerror', '-i', 'pipe:0',
                    '-map', '0', '-f', 'null', '-'], input=result.content, check=True)
    assert not list(tmp_path.glob('omnidown_*'))
    assert not any(p.parent == tmp_path.resolve() for p in storage._ACTIVE_DIRS)


@pytest.mark.parametrize('route,params', [('audio', {'format': 'wav'}), ('gif', {'width': 200})])
def test_direct_export_checks_duration_after_trimming(local_clip, tmp_path, route, params):
    # The source ended at 2 s, well before its advertised 6 s. A selection within
    # the available interval is valid, but the full export must not be delivered.
    token = proxy.register_proxy_token(local_clip, filename='clip.mp4', duration_seconds=6)
    url = '/api/v1/' + route
    clipped = client.get(url, params={'token': token, 'start_time': '0.5', 'end_time': '1.5', **params})
    assert clipped.status_code == 200
    full = client.get(url, params={'token': token, **params})
    assert full.status_code == 502
    assert not list(tmp_path.glob('omnidown_*'))
    assert not any(p.parent == tmp_path.resolve() for p in storage._ACTIVE_DIRS)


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

from types import SimpleNamespace

import pytest

from app.extract_errors import ClassifiedExtractError, classify_extract_error
from app.extractors import xiaohongshu as xhs
from app.extractors.playlist import is_creator_profile_url


@pytest.mark.parametrize('path,body,expected', [
    ('/user/profile/abc?xsec_token=example',
     '<script>window.__INITIAL_STATE__={"feed":[{"noteId":"other","imageList":[{"url":"https://example.org/photo.jpg"}]}]}</script>', '主页'),
    ('/login?redirect=example', '<script>window.__INITIAL_STATE__={}</script>', '登录'),
    ('/404/content', '<script>window.__INITIAL_STATE__={}</script>', '错误页'),
    ('/explore/123?xsec_token=example', '请完成安全验证', '验证'),
    ('/explore/123?xsec_token=example', '<script>window.__INITIAL_STATE__={}</script>', '未找到笔记内容'),
])
async def test_xhs_redirect_diagnosis(monkeypatch, path, body, expected):
    target = 'https://www.xiaohongshu.com' + path

    async def page(*args, **kwargs):
        return SimpleNamespace(url=target, text=body, status_code=200)

    async def missing_browser(*args, **kwargs):
        raise RuntimeError('Chromium executable not found')

    async def unsupported(*args, **kwargs):
        raise RuntimeError('Unsupported URL')

    monkeypatch.setattr(xhs, 'validate_public_url', lambda url: url)
    monkeypatch.setattr(xhs, 'safe_session_get', page)
    monkeypatch.setattr(xhs, '_tier2_playwright', missing_browser)
    monkeypatch.setattr(xhs, 'extract_with_ytdlp', unsupported)
    with pytest.raises(ClassifiedExtractError) as failure:
        await xhs.extract_xiaohongshu('https://xhslink.com/o/demo')
    message, hint = classify_extract_error('xiaohongshu', str(failure.value), target)
    assert expected in message
    assert '失效' not in message and '不存在' not in message
    assert ('笔记' if expected in ('主页', '错误页') else '登录') in hint
    assert 'xsec_token' not in message + hint


@pytest.mark.parametrize('suffix,profile', [('', True), ('/?s=19', True), ('/123', False),
                                             ('?noteId=123', False), ('?note_id=123', False)])
def test_playlist_matches_download_profile_classification(suffix, profile):
    url = f'https://www.xiaohongshu.com/user/profile/abc{suffix}'
    assert is_creator_profile_url(url) is profile
    assert xhs.is_xhs_profile(url) is profile


def test_xhs_profile_subpath_is_a_specific_note():
    target = 'https://www.xiaohongshu.com/user/profile/abc/123?xsec_token=example'
    note = {'noteId': '123', 'type': 'normal', 'imageList': [{'urlDefault': 'https://sns-webpic.xhscdn.com/demo.jpg'}]}
    result = xhs.parse_xhs_initial_state({'note': note}, target, target)
    assert result and len(result.gallery) == 1

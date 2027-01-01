"""Exercise profile discovery on rendered, offline pages with unrelated recommendations."""
from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

import pytest
from playwright.async_api import BrowserContext, BrowserType, Page

from app.extractors import playlist


@pytest.mark.parametrize('url', [
    'https://outside.example/?next=https://www.douyin.com/user/user123',
    'https://notkuaishou.com/profile/creator',
    'https://www.douyin.com/user/user123/video/7290000000000000000',
    'https://www.xiaohongshu.com/user/profile/creator/6411cf99000000001300b6d9',
    'https://space.bilibili.com/1234567/dynamic?id=12',
])
def test_profile_recognition_requires_creator_route(url):
    assert not playlist.is_creator_profile_url(url)


@pytest.mark.parametrize('url', [
    'https://www.douyin.com/user/MS4w_123?from=share',
    'https://www.kuaishou.com/profile/3x_1234/',
    'https://space.bilibili.com/946974/video',
    'https://www.youtube.com/@creator/videos',
    'https://www.xiaohongshu.com/user/profile/creator',
])
def test_recognizes_creator_tabs(url):
    assert playlist.is_creator_profile_url(url)


@pytest.mark.parametrize('profile, html, expected', [
    (
        'https://space.bilibili.com/12345/video',
        '''<a href="https://www.bilibili.com/video/BV1xx411c7mD?p=2&amp;p=3">Ambiguous</a>
           <a href="https://www.bilibili.com/video/BV1xx411c7mD?p=1">First</a>
           <a href="https://www.bilibili.com/video/BV1xx411c7mD">Duplicate first</a>
           <a href="https://www.bilibili.com/video/BV1xx411c7mD?p=2">Second</a>''',
        [('BV1xx411c7mD', '/video/BV1xx411c7mD?p=1'),
         ('BV1xx411c7mD', '/video/BV1xx411c7mD?p=2')],
    ),
    (
        'https://www.xiaohongshu.com/user/profile/author',
        '''<nav><a href="/explore/111111111111111111111111">Navigation</a></nav>
           <aside><a href="/explore/222222222222222222222222">Suggested</a></aside>
           <a href="/user/profile/other/333333333333333333333333">Other author</a>
           <a href="https://outside.example/explore/444444444444444444444444">Other site</a>
           <a href="/go?next=/explore/555555555555555555555555">Redirect</a>
           <a href="/explore/6411cf99000000001300b6d9">First</a>
           <a href="/user/profile/author/6411cf99000000001300b6d9?xsec_token=fixture">Signed</a>
           <script>setTimeout(() => document.body.insertAdjacentHTML('beforeend',
             '<a href="/discovery/item/6709cf99000000001300b6d9?src=share">Second</a>'), 100)</script>''',
        [('6411cf99000000001300b6d9', '/user/profile/author/6411cf99000000001300b6d9?xsec_token=fixture'),
         ('6709cf99000000001300b6d9', '/discovery/item/6709cf99000000001300b6d9?src=share')],
    ),
    (
        'https://www.douyin.com/user/author',
        '''<a href="https://www.kuaishou.com/short-video/3xotheruser">Cross-site</a>
           <a href="/video/7123456789012345678/stats">Stats</a>
           <a href="/video/7123456789012345679?share=1">Video</a>
           <a href="/video/7123456789012345679#copy">Duplicate</a>
           <a href="/note/7123456789012345680">Photos</a>''',
        [('7123456789012345679', '/video/7123456789012345679?share=1'),
         ('7123456789012345680', '/note/7123456789012345680')],
    ),
    (
        'https://www.kuaishou.com/profile/author',
        '''<a href="https://outside.example/short-video/3xwrong1234">Unrelated</a>
           <a href="/short-video/3xzgftrr5zvdp7q?src=1">First</a>
           <a href="/short-video/3xzgftrr5zvdp7q?src=2">First again</a>
           <a href="/short-video/3xwz4s2cwj8dyda">Second</a>''',
        [('3xzgftrr5zvdp7q', '/short-video/3xzgftrr5zvdp7q?src=1'),
         ('3xwz4s2cwj8dyda', '/short-video/3xwz4s2cwj8dyda')],
    ),
])
async def test_rendered_creator_pages_isolate_works(monkeypatch, profile, html, expected):
    # Supply bytes at the browser boundary only. The application does the navigation,
    # waits for JS, reads the DOM and builds the final response with its usual limit.
    launch = BrowserType.launch
    open_page = BrowserContext.new_page
    chrome = os.getenv('CHROME_BIN') or shutil.which('google-chrome')
    mac = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
    if not chrome and Path(mac).is_file():
        chrome = mac

    async def launch_fixture(self, **kwargs):
        if chrome:
            kwargs.pop('channel', None)
            kwargs['executable_path'] = chrome
        elif not Path(self.executable_path).is_file() and not os.getenv('CI'):
            pytest.skip('Chromium unavailable')
        return await launch(self, **kwargs)

    async def new_page(self) -> Page:
        page = await open_page(self)

        async def respond(route):
            if route.request.url == profile:
                await route.fulfill(content_type='text/html', body=f'<html><body>{html}</body></html>')
            else:
                await route.abort()

        await page.route('**/*', respond)
        return page

    monkeypatch.setattr(BrowserType, 'launch', launch_fixture)
    monkeypatch.setattr(BrowserContext, 'new_page', new_page)
    result = await asyncio.wait_for(playlist._scrape_cn_profile_links_playwright(profile, None, 2), 30)
    assert result is not None
    origin = 'www.bilibili.com' if 'space.bilibili.com' in profile else profile.split('/', 3)[2]
    assert [(entry.id, entry.url) for entry in result.entries] == [
        (ident, f'https://{origin}{path}') for ident, path in expected
    ]
    assert result.total_count == 2 and [e.index for e in result.entries] == [1, 2]

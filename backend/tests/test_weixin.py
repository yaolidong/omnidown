from types import SimpleNamespace

import pytest

from app.extract_errors import ClassifiedExtractError, classify_extract_error
from app.extractors import weixin as wx
from app.proxy import _extract_token_from_url, store
from app.sanitizer import detect_platform, extract_urls_from_text


def test_detect_platform_and_url_cleaning_for_weixin():
    assert detect_platform("https://mp.weixin.qq.com/s/abcdef123456") == "weixin"
    assert detect_platform("https://mp.weixin.qq.com/mp/videoplayer?vid=wxv_1234567890123456") == "weixin"
    assert detect_platform("https://channels.weixin.qq.com/web/pages/feed?oid=123") == "weixin"
    assert detect_platform("https://finder.video.qq.com/251/20302/stodownload") == "weixin"

    dirty = "看看这篇：\u200bhttps://mp.weixin.qq.com/s?__biz=MzA1&amp;mid=100&amp;idx=1&amp;sn=abc。"
    urls = extract_urls_from_text(dirty)
    assert urls == ["https://mp.weixin.qq.com/s?__biz=MzA1&mid=100&idx=1&sn=abc"]


def test_parse_weixin_article_ssr_multi_quality_videos():
    html = r"""
    <html>
    <head>
      <meta property="og:title" content="公众号原生视频演示 &amp; 测试" />
      <meta property="og:image" content="https://mmbiz.qpic.cn/cover.jpg" />
    </head>
    <body>
      <script>
        var nickname = "科技前沿";
        var msg_title = "公众号原生视频演示\x26amp;测试";
        var videoPageInfos = [{
          video_id: 'wxv_3501234567890123456',
          title: '第一段演示视频',
          mp_video_trans_info: [
            {
              url: 'http://mpvideo.qpic.cn/v720.mp4?dis_k=aaa\x26amp;dis_t=111',
              width: 1280 * 1,
              height: 720 * 1,
              filesize: 8000000,
              duration_ms: 45200,
              format_id: 10003,
              video_quality_wording: '高清'
            },
            {
              url: 'https://mpvideo.qpic.cn/v1080.mp4?dis_k=bbb\x26dis_t=222',
              width: 1920,
              height: 1080,
              filesize: 18500000,
              duration_ms: 45200,
              format_id: 10004,
              video_quality_wording: '超清'
            }
          ]
        }];
      </script>
    </body>
    </html>
    """
    url = "https://mp.weixin.qq.com/s/test123"
    media = wx.parse_weixin_article_html(html, url, url)
    assert media is not None
    assert media.platform == "weixin"
    assert media.media_kind == "video"
    assert media.author == "科技前沿"
    assert "公众号原生视频演示" in media.title
    assert media.duration_seconds == 45.2
    assert len(media.variants) == 2
    # Highest resolution comes first
    assert media.variants[0].quality == "1080p"
    assert media.variants[0].filesize == 18500000
    assert media.variants[1].quality == "720p"

    tok0 = _extract_token_from_url(media.variants[0].download_url)
    tok1 = _extract_token_from_url(media.variants[1].download_url)
    assert store.get(tok0).target_url == "https://mpvideo.qpic.cn/v1080.mp4?dis_k=bbb&dis_t=222"
    assert store.get(tok1).target_url == "https://mpvideo.qpic.cn/v720.mp4?dis_k=aaa&dis_t=111"


async def test_extract_weixin_fetches_mp_video_play_url_for_data_mpvid(monkeypatch):
    article_html = """
    <html><head><title>多视频文章</title></head><body>
      <script>var biz = "MzA1MTIz"; var mid = "265001"; var idx = "1"; var nickname = "官方号";</script>
      <iframe data-mpvid="wxv_1111111111111111"></iframe>
      <iframe data-mpvid="wxv_2222222222222222"></iframe>
    </body></html>
    """
    calls = []

    async def fake_get(session, url, **kwargs):
        calls.append(url)
        if "get_mp_video_play_url" in url:
            vid = "wxv_1111111111111111" if "111111" in url else "wxv_2222222222222222"
            return SimpleNamespace(
                url=url,
                status_code=200,
                text="",
                json=lambda v=vid: {
                    "title": f"视频_{v[-4:]}",
                    "url_info": [
                        {
                            "url": f"https://mpvideo.qpic.cn/{v}.mp4?dis_k=ok",
                            "width": 1280,
                            "height": 720,
                            "filesize": 4567890,
                            "duration_ms": 30000,
                            "video_quality_wording": "高清",
                        }
                    ],
                },
            )
        return SimpleNamespace(url=url, status_code=200, text=article_html)

    monkeypatch.setattr(wx, "validate_public_url", lambda u: u)
    monkeypatch.setattr(wx, "safe_session_get", fake_get)

    media = await wx.extract_weixin("https://mp.weixin.qq.com/s/multi_vid")
    assert media.platform == "weixin"
    assert media.media_kind == "video"
    assert len(media.variants) == 2
    assert "视频 1" in media.variants[0].label
    assert "视频 2" in media.variants[1].label
    assert media.variants[0].member_id != media.variants[1].member_id
    assert any("__biz=MzA1MTIz" in c and "vid=wxv_1111111111111111" in c for c in calls)


def test_parse_weixin_article_voices_and_gallery():
    html = """
    <html><body>
      <script>var msg_title = "图文与语音"; var nickname = "专栏作家";</script>
      <div id="js_content">
        <mpvoice voice_encode_fileid="MzAx_voice_01" name="今日导读语音"></mpvoice>
        <img data-src="https://mmbiz.qpic.cn/mmbiz_jpg/pic1/640?wx_fmt=jpeg" data-w="1080" />
        <img data-src="https://mmbiz.qpic.cn/mmbiz_png/icon_tiny/640" data-w="32" />
        <img data-src="https://mmbiz.qpic.cn/mmbiz_jpg/pic2/640?wx_fmt=jpeg" data-w="900" />
      </div>
    </body></html>
    """
    url = "https://mp.weixin.qq.com/s/gallery1"
    media = wx.parse_weixin_article_html(html, url, url)
    assert media is not None
    assert media.media_kind == "gallery"
    assert len(media.gallery) == 2  # tiny 32px icon filtered out
    assert len(media.variants) == 1
    assert media.variants[0].is_audio_only is True
    assert "今日导读语音" in media.variants[0].label
    tok = _extract_token_from_url(media.variants[0].download_url)
    assert store.get(tok).target_url == "https://res.wx.qq.com/voice/getvoice?mediaid=MzAx_voice_01"


async def test_extract_weixin_channels_and_finder_cards_classified(monkeypatch):
    monkeypatch.setattr(wx, "validate_public_url", lambda u: u)
    with pytest.raises(ClassifiedExtractError) as exc1:
        await wx.extract_weixin("https://channels.weixin.qq.com/web/pages/feed?oid=123")
    msg1, hint1 = classify_extract_error("weixin", str(exc1.value))
    assert "视频号" in msg1
    assert "公众号" in hint1

    # Article containing only an embedded WeChat Channels card
    finder_html = '<html><body><div id="js_content"><mp-common-videosnap data-finder-feed-id="export/UzFf"></mp-common-videosnap></div></body></html>'

    async def fake_get(session, url, **kwargs):
        return SimpleNamespace(url=url, status_code=200, text=finder_html)

    monkeypatch.setattr(wx, "safe_session_get", fake_get)
    with pytest.raises(ClassifiedExtractError) as exc2:
        await wx.extract_weixin("https://mp.weixin.qq.com/s/finder_only")
    assert "视频号" in str(exc2.value)

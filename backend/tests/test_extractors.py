import json

from app.extractors.douyin import extract_aweme_id, parse_douyin_router_data
from app.extractors.twitter_x import build_media_from_vxtwitter, parse_tweet_ref
from app.extractors.xiaohongshu import parse_xhs_initial_state
from app.proxy import _extract_token_from_url, store


def test_douyin_aweme_id_extraction():
    assert extract_aweme_id("https://www.douyin.com/video/7456789012345678901") == "7456789012345678901"
    assert extract_aweme_id("https://www.iesdouyin.com/share/note/7456789012345678902/") == "7456789012345678902"
    assert extract_aweme_id("https://www.douyin.com/discover?modal_id=7456789012345678903") == "7456789012345678903"


def test_douyin_router_data_video_removes_watermark():
    payload = {
        "loaderData": {
            "video_(id)/page": {
                "videoInfoRes": {
                    "item_list": [
                        {
                            "aweme_id": "7456789012345678901",
                            "desc": "无水印测试视频 #摄影",
                            "author": {"nickname": "测试作者", "unique_id": "tester01"},
                            "video": {
                                "width": 1080,
                                "height": 1920,
                                "duration": 15400,
                                "cover": {"url_list": ["https://p3.douyinpic.com/cover.jpg"]},
                                "play_addr": {
                                    "uri": "v0d00fg10000testvid",
                                    "url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=abc&watermark=1"],
                                },
                            },
                            "music": {
                                "play_url": {"url_list": ["https://sf6-cdn.douyin.com/bgm.mp3"]}
                            },
                        }
                    ]
                }
            }
        }
    }
    html = f"<html><script>window._ROUTER_DATA = {json.dumps(payload)}</script></html>"
    media = parse_douyin_router_data(
        html, "https://v.douyin.com/xyz/", "https://www.iesdouyin.com/share/video/7456789012345678901/"
    )
    assert media is not None
    assert media.platform == "douyin"
    assert media.media_kind == "video"
    assert media.duration_seconds == 15.4
    assert len(media.variants) >= 3  # main play + snssdk 1080p + BGM

    tok = _extract_token_from_url(media.variants[0].download_url)
    assert tok is not None
    entry = store.get(tok)
    assert entry is not None
    assert "/playwm/" not in entry.target_url
    assert "/play/" in entry.target_url
    assert "watermark=0" in entry.target_url


def test_douyin_router_data_image_gallery():
    payload = {
        "loaderData": {
            "note_(id)/page": {
                "aweme_detail": {
                    "aweme_id": "7456789012345678999",
                    "desc": "旅行图集测试",
                    "author": {"nickname": "旅拍"},
                    "images": [
                        {
                            "url_list": [
                                "https://p3.douyinpic.com/thumb1.jpg",
                                "https://p3.douyinpic.com/hd1.jpg",
                            ]
                        },
                        {
                            "url_list": [
                                "https://p3.douyinpic.com/thumb2.jpg",
                                "https://p3.douyinpic.com/hd2.jpg",
                            ],
                            "video": {
                                "play_addr": {
                                    "url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=live1"]
                                }
                            },
                        },
                    ],
                }
            }
        }
    }
    media = parse_douyin_router_data(payload, "https://v.douyin.com/img/", "https://www.iesdouyin.com/share/note/7456789012345678999/")
    assert media is not None
    assert media.media_kind == "gallery"
    assert len(media.gallery) == 2
    assert media.gallery[1].live_video_url is not None
    assert media.zip_download_url == f"/api/v1/zip?task_id={media.task_id}"


def test_xiaohongshu_initial_state_handles_undefined_and_video():
    html = """
    <html><script>window.__INITIAL_STATE__={"note":{"noteDetailMap":{"676abc":{"note":{"noteId":"676abc","type":"video","title":"小红书高清视频","desc":"正文内容","user":{"nickname":"小红书达人","userId":"u123"},"extra":undefined,"video":{"consumer":{"originVideoKey":"spectrum/orig_key_123"},"media":{"stream":{"h264":[{"masterUrl":"http://sns-video-hw.xhscdn.com/v720.mp4","width":720,"height":1280,"avgBitrate":1500000,"duration":12500}],"h265":[]}}},"imageList":[{"urlDefault":"http://sns-webpic-qc.xhscdn.com/cover.jpg","infoList":[{"imageScene":"WB_DFT","url":"https://sns-webpic-qc.xhscdn.com/cover_dft.jpg"}]}]}}}}}</script></html>
    """
    media = parse_xhs_initial_state(
        html,
        "http://xhslink.com/a/abc",
        "https://www.xiaohongshu.com/explore/676abc?xsec_token=TOKEN",
    )
    assert media is not None
    assert media.platform == "xiaohongshu"
    assert media.media_kind == "video"
    assert media.variants[0].id == "xhs_origin"
    assert any(v.quality == "1280p" for v in media.variants)
    assert media.cover_url is not None


def test_xiaohongshu_gallery_and_livephoto():
    state = {
        "note": {
            "noteDetailMap": {
                "676img": {
                    "note": {
                        "noteId": "676img",
                        "type": "normal",
                        "title": "实况图文测试",
                        "user": {"nickname": "博主"},
                        "imageList": [
                            {
                                "infoList": [
                                    {"imageScene": "WB_DFT", "url": "https://sns-webpic-qc.xhscdn.com/1.jpg"}
                                ],
                                "stream": {
                                    "h264": [{"masterUrl": "https://sns-video-bd.xhscdn.com/live1.mp4"}]
                                },
                            },
                            {
                                "urlDefault": "//sns-webpic-qc.xhscdn.com/2.jpg",
                            },
                        ],
                    }
                }
            }
        }
    }
    media = parse_xhs_initial_state(state, "https://xhslink.com/a/img", "https://www.xiaohongshu.com/explore/676img")
    assert media is not None
    assert media.media_kind == "gallery"
    assert len(media.gallery) == 2
    assert media.gallery[0].live_video_url is not None
    assert media.zip_download_url is not None


def test_twitter_ref_and_vxtwitter_parsing():
    assert parse_tweet_ref("https://x.com/NASA/status/1673808867376644097") == ("NASA", "1673808867376644097")
    assert parse_tweet_ref("https://x.com/i/status/1673808867376644097") == ("Twitter", "1673808867376644097")

    vx_payload = {
        "tweetID": "1673808867376644097",
        "text": "Sample NASA launch video",
        "user_name": "NASA",
        "user_screen_name": "NASA",
        "media_extended": [
            {
                "type": "video",
                "url": "https://video.twimg.com/ext_tw_video/sample.mp4",
                "thumbnail_url": "https://pbs.twimg.com/media/thumb.jpg",
                "size": {"width": 1920, "height": 1080},
                "duration_millis": 32000,
            }
        ],
    }
    media = build_media_from_vxtwitter(
        vx_payload,
        source_url="https://x.com/NASA/status/1673808867376644097",
        resolved_url="https://x.com/NASA/status/1673808867376644097",
    )
    assert media.platform == "twitter_x"
    assert media.media_kind == "video"
    assert media.duration_seconds == 32.0
    assert media.variants[0].quality == "1080p"
    assert media.audio_extract_url is not None


def test_xiaohongshu_mobile_camelcase_nickname():
    state = {
        "noteData": {
            "data": {
                "noteData": {
                    "noteId": "6b30d2f4000000001002c400",
                    "type": "video",
                    "title": "移动端笔记测试",
                    "user": {"nickName": "芝城小芳", "userId": "u999"},
                    "video": {
                        "media": {
                            "stream": {
                                "h264": [
                                    {
                                        "masterUrl": "https://sns-v28.rednotecdn.com/test.mp4",
                                        "width": 720,
                                        "height": 1280,
                                    }
                                ]
                            }
                        }
                    },
                    "imageList": [],
                }
            }
        }
    }
    media = parse_xhs_initial_state(
        state,
        "http://xhslink.com/o/test",
        "https://www.rednote.com/discovery/item/6b30d2f4000000001002c400",
    )
    assert media is not None
    assert media.author == "芝城小芳"
    assert len(media.variants) == 1

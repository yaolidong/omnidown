import json
from urllib.parse import quote

import pytest

from app.extractors.douyin import parse_douyin_router_data
from app.extractors.kuaishou import parse_kuaishou_page_data
from app.extractors.xiaohongshu import parse_xhs_initial_state
from app.proxy import _extract_token_from_url, store


@pytest.mark.parametrize('name,url,marker,state,expected', [
    ("map key identifies gallery", "http://www.xiaohongshu.com/explore/676abc", "__INITIAL_STATE__",
     {"note":{"noteDetailMap":{"other":{"note":{"noteId":"other","imageList":[{"url":"https://cdn.example.org/other.mp4"}]}},"676abc":{"note":{"title":"title:undefined","imageList":[{"url":"https://cdn.example.org/target.jpg"}]}}}}}, "https://cdn.example.org/target.jpg"),
    ("nested mobile video", "http://www.rednote.com/discovery/item/676abc", "__INITIAL_STATE__",
     {"feed":[{"noteId":"other","imageList":[{"url":"https://cdn.example.org/other.mp4"}]}],"noteData":{"data":{"noteData":{"noteId":"676abc","type":"video","video":{"media":{"stream":{"h265":[{"masterUrl":"https://cdn.example.org/target.mp4"}]}}}}}}}, "https://cdn.example.org/target.mp4"),
    ("query noteId and origin key", "http://www.xiaohongshu.com/user/profile/u?noteId=676abc", "__INITIAL_STATE__",
     {"note":{"noteDetailMap":{"other":{"note":{"noteId":"other","imageList":[{"url":"https://cdn.example.org/other.mp4"}]}},"slot":{"note":{"noteId":"676abc","type":"video","video":{"consumer":{"originVideoKey":"spectrum/test.mp4"}}}}}}}, "https://sns-video-bd.xhscdn.com/spectrum/test.mp4"),
    ("video cover is not a gallery", "http://www.xiaohongshu.com/explore/676abc", "__INITIAL_STATE__",
     {"note":{"noteDetailMap":{"676abc":{"note":{"title":"title:undefined","imageList":[{"url":"https://cdn.example.org/target.jpg"}],"type":"video","video":{}}},"other":{"note":{"noteId":"other","imageList":[{"url":"https://cdn.example.org/other.mp4"}]}}}}}, None),
    ("wrong explicit note id", "http://www.xiaohongshu.com/explore/676abc", "__INITIAL_STATE__",
     {"note":{"noteDetailMap":{"676abc":{"note":{"noteId":"other","imageList":[{"url":"https://cdn.example.org/other.mp4"}]}}}}}, None),
    ("recommendation only", "http://www.xiaohongshu.com/explore/676abc", "__INITIAL_STATE__",
     {"feed":[{"noteId":"other","imageList":[{"url":"https://cdn.example.org/other.mp4"}]}]}, None),
    ("empty state then complete note", "http://www.xiaohongshu.com/explore/676abc", "__INITIAL_STATE__",
     {"note":{"noteDetailMap":{"676abc":{"note":{"imageList":[]}}}},"noteData":{"data":{"noteData":{"noteId":"676abc","type":"video","video":{"media":{"stream":{"h265":[{"masterUrl":"https://cdn.example.org/target.mp4"}]}}}}}}}, "https://cdn.example.org/target.mp4"),
    ("router item list", "http://www.douyin.com/video/7456789012345678901", "_ROUTER_DATA",
     {"loaderData":{"video_(id)/page":{"videoInfoRes":{"item_list":[{"aweme_id":"7456789012345678902","video":{"play_addr":{"url_list":["https://cdn.example.org/other.mp4"]}}},{"aweme_id":"7456789012345678901","images":[{"url_list":["https://cdn.example.org/target.jpg"]}]}]}}}}, "https://cdn.example.org/target.jpg"),
    ("router shell and recommendation", "http://www.douyin.com/video/7456789012345678901", "_ROUTER_DATA",
     {"item_list":[{"aweme_id":"7456789012345678902","video":{"play_addr":{"url_list":["https://cdn.example.org/other.mp4"]}}},{"aweme_id":"7456789012345678901","video":{"cover":{"url_list":["https://cdn.example.org/target.jpg"]}}}]}, None),
    ("render data camel case", "http://www.douyin.com/video/7456789012345678901", "RENDER_DATA",
     {"1":{"aweme":{"detail":{"awemeId":"7456789012345678901","desc":"target","video":{"playAddr":[{"src":"https://cdn.example.org/target.mp4"}]}}}}}, "https://cdn.example.org/target.mp4"),
    ('mobile numeric photoId with exact share_info', 'https://www.kuaishou.com/short-video/3xzgftrr5zvdp7q', 'INIT_STATE',
     {'opaque': {'result': 1, 'photo': {'photoId': '1234567890123456789', 'share_info': 'source=share&photoId=3xzgftrr5zvdp7q', 'photoUrl': 'https://cdn.example.org/wanted.mp4'}}}, 'https://cdn.example.org/wanted.mp4'),
    ('numeric photoId with unrelated share_info', 'https://www.kuaishou.com/short-video/3xzgftrr5zvdp7q', 'INIT_STATE',
     {'opaque': {'result': 1, 'photo': {'photoId': '1234567890123456789', 'share_info': 'photoId=3xanother&next=3xzgftrr5zvdp7q', 'photoUrl': 'https://cdn.example.org/unrelated.mp4'}}}, None),
    ('conflicting mobile share IDs', 'https://www.kuaishou.com/short-video/3xzgftrr5zvdp7q', 'INIT_STATE',
     {'page': {'photo': {'photoId': '1234567890123456789', 'share_info': 'photoId=3xzgftrr5zvdp7q&photoId=3xanother', 'photoUrl': 'https://cdn.example.org/unrelated.mp4'}}}, None),
    ("mobile primary with internal id", "http://www.kuaishou.com/short-video/3x987654321abcd", "INIT_STATE",
     {"recommend":[{"photoId":"3xother12345678","caption":"other","photoUrl":"https://cdn.example.org/other.mp4","atlas":{"cdn":["cdn.example.org"],"list":["/other.jpg"]}}],"page":{"photo":{"id":"1234567890123456","caption":"target","mainMvUrls":[{"url":"https://cdn.example.org/target.mp4"}]}}}, "https://cdn.example.org/target.mp4"),
    ("apollo cache match", "http://www.kuaishou.com/short-video/3x987654321abcd", "__APOLLO_STATE__",
     {"defaultClient":{"Photo:other":{"photoId":"3xother12345678","caption":"other","photoUrl":"https://cdn.example.org/other.mp4","atlas":{"cdn":["cdn.example.org"],"list":["/other.jpg"]}},"VisionVideoDetailPhoto:3x987654321abcd":{"id":"123","photoH265Url":"https://cdn.example.org/target.mp4"}}}, "https://cdn.example.org/target.mp4"),
    ("mobile atlas", "http://www.kuaishou.com/short-video/3x987654321abcd", "__INITIAL_STATE__",
     {"recommend":[{"photoId":"3xother12345678","caption":"other","photoUrl":"https://cdn.example.org/other.mp4","atlas":{"cdn":["cdn.example.org"],"list":["/other.jpg"]}}],"page":{"photo":{"photoId":"3x987654321abcd","atlas":{"cdn":["cdn.example.org"],"list":["/target.jpg"]}}}}, "https://cdn.example.org/target.jpg"),
    ("mobile resource", "http://www.kuaishou.com/short-video/3x987654321abcd", "__INITIAL_STATE__",
     {"page":{"photo":{"photoId":"3x987654321abcd","videoResource":{"h264":{"adaptationSet":[{"representation":[{"url":"https://cdn.example.org/target.mp4"}]}]}}}}}, "https://cdn.example.org/target.mp4"),
    ("empty primary", "http://www.kuaishou.com/short-video/3x987654321abcd", "INIT_STATE",
     {"recommend":[{"photoId":"3xother12345678","caption":"other","photoUrl":"https://cdn.example.org/other.mp4","atlas":{"cdn":["cdn.example.org"],"list":["/other.jpg"]}}],"page":{"photo":{}}}, None),
    ("wrong photoId", "http://www.kuaishou.com/short-video/3x987654321abcd", "INIT_STATE",
     {"page":{"photo":{"photoId":"3xother12345678","caption":"other","photoUrl":"https://cdn.example.org/other.mp4","atlas":{"cdn":["cdn.example.org"],"list":["/other.jpg"]}}}}, None),
    ("unmatched cache", "http://www.kuaishou.com/short-video/3x987654321abcd", "__APOLLO_STATE__",
     {"defaultClient":{"Photo:3xother12345678":{"photoId":"3xother12345678","caption":"other","photoUrl":"https://cdn.example.org/other.mp4","atlas":{"cdn":["cdn.example.org"],"list":["/other.jpg"]}},"Photo:3xsecond1234567":{"id":"3xsecond1234567","photoUrl":"https://cdn.example.org/other.mp4"}}}, None),
    ("internal Apollo detail", "http://www.kuaishou.com/short-video/3x987654321abcd", "__APOLLO_STATE__",
     {"defaultClient":{"VisionVideoDetailPhoto:1234567890":{"id":"1234567890","caption":"target","photoUrl":"https://cdn.example.org/target.mp4"}}}, "https://cdn.example.org/target.mp4"),
    ("other public id in primary", "http://www.kuaishou.com/short-video/3x987654321abcd", "INIT_STATE",
     {"page":{"photo":{"id":"3xother12345678","photoUrl":"https://cdn.example.org/other.mp4"}}}, None),
    ("unrelated nested photo", "http://www.kuaishou.com/short-video/3x987654321abcd", "INIT_STATE",
     {"page":{"photo":{}},"hotList":[{"photo":{"id":"123","photoUrl":"https://cdn.example.org/other.mp4"}}]}, None),
    ("detail plus unrelated atlas", "http://www.kuaishou.com/short-video/3x987654321abcd", "INIT_STATE",
     {"page":{"photo":{"photoId":"3x987654321abcd","caption":"target","photoUrl":"https://cdn.example.org/target.mp4"}},"relatedPhotos":[{"atlas":{"list":["/other.jpg"],"cdn":["cdn.example.org"]}}]}, "https://cdn.example.org/target.mp4"),
    ("playable after empty router item", "http://www.douyin.com/discover?modal_id=7456789012345678901", "_ROUTER_DATA",
     {"item_list":[{"aweme_id":"7456789012345678901","video":{}},{"aweme_id":"7456789012345678901","video":{"play_addr":{"url_list":["https://cdn.example.org/target.mp4"]}}}]}, "https://cdn.example.org/target.mp4"),
    ("aweme not found", "http://www.douyin.com/discover?modal_id=7456789012345678901", "_ROUTER_DATA",
     {"item_list":[{"aweme_id":"7456789012345678902","video":{"play_addr":{"url_list":["https://cdn.example.org/other.mp4"]}}}]}, None),
    ("profile note path", "http://www.xiaohongshu.com/user/profile/abc/676abc", "__INITIAL_STATE__",
     {"noteData":{"data":{"noteData":{"note_id":"676abc","type":"video","video":{"media":{"stream":{"h264":[{"backupUrls":["","https://cdn.example.org/target.mp4"]}]}}}}}}}, "https://cdn.example.org/target.mp4"),
    ("missing note in map", "http://www.xiaohongshu.com/user/profile/abc/676abc", "__INITIAL_STATE__",
     {"note":{"noteDetailMap":{"other":{"note":{"noteId":"other","imageList":[{"url":"https://cdn.example.org/other.mp4"}]}}}}}, None),
    ("unknown media object", "http://www.kuaishou.com/short-video/3x987654321abcd", "INIT_STATE",
     {"widget":{"manifest":{"adaptationSet":[{"representation":[{"url":"https://cdn.example.org/other.mp4"}]}]}}}, None),
])
def test_shared_work(name, url, marker, state, expected):
    raw = json.dumps(state)
    if marker == 'RENDER_DATA':
        html = f'<script id="RENDER_DATA">{quote(raw)}</script>'
    else:
        html = f'<script>window.{marker} = {{"extra":undefined,{raw[1:]};</script>'
    parse = (parse_kuaishou_page_data if 'kuaishou.com' in url else
             parse_douyin_router_data if 'douyin.com' in url else parse_xhs_initial_state)
    media = parse(html, url, url)
    if expected is None:
        assert media is None
        return
    assert media is not None
    if name == 'map key identifies gallery':
        assert media.title == 'title:undefined'
    links = [v.download_url for v in [*media.variants, *media.gallery]]
    assert [store.get(_extract_token_from_url(u)).target_url for u in links] == [expected]

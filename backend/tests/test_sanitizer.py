import pytest

from app.sanitizer import (
    detect_platform,
    extract_urls_from_text,
    sanitize_filename,
    validate_public_url,
)


def test_extract_douyin_share_copy_text():
    raw = (
        "4.89 复制打开抖音，看看【极客实验室的作品】如何用30秒拍出电影感！ "
        "https://v.douyin.com/iYAbCdE12/ 05/12 pQk:/ d@a.ba"
    )
    assert extract_urls_from_text(raw) == ["https://v.douyin.com/iYAbCdE12/"]


def test_extract_xiaohongshu_preserves_xsec_token():
    raw = (
        "小红书好物分享 http://xhslink.com/a/abc123XYZ，复制本条信息打开！"
        " https://www.xiaohongshu.com/explore/676123abc?xsec_token=AB12CD-ef_34=&xsec_source=pc_feed)"
    )
    urls = extract_urls_from_text(raw)
    assert urls == [
        "http://xhslink.com/a/abc123XYZ",
        "https://www.xiaohongshu.com/explore/676123abc?xsec_token=AB12CD-ef_34=&xsec_source=pc_feed",
    ]


def test_extract_multiline_batch_deduplicated():
    raw = """
    https://x.com/NASA/status/1673808867376644097
    https://x.com/NASA/status/1673808867376644097
    https://www.bilibili.com/video/BV1xx411c7mD/。
    """
    assert extract_urls_from_text(raw) == [
        "https://x.com/NASA/status/1673808867376644097",
        "https://www.bilibili.com/video/BV1xx411c7mD/",
    ]


def test_detect_platform_variants():
    assert detect_platform("https://v.douyin.com/abc/") == "douyin"
    assert detect_platform("https://www.iesdouyin.com/share/video/123/") == "douyin"
    assert detect_platform("http://xhslink.com/a/xyz") == "xiaohongshu"
    assert detect_platform("https://xhslink.cn/o/abc123") == "xiaohongshu"
    assert detect_platform("https://www.rednote.com/explore/123") == "xiaohongshu"
    assert detect_platform("https://x.com/NASA/status/123") == "twitter_x"
    assert detect_platform("https://twitter.com/user/status/456") == "twitter_x"
    assert detect_platform("https://t.co/abc") == "twitter_x"
    assert detect_platform("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "youtube"
    assert detect_platform("https://youtu.be/dQw4w9WgXcQ") == "youtube"
    assert detect_platform("https://www.bilibili.com/video/BV1xx411c7mD/") == "bilibili"
    assert detect_platform("https://b23.tv/abc123") == "bilibili"
    assert detect_platform("https://vimeo.com/123456") == "universal"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://localhost:8080/secret",
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.10/router",
        "file:///etc/passwd",
        "ftp://example.com/file.mp4",
    ],
)
def test_ssrf_guard_blocks_private_and_bad_schemes(bad_url: str):
    with pytest.raises(ValueError):
        validate_public_url(bad_url, resolve_dns=False)


def test_ssrf_guard_allows_public_domains():
    assert validate_public_url("https://x.com/NASA/status/1673808867376644097", resolve_dns=False).startswith("https://x.com")
    assert validate_public_url("https://www.iesdouyin.com/share/video/123/", resolve_dns=False).startswith("https://www.iesdouyin.com")
    assert validate_public_url("https://www.xiaohongshu.com/explore/abc?xsec_token=t", resolve_dns=False).startswith("https://www.xiaohongshu.com")


def test_sanitize_filename():
    assert sanitize_filename('hello/world:test*video?"name"') == "hello_world_test_video_name"
    assert sanitize_filename("   ...  ") == "omnidown_media"

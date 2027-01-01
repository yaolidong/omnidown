from app.extract_errors import classify_extract_error, redact_error


def test_xiaohongshu_missing_note_beats_missing_token():
    error, hint = classify_extract_error(
        "xiaohongshu",
        "HTTP 404 not found",
        "https://www.xiaohongshu.com/explore/abc",
    )
    assert "失效" in error
    assert "Cookie" not in hint


def test_short_link_token_is_judged_after_redirect():
    error, _ = classify_extract_error(
        "xiaohongshu",
        "empty note",
        "https://www.xiaohongshu.com/explore/abc?xsec_token=abc",
    )
    assert "分享参数" not in error


def test_xiaohongshu_login_beats_missing_token():
    error, hint = classify_extract_error(
        "xiaohongshu",
        "login required",
        "https://www.xiaohongshu.com/explore/abc",
    )
    assert "登录" in error or "验证" in error
    assert "分享参数" not in error
    assert "Cookie" not in hint or "登录" in hint


def test_kuaishou_timeout_is_not_called_a_slider():
    error, hint = classify_extract_error("kuaishou", "ReadTimeout timed out")
    assert "超时" in error
    assert "滑块" not in error and "滑块" not in hint


def test_kuaishou_slider_is_named():
    error, hint = classify_extract_error("kuaishou", "captcha verify slider")
    assert "验证" in error or "滑块" in error
    assert "超时" not in error


def test_youtube_runtime_error_names_the_runtime():
    error, _ = classify_extract_error(
        "universal", "No supported JavaScript runtime could be found"
    )
    assert "Deno" in error or "Node" in error


def test_platform_hint_uses_the_redirected_url():
    from app.main import _platform_hint

    hint = _platform_hint(
        "xiaohongshu",
        "empty note",
        "https://www.xiaohongshu.com/explore/abc",
    )
    assert "分享" in hint
    assert "Cookie" not in hint


def test_classified_token_message_keeps_the_same_hint():
    error, hint = classify_extract_error("xiaohongshu", "小红书链接缺少完整分享参数")
    assert "分享参数" in error
    assert "分享" in hint


def test_classified_slider_message_keeps_the_same_hint():
    error, hint = classify_extract_error("kuaishou", "快手触发了验证，暂时无法解析")
    assert "验证" in error
    assert "验证" in hint


def test_generic_later_error_keeps_the_earlier_specific_failure():
    from app.extract_errors import prefer_extract_failure

    chosen = prefer_extract_failure("kuaishou", "Unsupported URL", "captcha verify")
    error, hint = classify_extract_error("kuaishou", chosen)
    assert "验证" in error or "滑块" in error
    assert "验证" in hint


def test_later_timeout_wins_over_an_earlier_slider():
    from app.extract_errors import prefer_extract_failure

    chosen = prefer_extract_failure("kuaishou", "ReadTimeout timed out", "captcha verify")
    error, _ = classify_extract_error("kuaishou", chosen)
    assert "超时" in error


def test_unresolved_short_link_timeout_is_not_missing_token():
    error, hint = classify_extract_error(
        "xiaohongshu",
        "Connection timed out",
        "https://xhslink.com/a/abc",
    )
    assert "分享参数" not in error
    assert "分享参数" not in hint
    assert "超时" in error or "timed out" in error.lower()


def test_earlier_404_survives_a_later_generic_error_without_a_token():
    from app.extract_errors import prefer_extract_failure

    chosen = prefer_extract_failure("xiaohongshu", "Unsupported URL", "HTTP 404")
    error, hint = classify_extract_error(
        "xiaohongshu",
        chosen,
        "https://www.xiaohongshu.com/explore/abc",
    )
    assert "失效" in error
    assert "分享参数" not in error
    assert "Cookie" not in hint


def test_classified_message_is_not_prefixed_twice():
    error, _ = classify_extract_error(
        "xiaohongshu",
        "小红书解析失败：Connection timed out",
        "https://www.xiaohongshu.com/explore/abc?xsec_token=ok",
    )
    assert error.count("小红书解析失败") == 1


def test_private_word_in_a_classified_body_does_not_change_the_hint():
    from app.main import _platform_hint

    body = "小红书解析失败：Private video"
    hint = _platform_hint(
        "xiaohongshu",
        body,
        "https://www.xiaohongshu.com/explore/abc?xsec_token=ok",
    )
    assert "公开访问" not in hint
    assert "确认链接仍可打开" in hint


def test_uppercase_url_query_is_redacted():
    text = redact_error(
        "failed HTTPS://www.xiaohongshu.com/explore/abc?xsec_token=SECRET"
    )
    assert "SECRET" not in text
    assert "xsec_token" not in text


async def test_kuaishou_explicit_missing_page_survives_unsupported_fallback(monkeypatch):
    import httpx
    import pytest
    from app.extract_errors import ClassifiedExtractError
    from app.extractors import kuaishou as ks

    async def unsupported(*args, **kwargs):
        raise RuntimeError('Unsupported URL')

    def page(request):
        body = '<script>window.INIT_STATE={}</script><div>找不到该作品，为你推荐了热门作品</div>'
        return httpx.Response(200, text=body)

    monkeypatch.setattr(ks, 'validate_public_url', lambda url: url)
    monkeypatch.setattr(ks, 'build_safe_async_client', lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(page)))
    monkeypatch.setattr(ks, 'extract_with_ytdlp', unsupported)
    with pytest.raises(ClassifiedExtractError, match='快手作品不存在'):
        await ks.extract_kuaishou('https://www.kuaishou.com/short-video/123456789')


def test_certificate_verify_is_not_called_a_kuaishou_slider():
    error, hint = classify_extract_error("kuaishou", "certificate verify failed")
    assert "滑块" not in error and "滑块" not in hint
    assert "触发了验证" not in error
    assert "certificate verify failed" in error


def test_redact_error_drops_query_tokens():
    text = redact_error(
        "failed https://www.xiaohongshu.com/explore/abc?xsec_token=SECRET&x=1"
    )
    assert "SECRET" not in text
    assert "xsec_token" not in text
    assert "xiaohongshu.com/explore/abc" in text


def test_douyin_errors_distinguish_gone_timeout_verify_and_login():
    err404, hint404 = classify_extract_error("douyin", "HTTP 404 not found")
    assert "不存在" in err404 or "失效" in err404
    assert "Cookie" not in hint404

    err_to, hint_to = classify_extract_error("douyin", "ReadTimeout timed out")
    assert "超时" in err_to
    assert "滑块" not in err_to and "Cookie" not in hint_to

    err_cap, _ = classify_extract_error("douyin", "captcha 滑块验证")
    assert "验证" in err_cap

    err_login, _ = classify_extract_error("douyin", "login required")
    assert "登录" in err_login


def test_douyin_tier1_404_not_overwritten_by_blanket_cookie_message(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.extractors import douyin

    class _FakeSession:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return SimpleNamespace(url=url, status_code=404, text="")

    async def _no_pw(*a, **kw):
        return None

    async def _fail_yt(*a, **kw):
        raise RuntimeError("Fresh cookies (not necessarily logged in) are needed")

    monkeypatch.setattr(douyin, "validate_public_url", lambda u: u)
    monkeypatch.setattr(douyin, "AsyncSession", _FakeSession)
    monkeypatch.setattr(douyin, "_tier2_playwright", _no_pw)
    monkeypatch.setattr(douyin, "extract_with_ytdlp", _fail_yt)

    try:
        asyncio.run(douyin.extract_douyin("https://www.douyin.com/video/1234567890123456789"))
        assert False, "Expected extract_douyin to raise"
    except Exception as exc:
        assert "不存在" in str(exc) or "失效" in str(exc)
        assert "Cookie" not in str(exc)


def test_dockerfile_bundles_deno_js_runtime():
    from pathlib import Path

    dockerfile = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text(encoding="utf-8")
    assert "denoland/deno:bin" in dockerfile
    assert "/usr/local/bin/deno" in dockerfile

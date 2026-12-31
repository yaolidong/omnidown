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

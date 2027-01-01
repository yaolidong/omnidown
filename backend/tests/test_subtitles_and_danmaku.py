"""TDD tests for bilingual subtitle merging, timestamped transcripts, and Bilibili XML->ASS danmaku."""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from app import proxy as proxy_mod
from app.binaries import resolve_ffmpeg, resolve_ffprobe
from app.main import app
from app.proxy import register_proxy_token


def test_parse_subtitles_supports_srt_vtt_json3_and_ttml():
    from app.subtitles import parse_subtitles

    vtt = "\ufeffWEBVTT\n\n00:00:01.000 --> 00:00:03.200\n<c>Hello</c> <b>world</b>\n\n00:05.000 --> 00:07.500\nSecond line\n"
    cues_vtt = parse_subtitles(vtt)
    assert len(cues_vtt) == 2
    assert cues_vtt[0].text == "Hello world"
    assert cues_vtt[0].start_ms == 1000 and cues_vtt[0].end_ms == 3200
    assert cues_vtt[1].start_ms == 5000 and cues_vtt[1].text == "Second line"

    srt = "1\n00:00:01,000 --> 00:00:02,500\n你好世界\n\n2\n00:00:03,000 --> 00:00:04,500\n第二句\n"
    cues_srt = parse_subtitles(srt)
    assert [c.text for c in cues_srt] == ["你好世界", "第二句"]

    json3 = json.dumps(
        {
            "events": [
                {"tStartMs": 1000, "dDurationMs": 2000, "segs": [{"utf8": "YouTube "}, {"utf8": "JSON3"}]},
                {"tStartMs": 4000, "dDurationMs": 1500, "segs": [{"utf8": "Line 2"}]},
            ]
        }
    )
    cues_j3 = parse_subtitles(json3)
    assert [c.text for c in cues_j3] == ["YouTube JSON3", "Line 2"]
    assert cues_j3[0].end_ms == 3000

    ttml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.500" end="00:00:03.000">TTML <span>text</span></p>'
        "</div></body></tt>"
    )
    cues_ttml = parse_subtitles(ttml)
    assert len(cues_ttml) == 1
    assert cues_ttml[0].text == "TTML text"
    assert cues_ttml[0].start_ms == 1500 and cues_ttml[0].end_ms == 3000


def test_merge_bilingual_srt_and_transcript_markdown():
    from app.subtitles import cues_to_markdown, cues_to_text, merge_bilingual_srt, parse_subtitles

    zh_vtt = (
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:03.500\n欢迎来到 OmniDown\n\n"
        "00:00:03.800 --> 00:00:06.000\n它支持双语字幕\n\n"
        "00:00:12.000 --> 00:00:15.000\n新段落开始了\n"
    )
    en_vtt = (
        "WEBVTT\n\n"
        "00:00:01.200 --> 00:00:03.700\nWelcome to OmniDown\n\n"
        "00:00:11.900 --> 00:00:14.800\nA new paragraph begins\n"
    )
    merged = merge_bilingual_srt(zh_vtt, en_vtt)
    merged_cues = parse_subtitles(merged)
    assert len(merged_cues) == 3
    assert "欢迎来到 OmniDown\nWelcome to OmniDown" == merged_cues[0].text
    assert merged_cues[1].text == "它支持双语字幕"
    assert "新段落开始了\nA new paragraph begins" == merged_cues[2].text

    cues = parse_subtitles(zh_vtt)
    md = cues_to_markdown(cues, title="深度教程", author="讲师A", source_url="https://example.com/v")
    assert "# 深度教程" in md
    assert "讲师A" in md
    assert "[00:01]" in md
    assert "[00:12]" in md
    assert "欢迎来到 OmniDown" in md and "它支持双语字幕" in md

    txt = cues_to_text(cues)
    assert "欢迎来到 OmniDown" in txt and "新段落开始了" in txt


def test_bilibili_danmaku_xml_and_deflate_to_ass_prevents_overlap():
    from app.danmaku import danmaku_to_ass, parse_bilibili_danmaku_xml

    # Include raw control char \x08, rolling flood at t=1.0s, top fixed (5), bottom fixed (4), red color (16711680)
    xml_str = (
        '<?xml version="1.0" encoding="UTF-8"?><i>'
        '<d p="1.0,1,25,16711680,1700000000,0,abc,1">弹幕一\x08测试</d>'
        '<d p="1.0,1,25,16777215,1700000000,0,abc,2">弹幕二测试</d>'
        '<d p="1.0,1,25,16777215,1700000000,0,abc,3">弹幕三测试</d>'
        '<d p="1.0,1,25,16777215,1700000000,0,abc,4">弹幕四测试</d>'
        '<d p="1.0,1,25,16777215,1700000000,0,abc,5">弹幕五测试</d>'
        '<d p="2.5,5,25,65280,1700000000,0,abc,6">顶部固定弹幕</d>'
        '<d p="3.0,4,25,255,1700000000,0,abc,7">底部固定弹幕</d>'
        "</i>"
    )
    # Test raw deflate decompression (wbits=-15, Bilibili's exact compression format)
    comp = zlib.compressobj(wbits=-15)
    raw_deflate = comp.compress(xml_str.encode("utf-8")) + comp.flush()

    items = parse_bilibili_danmaku_xml(raw_deflate)
    assert len(items) == 7
    assert items[0].text == "弹幕一测试"  # control char stripped

    ass = danmaku_to_ass(items, title="B站测试视频", width=1920, height=1080)
    assert "[Script Info]" in ass
    assert "PlayResX: 1920" in ass
    assert "[Events]" in ass
    # Red RGB (0xFF0000) in ASS BGR is &H0000FF&
    assert r"\c&H0000FF&" in ass
    # Green RGB (0x00FF00) in ASS BGR is &H00FF00&
    assert r"\c&H00FF00&" in ass
    assert "顶部固定弹幕" in ass and "底部固定弹幕" in ass

    # Verify all 5 simultaneous rolling danmaku have 5 distinct Y coordinates
    moves = re.findall(r"\\move\([^,]+,(\d+),[^,]+,(\d+)\)", ass)
    assert len(moves) == 5
    ys = [int(y1) for y1, _ in moves]
    assert len(set(ys)) == 5, f"Expected 5 non-overlapping lanes, got Y={ys}"


def test_subtitle_bilingual_transcript_danmaku_endpoints_and_bilingual_embed(monkeypatch, tmp_path):
    ffmpeg_bin = resolve_ffmpeg()
    ffprobe_bin = resolve_ffprobe()
    if not ffmpeg_bin or not ffprobe_bin:
        pytest.skip("ffmpeg/ffprobe unavailable")

    mp4_path = tmp_path / "clip.mp4"
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=24:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=4",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            "-shortest",
            str(mp4_path),
        ],
        check=True,
    )
    mp4_bytes = mp4_path.read_bytes()
    zh_vtt = b"WEBVTT\n\n00:00:00.500 --> 00:00:02.000\n\xe4\xbd\xa0\xe5\xa5\xbd\n"
    en_vtt = b"WEBVTT\n\n00:00:00.600 --> 00:00:02.100\nHello\n"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            mapping = {
                "/v.mp4": (mp4_bytes, "video/mp4"),
                "/zh.vtt": (zh_vtt, "text/vtt"),
                "/en.vtt": (en_vtt, "text/vtt"),
            }
            if self.path in mapping:
                body, ct = mapping[self.path]
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    try:
        monkeypatch.setattr(proxy_mod, "validate_public_url", lambda u, **kw: u)
        monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)

        vtok = register_proxy_token(
            f"{base}/v.mp4",
            filename="bilingual_demo.mp4",
            content_type="video/mp4",
            meta_title="双语测试",
            meta_author="Omni",
            duration_seconds=4.0,
        )
        zh_tok = register_proxy_token(
            f"{base}/zh.vtt",
            filename="demo.zh.srt",
            content_type="application/x-subrip",
            meta_title="双语测试",
            meta_author="Omni",
            subtitle_lang="zh-Hans",
        )
        en_tok = register_proxy_token(
            f"{base}/en.vtt",
            filename="demo.en.srt",
            content_type="application/x-subrip",
            subtitle_lang="en",
        )

        # Mock danmaku fetch
        from app import danmaku as dm_mod

        async def _fake_fetch(cid: str) -> bytes:
            assert cid == "123456"
            return '<?xml version="1.0" encoding="UTF-8"?><i><d p="1.5,1,25,16777215,1,0,u,1">前方高能</d></i>'.encode("utf-8")

        monkeypatch.setattr(dm_mod, "fetch_bilibili_danmaku_xml", _fake_fetch)

        with TestClient(app) as client:
            # Bilingual SRT download
            r_bi = client.get(f"/api/v1/subtitle?token={zh_tok}&secondary_token={en_tok}&format=srt")
            assert r_bi.status_code == 200
            assert "你好\nHello" in r_bi.text

            # Markdown transcript download
            r_md = client.get(f"/api/v1/subtitle?token={zh_tok}&format=md")
            assert r_md.status_code == 200
            assert "# 双语测试" in r_md.text and "[00:00]" in r_md.text and "你好" in r_md.text

            # Plain text transcript download
            r_txt = client.get(f"/api/v1/subtitle?token={zh_tok}&format=txt")
            assert r_txt.status_code == 200 and "你好" in r_txt.text

            # Danmaku ASS & XML endpoints + invalid cid rejection
            assert client.get("/api/v1/danmaku?cid=abc../123").status_code == 400
            r_ass = client.get("/api/v1/danmaku?cid=123456&format=ass&title=测试")
            assert r_ass.status_code == 200 and "[Events]" in r_ass.text and "前方高能" in r_ass.text
            r_xml = client.get("/api/v1/danmaku?cid=123456&format=xml")
            assert r_xml.status_code == 200 and "前方高能" in r_xml.text

            # Async MP4 job with bilingual embedded subtitle
            r_job = client.post(
                "/api/v1/jobs",
                json={
                    "token": vtok,
                    "mode": "mux_mp4",
                    "subtitle_token": zh_tok,
                    "secondary_subtitle_token": en_tok,
                    "use_aria2": False,
                },
            )
            assert r_job.status_code == 200
            jid = r_job.json()["job_id"]
            st = None
            for _ in range(120):
                st = client.get(f"/api/v1/jobs/{jid}").json()
                if st["status"] in ("completed", "failed"):
                    break
                time.sleep(0.1)
            assert st and st["status"] == "completed", st
            out_mp4 = tmp_path / "embedded_bi.mp4"
            out_mp4.write_bytes(client.get(st["download_url"]).content)

            # Extract embedded subtitle via ffmpeg to verify both languages are inside the MP4!
            extracted = subprocess.run(
                [ffmpeg_bin, "-v", "error", "-i", str(out_mp4), "-map", "0:s:0", "-f", "srt", "-"],
                capture_output=True,
                text=True,
                check=True,
            )
            assert "你好" in extracted.stdout and "Hello" in extracted.stdout
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_bilibili_extractor_attaches_danmaku_url(monkeypatch):
    from app.extractors import universal_ytdlp as uyt

    monkeypatch.setattr(uyt, "validate_public_url", lambda u, **kw: u)
    fake_info = {
        "id": "BV1xx411c7mD_p1",
        "title": "B站测试弹幕视频",
        "uploader": "UP主A",
        "duration": 120,
        "webpage_url": "https://www.bilibili.com/video/BV1xx411c7mD",
        "extractor_key": "BiliBili",
        "subtitles": {
            "danmaku": [{"ext": "xml", "url": "https://comment.bilibili.com/987654321.xml"}],
        },
        "formats": [
            {
                "format_id": "30080",
                "url": "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/12/34/987654321/987654321-1-30080.m4s",
                "ext": "mp4",
                "vcodec": "avc1.640028",
                "acodec": "none",
                "height": 1080,
                "width": 1920,
            },
            {
                "format_id": "30280",
                "url": "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/12/34/987654321/987654321-1-30280.m4s",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a.40.2",
                "abr": 192,
            },
        ],
    }
    monkeypatch.setattr(uyt, "_extract_sync", lambda url, cf: fake_info)
    media = await uyt.extract_with_ytdlp("https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili")
    assert media.danmaku_url is not None
    assert "cid=987654321" in media.danmaku_url
    assert media.raw_metadata.get("cid") == "987654321"
    vtok = proxy_mod._extract_token_from_url(media.variants[0].download_url)
    assert vtok and proxy_mod.store.get(vtok).danmaku_cid == "987654321"


def test_cues_to_vtt_and_bilingual_vtt_endpoint(monkeypatch):
    from app.subtitles import cues_to_vtt, parse_subtitles

    srt_zh = "1\n00:00:01,000 --> 00:00:03,200\n你好世界\n"
    srt_en = "1\n00:00:01,100 --> 00:00:03,100\nHello world\n"
    vtt_single = cues_to_vtt(parse_subtitles(srt_zh))
    assert vtt_single.startswith("WEBVTT\n\n")
    assert "00:00:01.000 --> 00:00:03.200\n你好世界" in vtt_single

    class SubSrv(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            data = srt_zh.encode("utf-8") if self.path == "/zh.srt" else srt_en.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/x-subrip")
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), SubSrv)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        monkeypatch.setattr(proxy_mod, "validate_public_url", lambda u, **kw: u)
        monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)
        t1 = register_proxy_token(f"{base}/zh.srt", filename="a.zh.srt", content_type="application/x-subrip")
        t2 = register_proxy_token(f"{base}/en.srt", filename="a.en.srt", content_type="application/x-subrip")
        with TestClient(app) as client:
            r = client.get(f"/api/v1/subtitle?token={t1}&secondary_token={t2}&format=vtt")
            assert r.status_code == 200
            assert r.text.startswith("WEBVTT\n\n")
            assert "00:00:01.000 --> 00:00:03.200\n你好世界\nHello world" in r.text
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_danmaku_sanitizes_header_newlines_and_falls_back_on_http_200_json_block(monkeypatch):
    from app import danmaku as dm_mod

    items = dm_mod.parse_bilibili_danmaku_xml('<i><d p="1.0,1,25,16777215,1,0,u,1">测试</d></i>')
    ass = dm_mod.danmaku_to_ass(items, title="Line1\n[Events]\nInjected", font_name="Noto\r\nBad")
    title_line = [ln for ln in ass.splitlines() if ln.startswith("Title:")][0]
    assert title_line == "Title: Line1 [Events] Injected"
    assert ass.splitlines().count("[Events]") == 1
    assert "Style: R2L,Noto Bad," in ass

    # Endpoint 1 returns HTTP 200 anti-bot JSON; endpoint 2 returns real deflated XML
    class BiliMock(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/blocked":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"code":-412,"message":"rate limited"}')
                return
            xml = b'<?xml version="1.0" encoding="UTF-8"?><i><d p="2.0,1,25,16777215,1,0,u,1">\xe5\xa4\x87\xe7\x94\xa8\xe8\x8a\x82\xe7\x82\xb9\xe6\x88\x90\xe5\x8a\x9f</d></i>'
            comp = zlib.compressobj(wbits=-15)
            body = comp.compress(xml) + comp.flush()
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), BiliMock)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        monkeypatch.setattr(dm_mod, "validate_public_url", lambda u, **kw: u)
        monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)
        monkeypatch.setattr(
            dm_mod,
            "_danmaku_endpoints",
            lambda cid: [f"{base}/blocked", f"{base}/ok?oid={cid}"],
        )
        raw = await dm_mod.fetch_bilibili_danmaku_xml("123456")
        parsed = dm_mod.parse_bilibili_danmaku_xml(raw)
        assert len(parsed) == 1 and parsed[0].text == "备用节点成功"
    finally:
        srv.shutdown()
        srv.server_close()

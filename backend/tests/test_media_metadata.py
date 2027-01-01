"""TDD tests for cinema-grade MP4 metadata, chapters (FFMETADATA1), and embedded cover art."""
from __future__ import annotations

import io
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import proxy as proxy_mod
from app.binaries import resolve_ffmpeg, resolve_ffprobe
from app.main import app
from app.proxy import register_proxy_token


@pytest.fixture(scope="module")
def media_fixture_server(tmp_path_factory):
    ffmpeg_bin = resolve_ffmpeg()
    if not ffmpeg_bin:
        pytest.skip("ffmpeg unavailable")
    work = tmp_path_factory.mktemp("meta_fixture")
    mp4_path = work / "six_sec.mp4"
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
            "testsrc2=size=320x240:rate=24:duration=6",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=6",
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
    img_buf = io.BytesIO()
    Image.new("RGB", (320, 180), (212, 168, 106)).save(img_buf, format="JPEG", quality=90)
    jpg_bytes = img_buf.getvalue()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == "/video.mp4":
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(mp4_bytes)))
                self.end_headers()
                self.wfile.write(mp4_bytes)
                return
            if self.path == "/cover.jpg":
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg_bytes)))
                self.end_headers()
                self.wfile.write(jpg_bytes)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.shutdown()
        srv.server_close()


def _ffprobe_json(file_path) -> dict:
    ffprobe = resolve_ffprobe()
    if not ffprobe:
        pytest.skip("ffprobe unavailable")
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-show_chapters",
            "-of",
            "json",
            str(file_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_ffmetadata_escaping_and_chapter_blocks():
    from app.media_metadata import build_ffmetadata_text

    text = build_ffmetadata_text(
        title="Title = A; #B\\C\nLine2",
        artist="Author;1",
        comment="https://example.com/v?a=1&b=2",
        chapters=[
            {"title": "Intro = 1", "start_seconds": 0.0, "end_seconds": 12.5},
            {"title": "Main;Part", "start_seconds": 12.5, "end_seconds": 40.0},
        ],
    )
    assert text.startswith(";FFMETADATA1\n")
    assert "title=Title \\= A\\; \\#B\\\\C\\\nLine2" in text
    assert r"artist=Author\;1" in text
    assert "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=12500\n" in text
    assert r"title=Intro \= 1" in text
    assert "START=12500\nEND=40000\n" in text


def test_remap_chapters_for_trim_and_sponsorblock():
    from app.media_metadata import remap_chapters

    chapters = [
        {"title": "Intro", "start_seconds": 0.0, "end_seconds": 2.0},
        {"title": "Sponsor", "start_seconds": 2.0, "end_seconds": 4.0},
        {"title": "Main", "start_seconds": 4.0, "end_seconds": 8.0},
        {"title": "Outro", "start_seconds": 8.0, "end_seconds": 10.0},
    ]
    # Remove [2.0, 4.0] sponsor block -> keep [0, 2] and [4, 10]
    remapped = remap_chapters(chapters, [(0.0, 2.0), (4.0, 10.0)])
    titles = [c["title"] for c in remapped]
    assert titles == ["Intro", "Main", "Outro"]
    assert remapped[0]["start_seconds"] == pytest.approx(0.0)
    assert remapped[0]["end_seconds"] == pytest.approx(2.0)
    assert remapped[1]["start_seconds"] == pytest.approx(2.0)
    assert remapped[1]["end_seconds"] == pytest.approx(6.0)
    assert remapped[2]["start_seconds"] == pytest.approx(6.0)
    assert remapped[2]["end_seconds"] == pytest.approx(8.0)

    # Trim window [1.5, 4.5]
    trimmed = remap_chapters(chapters, [(1.5, 4.5)])
    assert [c["title"] for c in trimmed] == ["Intro", "Sponsor", "Main"]
    assert trimmed[0]["start_seconds"] == pytest.approx(0.0)
    assert trimmed[0]["end_seconds"] == pytest.approx(0.5)
    assert trimmed[2]["start_seconds"] == pytest.approx(2.5)
    assert trimmed[2]["end_seconds"] == pytest.approx(3.0)


def test_mp4_exports_embed_metadata_chapters_and_cover(monkeypatch, media_fixture_server, tmp_path):
    base_url = media_fixture_server
    monkeypatch.setattr(proxy_mod, "validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)

    chapters = [
        {"title": "引言", "start_seconds": 0.0, "end_seconds": 2.0},
        {"title": "正片", "start_seconds": 2.0, "end_seconds": 4.0},
        {"title": "结语", "start_seconds": 4.0, "end_seconds": 6.0},
    ]
    tok = register_proxy_token(
        f"{base_url}/video.mp4",
        filename="cinema_meta.mp4",
        content_type="video/mp4",
        meta_title="电影级测试 = 标题; #1",
        meta_author="导演A",
        cover_target_url=f"{base_url}/cover.jpg",
        duration_seconds=6.0,
        source_page_url="https://example.com/watch?v=meta1",
        chapters=chapters,
    )

    with TestClient(app) as client:
        # 1. Async mux_mp4 job -> full metadata + 3 chapters + attached_pic
        r_job = client.post("/api/v1/jobs", json={"token": tok, "mode": "mux_mp4", "use_aria2": False})
        assert r_job.status_code == 200
        jid = r_job.json()["job_id"]
        st = None
        for _ in range(120):
            st = client.get(f"/api/v1/jobs/{jid}").json()
            if st["status"] in ("completed", "failed"):
                break
            time.sleep(0.1)
        assert st and st["status"] == "completed", st
        out1 = tmp_path / "full.mp4"
        out1.write_bytes(client.get(st["download_url"]).content)
        info1 = _ffprobe_json(out1)
        tags1 = info1["format"].get("tags", {})
        assert tags1.get("title") == "电影级测试 = 标题; #1"
        assert tags1.get("artist") == "导演A"
        ch1 = info1.get("chapters") or []
        assert len(ch1) == 3
        assert [c.get("tags", {}).get("title") for c in ch1] == ["引言", "正片", "结语"]
        has_pic1 = any(
            s.get("disposition", {}).get("attached_pic") == 1
            for s in info1.get("streams", [])
        )
        assert has_pic1 is True

        # 2. Trimmed h264_mp4 job [1.5, 4.5] -> remapped chapters + attached_pic
        r_trim = client.post(
            "/api/v1/jobs",
            json={"token": tok, "mode": "h264_mp4", "start_time": "1.5", "end_time": "4.5", "use_aria2": False},
        )
        assert r_trim.status_code == 200
        jid2 = r_trim.json()["job_id"]
        st2 = None
        for _ in range(120):
            st2 = client.get(f"/api/v1/jobs/{jid2}").json()
            if st2["status"] in ("completed", "failed"):
                break
            time.sleep(0.1)
        assert st2 and st2["status"] == "completed", st2
        out2 = tmp_path / "trim.mp4"
        out2.write_bytes(client.get(st2["download_url"]).content)
        info2 = _ffprobe_json(out2)
        ch2 = info2.get("chapters") or []
        assert [c.get("tags", {}).get("title") for c in ch2] == ["引言", "正片", "结语"]
        assert float(ch2[0]["start_time"]) == pytest.approx(0.0, abs=0.05)
        assert float(ch2[0]["end_time"]) == pytest.approx(0.5, abs=0.05)
        assert float(ch2[-1]["end_time"]) == pytest.approx(3.0, abs=0.05)

        # 3. Direct /stream?h264=true with broken cover -> still delivers metadata & chapters cleanly
        tok_nocover = register_proxy_token(
            f"{base_url}/video.mp4",
            filename="nocover.mp4",
            content_type="video/mp4",
            meta_title="无封面测试",
            meta_author="导演B",
            cover_target_url=f"{base_url}/missing_cover.jpg",
            duration_seconds=6.0,
            chapters=chapters,
        )
        r_stream = client.get(f"/api/v1/stream?token={tok_nocover}&h264=true")
        assert r_stream.status_code == 200
        out3 = tmp_path / "nocover.mp4"
        out3.write_bytes(r_stream.content)
        info3 = _ffprobe_json(out3)
        assert info3["format"].get("tags", {}).get("title") == "无封面测试"
        assert len(info3.get("chapters") or []) == 3


def test_normalize_iso639_2_language_codes():
    from app.media_metadata import normalize_iso639_2

    assert normalize_iso639_2("zh-Hans") == "zho"
    assert normalize_iso639_2("zh-CN") == "zho"
    assert normalize_iso639_2("zh-Hant") == "zho"
    assert normalize_iso639_2("zh") == "zho"
    assert normalize_iso639_2("en") == "eng"
    assert normalize_iso639_2("en-US") == "eng"
    assert normalize_iso639_2("ja-JP") == "jpn"
    assert normalize_iso639_2("ko") == "kor"
    assert normalize_iso639_2("fr-FR") == "fra"
    assert normalize_iso639_2("de") == "deu"
    assert normalize_iso639_2("es") == "spa"
    assert normalize_iso639_2("chi") == "chi"
    assert normalize_iso639_2("") == "und"
    assert normalize_iso639_2(None) == "und"
    assert normalize_iso639_2("12-34") == "und"


def test_remux_mp4_with_metadata_writes_tags_chapters_and_cover_with_fallback(tmp_path):
    from app.media_metadata import remux_mp4_with_metadata, write_ffmetadata_file

    ffmpeg_bin = resolve_ffmpeg()
    if not ffmpeg_bin:
        pytest.skip("ffmpeg unavailable")

    src_mp4 = tmp_path / "raw_prog.mp4"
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
            "testsrc2=size=320x240:rate=24:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(src_mp4),
        ],
        check=True,
    )
    cover_jpg = tmp_path / "cover.jpg"
    Image.new("RGB", (160, 90), (80, 140, 220)).save(cover_jpg, format="JPEG", quality=90)
    meta_file = write_ffmetadata_file(
        str(tmp_path),
        title="直存封装测试",
        artist="测试作者",
        album="OmniDown",
        comment="https://example.com/item/1",
        description="这是一段完整视频简介",
        chapters=[{"title": "全片", "start_seconds": 0.0, "end_seconds": 2.0}],
    )

    out_with_cover = tmp_path / "tagged_cover.mp4"
    ok = remux_mp4_with_metadata(
        ffmpeg_bin,
        str(src_mp4),
        str(out_with_cover),
        meta_file,
        cover_path=str(cover_jpg),
    )
    assert ok is True
    info = _ffprobe_json(out_with_cover)
    tags = info["format"].get("tags", {})
    assert tags.get("title") == "直存封装测试"
    assert tags.get("artist") == "测试作者"
    assert tags.get("album") == "OmniDown"
    assert any(s.get("disposition", {}).get("attached_pic") == 1 for s in info.get("streams", []))
    assert len(info.get("chapters") or []) == 1

    # Corrupt cover file must fall back cleanly without cover while STILL embedding tags & chapters
    bad_cover = tmp_path / "bad_cover.jpg"
    bad_cover.write_bytes(b"not a jpeg image at all")
    out_fallback = tmp_path / "tagged_fallback.mp4"
    ok2 = remux_mp4_with_metadata(
        ffmpeg_bin,
        str(src_mp4),
        str(out_fallback),
        meta_file,
        cover_path=str(bad_cover),
    )
    assert ok2 is True
    info2 = _ffprobe_json(out_fallback)
    assert info2["format"].get("tags", {}).get("title") == "直存封装测试"
    assert len(info2.get("chapters") or []) == 1


def test_mp4_embedded_bilingual_subtitle_uses_valid_iso639_2_language(monkeypatch, media_fixture_server, tmp_path):
    base_url = media_fixture_server
    monkeypatch.setattr(proxy_mod, "validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)

    zh_vtt = b"WEBVTT\n\n00:00:00.200 --> 00:00:02.000\n\xe4\xb8\xad\xe6\x96\x87\xe5\xad\x97\xe5\xb9\x95\n"
    en_vtt = b"WEBVTT\n\n00:00:00.200 --> 00:00:02.000\nEnglish caption\n"

    class SubHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/zh.vtt":
                self.send_response(200)
                self.send_header("Content-Type", "text/vtt")
                self.end_headers()
                self.wfile.write(zh_vtt)
                return
            if self.path == "/en.vtt":
                self.send_response(200)
                self.send_header("Content-Type", "text/vtt")
                self.end_headers()
                self.wfile.write(en_vtt)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), SubHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sub_base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        vtok = register_proxy_token(
            f"{base_url}/video.mp4",
            filename="sub_lang.mp4",
            content_type="video/mp4",
            meta_title="字幕语言码测试",
            meta_author="Omni",
            duration_seconds=6.0,
        )
        zh_tok = register_proxy_token(
            f"{sub_base}/zh.vtt",
            filename="sub.zh.srt",
            content_type="application/x-subrip",
            subtitle_lang="zh-Hans",
        )
        en_tok = register_proxy_token(
            f"{sub_base}/en.vtt",
            filename="sub.en.srt",
            content_type="application/x-subrip",
            subtitle_lang="en-US",
        )
        with TestClient(app) as client:
            r = client.post(
                "/api/v1/jobs",
                json={
                    "token": vtok,
                    "mode": "mux_mp4",
                    "subtitle_token": zh_tok,
                    "secondary_subtitle_token": en_tok,
                    "use_aria2": False,
                },
            )
            assert r.status_code == 200
            jid = r.json()["job_id"]
            st = None
            for _ in range(120):
                st = client.get(f"/api/v1/jobs/{jid}").json()
                if st["status"] in ("completed", "failed"):
                    break
                time.sleep(0.1)
            assert st and st["status"] == "completed", st
            out_mp4 = tmp_path / "sub_iso.mp4"
            out_mp4.write_bytes(client.get(st["download_url"]).content)
            info = _ffprobe_json(out_mp4)
            sub_streams = [s for s in info.get("streams", []) if s.get("codec_type") == "subtitle"]
            assert len(sub_streams) == 1
            sub_tags = sub_streams[0].get("tags") or {}
            assert sub_tags.get("language") == "zho", f"Expected ISO-639-2 'zho', got {sub_tags}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_dedicated_extractors_populate_proxy_entry_metadata_and_platform():
    from app.extractors.douyin import build_media_from_aweme
    from app.extractors.xiaohongshu import build_media_from_xhs_note

    dy_media = build_media_from_aweme(
        {
            "aweme_id": "7712805665609092367",
            "desc": "抖音完整简介文案 #测试",
            "author": {"nickname": "抖音达人"},
            "video": {
                "duration": 12000,
                "width": 1080,
                "height": 1920,
                "cover": {"url_list": ["https://p3.douyinpic.com/cover.jpg"]},
                "play_addr": {"url_list": ["https://v26.douyinvod.com/play.mp4"]},
            },
        },
        source_url="https://www.douyin.com/video/7712805665609092367",
        resolved_url="https://www.douyin.com/video/7712805665609092367",
        engine="douyin_test",
    )
    dy_tok = proxy_mod._extract_token_from_url(dy_media.variants[0].download_url)
    dy_entry = proxy_mod.store.get(dy_tok)
    assert dy_entry is not None
    assert dy_entry.platform == "douyin"
    assert dy_entry.source_page_url == "https://www.douyin.com/video/7712805665609092367"
    assert dy_entry.meta_description == "抖音完整简介文案 #测试"

    xhs_media = build_media_from_xhs_note(
        {
            "noteId": "abcdef0123456789abcdef01",
            "title": "小红书主标题",
            "desc": "小红书详细笔记正文",
            "type": "video",
            "user": {"nickname": "薯队长"},
            "imageList": [{"urlDefault": "https://sns-webpic-qc.xhscdn.com/cover.jpg"}],
            "video": {
                "consumer": {"originVideoKey": "stream/origin_demo.mp4"},
                "media": {"stream": {"h264": [{"masterUrl": "https://sns-video-bd.xhscdn.com/demo.mp4", "height": 1080}]}},
            },
        },
        source_url="https://www.xiaohongshu.com/explore/abcdef0123456789abcdef01",
        resolved_url="https://www.xiaohongshu.com/explore/abcdef0123456789abcdef01",
        engine="xhs_test",
    )
    xhs_tok = proxy_mod._extract_token_from_url(xhs_media.variants[0].download_url)
    xhs_entry = proxy_mod.store.get(xhs_tok)
    assert xhs_entry is not None
    assert xhs_entry.platform == "xiaohongshu"
    assert xhs_entry.meta_description == "小红书详细笔记正文"

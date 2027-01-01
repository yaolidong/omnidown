"""TDD tests for NAS server-side offline download library, NFO/cover/subtitle archiving, and security boundaries."""
from __future__ import annotations

import io
import os
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import proxy as proxy_mod, storage
from app.binaries import resolve_ffmpeg, resolve_ffprobe
from app.main import app
from app.models import ExtractedMedia, MediaVariant, SubtitleTrack
from app.proxy import register_proxy_token, register_task_media


@pytest.fixture(scope="module")
def nas_media_server(tmp_path_factory):
    ffmpeg_bin = resolve_ffmpeg()
    if not ffmpeg_bin:
        pytest.skip("ffmpeg unavailable")
    work = tmp_path_factory.mktemp("nas_src")
    mp4_path = work / "nas_demo.mp4"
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
            "testsrc2=size=320x240:rate=24:duration=3",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=3",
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
    Image.new("RGB", (320, 180), (20, 180, 120)).save(img_buf, format="JPEG", quality=90)
    jpg_bytes = img_buf.getvalue()
    vtt_bytes = b"WEBVTT\n\n00:00:00.200 --> 00:00:02.000\nNAS \xe7\xa6\xbb\xe7\xba\xbf\xe5\xad\x97\xe5\xb9\x95\n"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            mapping = {
                "/demo.mp4": (mp4_bytes, "video/mp4"),
                "/cover.jpg": (jpg_bytes, "image/jpeg"),
                "/zh.vtt": (vtt_bytes, "text/vtt"),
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
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", len(mp4_bytes)
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def isolated_nas(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "downloads"
    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OMNIDOWN_DOWNLOAD_DIR", str(dl_dir))
    monkeypatch.setenv("OMNIDOWN_API_KEY", "nas-secret")
    storage.reset_db_connection_for_tests()
    try:
        yield data_dir, dl_dir
    finally:
        storage.reset_db_connection_for_tests()


def test_nas_nfo_xml_and_path_traversal_protection(isolated_nas):
    from app import nas_library

    _, dl_dir = isolated_nas
    xml_text = nas_library.build_nfo_xml(
        title="演示视频 <1> & 2",
        author="UP主甲",
        platform="bilibili",
        source_url="https://www.bilibili.com/video/BV1xx411c7mD",
        description="简介内容",
        premiered="2027-01-01",
        media_id="BV1xx411c7mD",
        thumb_filename="demo.jpg",
    )
    root = ET.fromstring(xml_text)
    assert root.tag == "movie"
    assert root.findtext("title") == "演示视频 <1> & 2"
    assert root.findtext("director") == "UP主甲"
    assert root.findtext("thumb") == "demo.jpg"

    # Hostile traversal naming templates must STILL stay strictly inside dl_dir
    safe_target = nas_library.resolve_safe_output_path(
        dl_dir,
        naming_template="../../../etc/passwd/{author}/{title}",
        platform="bilibili",
        author="../../root",
        title="../shadow",
        quality="1080p",
        ext="mp4",
    )
    assert safe_target.resolve().is_relative_to(dl_dir.resolve())
    assert ".." not in safe_target.parts


def test_nas_save_full_archive_nfo_cover_subtitles_range_play_and_delete(isolated_nas, monkeypatch, nas_media_server):
    from app import notifications

    _, dl_dir = isolated_nas
    base_url, _ = nas_media_server
    monkeypatch.setattr(proxy_mod, "validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.accelerator.validate_public_url", lambda u, **kw: u)

    notified: list[tuple[str, str]] = []

    async def _fake_notify(title: str, body: str, **kw):
        notified.append((title, body))
        return {"sent": 1, "failed": 0}

    monkeypatch.setattr(notifications, "dispatch_notification", _fake_notify)

    vtok = register_proxy_token(
        f"{base_url}/demo.mp4",
        filename="nas_demo.mp4",
        content_type="video/mp4",
        meta_title="NAS离线测试片",
        meta_author="极客作者",
        cover_target_url=f"{base_url}/cover.jpg",
        duration_seconds=3.0,
        platform="bilibili",
        source_page_url="https://www.bilibili.com/video/BV1nasTest001",
        chapters=[{"title": "开场", "start_seconds": 0.0, "end_seconds": 3.0}],
    )
    sub_tok = register_proxy_token(
        f"{base_url}/zh.vtt",
        filename="nas_demo.zh.srt",
        content_type="application/x-subrip",
        subtitle_lang="zh-Hans",
    )
    media = ExtractedMedia(
        task_id="nasmedia0001",
        platform="bilibili",
        platform_label="哔哩哔哩",
        source_url="https://www.bilibili.com/video/BV1nasTest001",
        resolved_url="https://www.bilibili.com/video/BV1nasTest001",
        title="NAS离线测试片",
        author="极客作者",
        duration_seconds=3.0,
        media_kind="video",
        variants=[
            MediaVariant(
                id="v1",
                label="1080p MP4",
                format="mp4",
                quality="1080p",
                download_url=f"/api/v1/stream?token={vtok}",
            )
        ],
        subtitles=[
            SubtitleTrack(
                lang="zh-Hans",
                label="简体中文 .SRT",
                token=sub_tok,
                download_url=f"/api/v1/subtitle?token={sub_tok}&format=srt",
            )
        ],
        extractor_engine="test",
        created_at="2027-01-01T00:00:00Z",
    )
    register_task_media(media)

    hdrs = {"X-OmniDown-Key": "nas-secret"}
    with TestClient(app) as client:
        # Unauthenticated must be 401
        assert client.get("/api/v1/nas/tasks").status_code == 401

        r = client.post(
            "/api/v1/nas/save",
            headers=hdrs,
            json={
                "token": vtok,
                "task_id": "nasmedia0001",
                "mode": "mux_mp4",
                "subtitle_token": sub_tok,
                "naming_template": "{platform}/{author}/{title}",
                "include_nfo": True,
                "include_cover": True,
                "include_subtitles": True,
            },
        )
        assert r.status_code == 200, r.text
        nas_id = r.json()["id"]

        final = None
        for _ in range(150):
            cur = client.get(f"/api/v1/nas/tasks/{nas_id}", headers=hdrs).json()
            if cur["status"] in ("completed", "failed"):
                final = cur
                break
            time.sleep(0.1)

        assert final and final["status"] == "completed", final
        saved_file = dl_dir / final["rel_path"]
        assert saved_file.is_file() and saved_file.stat().st_size > 1000
        assert final["nfo_path"] and (dl_dir / final["nfo_path"]).is_file()
        assert final["cover_path"] and (dl_dir / final["cover_path"]).is_file()
        assert final["subtitle_paths"] and (dl_dir / final["subtitle_paths"][0]).is_file()
        assert "NAS 离线字幕" in (dl_dir / final["subtitle_paths"][0]).read_text(encoding="utf-8")

        # Must also mark archive & trigger notification
        assert storage.is_archived("bilibili", "https://www.bilibili.com/video/BV1nasTest001")
        assert len(notified) == 1

        # Library search + Range playback + Cover endpoint + Ticket download
        lib = client.get("/api/v1/nas/library?q=NAS离线测试片", headers=hdrs).json()
        assert lib["total"] == 1
        assert lib["items"][0]["id"] == nas_id

        r_range = client.get(
            f"/api/v1/nas/files/{nas_id}",
            headers={**hdrs, "Range": "bytes=0-1023"},
        )
        assert r_range.status_code == 206
        assert len(r_range.content) == 1024

        r_cov = client.get(f"/api/v1/nas/files/{nas_id}/cover", headers=hdrs)
        assert r_cov.status_code == 200 and r_cov.content.startswith(b"\xff\xd8\xff")

        # Delete task with delete_files=true removes disk artifacts cleanly
        r_del = client.delete(f"/api/v1/nas/tasks/{nas_id}?delete_files=true", headers=hdrs)
        assert r_del.status_code == 200
        assert not saved_file.exists()
        assert not (dl_dir / final["nfo_path"]).exists()


def test_nas_routes_fail_closed_for_lan_without_api_key(monkeypatch, tmp_path):
    monkeypatch.setenv("OMNIDOWN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIDOWN_DOWNLOAD_DIR", str(tmp_path / "downloads"))
    monkeypatch.delenv("OMNIDOWN_API_KEY", raising=False)
    storage.reset_db_connection_for_tests()
    try:
        with TestClient(app, base_url="http://192.168.1.2", client=("192.168.1.5", 5555)) as lan:
            assert lan.get("/api/v1/nas/tasks").status_code == 403
            assert lan.post("/api/v1/nas/save", json={"url": "https://example.com/v"}).status_code == 403
    finally:
        storage.reset_db_connection_for_tests()


def test_nas_direct_mode_rejects_html_embeds_metadata_cover_danmaku_and_supports_range_ticket(
    isolated_nas, monkeypatch, nas_media_server
):
    import json
    from app import danmaku as dm_mod
    from app.models import GalleryImage

    _, dl_dir = isolated_nas
    base_url, _ = nas_media_server
    monkeypatch.setattr(proxy_mod, "validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.sanitizer.validate_public_url", lambda u, **kw: u)
    monkeypatch.setattr("app.accelerator.validate_public_url", lambda u, **kw: u)

    async def _fake_dm(cid: str) -> bytes:
        assert cid == "555666777"
        return '<?xml version="1.0" encoding="UTF-8"?><i><d p="1.0,1,25,16777215,1,0,u,1">直存弹幕</d></i>'.encode("utf-8")

    monkeypatch.setattr(dm_mod, "fetch_bilibili_danmaku_xml", _fake_dm)

    # Extra tiny local server serving a fake HTML 200 error page + 2 gallery images
    img_buf = io.BytesIO()
    Image.new("RGB", (64, 64), (200, 50, 80)).save(img_buf, format="JPEG", quality=90)
    gal_jpg = img_buf.getvalue()

    class ExtraHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/fake_html.mp4":
                body = b"<html><body>403 WAF challenge page</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path in ("/g1.jpg", "/g2.jpg"):
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(gal_jpg)))
                self.end_headers()
                self.wfile.write(gal_jpg)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), ExtraHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    extra_base = f"http://127.0.0.1:{srv.server_address[1]}"
    hdrs = {"X-OmniDown-Key": "nas-secret"}
    try:
        with TestClient(app) as client:
            # 1. Direct mode MUST reject fake HTML 200 response via verify_media_output
            bad_tok = register_proxy_token(
                f"{extra_base}/fake_html.mp4",
                filename="fake.mp4",
                content_type="video/mp4",
                meta_title="假视频",
                meta_author="坏节点",
                platform="douyin",
            )
            r_bad = client.post(
                "/api/v1/nas/save",
                headers=hdrs,
                json={"token": bad_tok, "mode": "direct", "use_aria2": False},
            )
            assert r_bad.status_code == 200
            bad_id = r_bad.json()["id"]
            bad_final = None
            for _ in range(80):
                cur = client.get(f"/api/v1/nas/tasks/{bad_id}", headers=hdrs).json()
                if cur["status"] in ("completed", "failed"):
                    bad_final = cur
                    break
                time.sleep(0.05)
            assert bad_final and bad_final["status"] == "failed", f"Expected HTML garbage to fail, got {bad_final}"

            # 2. Direct progressive MP4 (token-only, NO task_id!) must embed metadata, attached_pic cover & danmaku!
            good_tok = register_proxy_token(
                f"{base_url}/demo.mp4",
                filename="direct_prog.mp4",
                content_type="video/mp4",
                meta_title="直存元标签样片",
                meta_author="直存作者",
                meta_description="直存完整简介",
                cover_target_url=f"{base_url}/cover.jpg",
                duration_seconds=3.0,
                platform="bilibili",
                source_page_url="https://www.bilibili.com/video/BV1directMeta",
                danmaku_cid="555666777",
            )
            r_ok = client.post(
                "/api/v1/nas/save",
                headers=hdrs,
                json={
                    "token": good_tok,
                    "mode": "direct",
                    "naming_template": "{platform}/{author}/{title}",
                    "include_nfo": True,
                    "include_cover": True,
                    "include_danmaku": True,
                    "use_aria2": False,
                },
            )
            assert r_ok.status_code == 200
            ok_id = r_ok.json()["id"]
            ok_final = None
            for _ in range(120):
                cur = client.get(f"/api/v1/nas/tasks/{ok_id}", headers=hdrs).json()
                if cur["status"] in ("completed", "failed"):
                    ok_final = cur
                    break
                time.sleep(0.05)
            assert ok_final and ok_final["status"] == "completed", ok_final
            saved_mp4 = dl_dir / ok_final["rel_path"]
            assert saved_mp4.is_file()
            ffprobe = resolve_ffprobe()
            if ffprobe:
                probe = json.loads(
                    subprocess.run(
                        [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(saved_mp4)],
                        capture_output=True,
                        text=True,
                        check=True,
                    ).stdout
                )
                tags = probe["format"].get("tags") or {}
                assert tags.get("title") == "直存元标签样片"
                assert tags.get("artist") == "直存作者"
                assert tags.get("album") == "OmniDown"
                assert any(
                    s.get("disposition", {}).get("attached_pic") == 1 for s in probe.get("streams", [])
                ), "Direct-saved MP4 should embed attached_pic cover"
            assert ok_final["danmaku_path"] and (dl_dir / ok_final["danmaku_path"]).is_file()
            assert "直存弹幕" in (dl_dir / ok_final["danmaku_path"]).read_text(encoding="utf-8")

            # 3. Single inline playback ticket MUST allow multiple Range seeks for <video> playback!
            tk_resp = client.post(
                "/api/v1/download-ticket",
                headers=hdrs,
                json={"path": f"/api/v1/nas/files/{ok_id}"},
            )
            assert tk_resp.status_code == 200
            play_tk = tk_resp.json()["ticket"]
            rg1 = client.get(f"/api/v1/nas/files/{ok_id}?ticket={play_tk}", headers={"Range": "bytes=0-255"})
            rg2 = client.get(f"/api/v1/nas/files/{ok_id}?ticket={play_tk}", headers={"Range": "bytes=256-511"})
            assert rg1.status_code == 206 and len(rg1.content) == 256
            assert rg2.status_code == 206 and len(rg2.content) == 256

            # 4. Gallery deduplication + full directory cleanup on delete_files=true
            g1_tok = register_proxy_token(f"{extra_base}/g1.jpg", filename="01.jpg", content_type="image/jpeg")
            g2_tok = register_proxy_token(f"{extra_base}/g2.jpg", filename="02.jpg", content_type="image/jpeg")
            gmedia = ExtractedMedia(
                task_id="nasgal0001",
                platform="xiaohongshu",
                platform_label="小红书",
                source_url="https://www.xiaohongshu.com/explore/abcdef0123456789abcdef01",
                resolved_url="https://www.xiaohongshu.com/explore/abcdef0123456789abcdef01",
                title="双图图集",
                author="图集作者",
                media_kind="gallery",
                gallery=[
                    GalleryImage(index=1, preview_url=f"/api/v1/thumb?token={g1_tok}", download_url=f"/api/v1/stream?token={g1_tok}"),
                    GalleryImage(index=2, preview_url=f"/api/v1/thumb?token={g2_tok}", download_url=f"/api/v1/stream?token={g2_tok}"),
                ],
                extractor_engine="test",
                created_at="2027-01-01T00:00:00Z",
            )
            register_task_media(gmedia)

            gal_ids = []
            gal_finals = []
            for _ in range(2):
                rg = client.post(
                    "/api/v1/nas/save",
                    headers=hdrs,
                    json={"task_id": "nasgal0001", "mode": "gallery", "naming_template": "{platform}/{author}/{title}"},
                )
                assert rg.status_code == 200
                gid = rg.json()["id"]
                gal_ids.append(gid)
                gf = None
                for _ in range(80):
                    cur = client.get(f"/api/v1/nas/tasks/{gid}", headers=hdrs).json()
                    if cur["status"] in ("completed", "failed"):
                        gf = cur
                        break
                    time.sleep(0.05)
                assert gf and gf["status"] == "completed", gf
                gal_finals.append(gf)

            dir1 = (dl_dir / gal_finals[0]["rel_path"]).parent
            dir2 = (dl_dir / gal_finals[1]["rel_path"]).parent
            assert dir1 != dir2, f"Duplicate gallery save overwrote {dir1}!"
            assert (dir1 / "01.jpg").is_file() and (dir1 / "02.jpg").is_file()
            assert (dir2 / "01.jpg").is_file() and (dir2 / "02.jpg").is_file()

            # Deleting gallery #1 with delete_files=true must delete ALL files inside dir1 (including 02.jpg!)
            r_del = client.delete(f"/api/v1/nas/tasks/{gal_ids[0]}?delete_files=true", headers=hdrs)
            assert r_del.status_code == 200
            assert not (dir1 / "01.jpg").exists()
            assert not (dir1 / "02.jpg").exists()
            assert not dir1.exists()
            # Gallery #2 must remain untouched
            assert (dir2 / "01.jpg").is_file() and (dir2 / "02.jpg").is_file()
    finally:
        srv.shutdown()
        srv.server_close()


def test_nas_symlink_inside_root_rejected_and_startup_recovers_orphaned_tasks(isolated_nas):
    from app import nas_library

    _, dl_dir = isolated_nas
    real_sub = dl_dir / "real_sub"
    real_sub.mkdir(parents=True, exist_ok=True)
    link_sub = dl_dir / "link_sub"
    link_sub.symlink_to(real_sub, target_is_directory=True)
    with pytest.raises(ValueError, match="符号链接"):
        nas_library._assert_inside_root(dl_dir, link_sub / "video.mp4")

    # Seed an orphaned running task left behind by a prior crash/restart
    now = time.time()
    with nas_library._db() as conn:
        conn.execute(
            """
            INSERT INTO nas_downloads (
                id, platform, source_url, title, author, mode, status, progress_pct, stage, request_json, created_at, updated_at
            ) VALUES ('deadbeef000000000001', 'bilibili', 'https://www.bilibili.com/video/BV1x', '中断任务', '作者', 'direct', 'running', 40, '下载中…', '{}', ?, ?)
            """,
            (now, now),
        )
    recovered = nas_library.recover_orphaned_nas_tasks()
    assert recovered >= 1
    task = nas_library.get_nas_task("deadbeef000000000001")
    assert task and task["status"] == "failed"
    assert "重启" in (task["error"] or "")

"""TDD tests for automatic UGE cascade fallback on universal links and subscription auto-NAS archiving."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import cookies, events, nas_library, storage, subscriptions as sub
from app.extractors import playlist
from app.extractors.uge_sniffer import NoStreamsFound
from app.models import ExtractedMedia, MediaVariant, PlaylistEntryItem, PlaylistInspectResponse
from app.security import OmniDownSecurityMiddleware


def _fake_uge_media(url: str) -> ExtractedMedia:
    return ExtractedMedia(
        task_id="ugeauto0001",
        platform="universal",
        platform_label="通用站点 · UGE",
        source_url=url,
        resolved_url=url,
        title="课程视频 #1",
        author="course.example.com",
        media_kind="video",
        variants=[
            MediaVariant(
                id="uge_1",
                label="#1 嗅探视频直链 (MP4)",
                format="mp4",
                quality="Direct",
                download_url="/api/v1/stream?token=dummy12345678",
            )
        ],
        extractor_engine="uge_playwright_sniffer",
        created_at="2027-01-01T00:00:00Z",
    )


@pytest.mark.asyncio
async def test_universal_extract_auto_cascades_to_uge(monkeypatch):
    from app import extractors as ext_pkg

    uge_calls: list[str] = []

    async def _fail_ytdlp(url, **kw):
        raise RuntimeError("Unsupported URL: no yt-dlp extractor")

    async def _ok_uge(url, **kw):
        uge_calls.append(url)
        return _fake_uge_media(url)

    monkeypatch.setattr(ext_pkg, "extract_with_ytdlp", _fail_ytdlp)
    monkeypatch.setattr(ext_pkg, "sniff_webpage_media", _ok_uge)

    # 1. Default auto_uge_fallback=True cascades seamlessly
    media = await ext_pkg.dispatch_extract("https://course.example.com/lesson/1", "universal")
    assert media.extractor_engine == "uge_playwright_sniffer"
    assert uge_calls == ["https://course.example.com/lesson/1"]

    # 2. auto_uge_fallback=False preserves original yt-dlp failure without invoking UGE
    uge_calls.clear()
    with pytest.raises(RuntimeError, match="Unsupported URL"):
        await ext_pkg.dispatch_extract(
            "https://course.example.com/lesson/2", "universal", auto_uge_fallback=False
        )
    assert uge_calls == []

    # 3. When UGE also finds no streams, original error is raised clearly
    async def _empty_uge(url, **kw):
        raise NoStreamsFound("no stream")

    monkeypatch.setattr(ext_pkg, "sniff_webpage_media", _empty_uge)
    with pytest.raises(RuntimeError, match="Unsupported URL"):
        await ext_pkg.dispatch_extract("https://course.example.com/lesson/3", "universal")


def test_subscription_auto_nas_enqueues_new_works_anonymously(monkeypatch):
    now = [20000]
    enqueued: list[nas_library.NasSaveRequest] = []
    replies = [
        PlaylistInspectResponse(
            is_playlist=True,
            source_kind="profile",
            playlist_title="Demo",
            total_count=1,
            entries=[
                PlaylistEntryItem(
                    index=1,
                    id="729000000000000001",
                    title="old",
                    url="https://www.douyin.com/video/729000000000000001",
                )
            ],
        ),
        PlaylistInspectResponse(
            is_playlist=True,
            source_kind="profile",
            playlist_title="Demo",
            total_count=2,
            entries=[
                PlaylistEntryItem(
                    index=1,
                    id="729000000000000002",
                    title="new",
                    url="https://www.douyin.com/video/729000000000000002",
                ),
                PlaylistEntryItem(
                    index=2,
                    id="729000000000000001",
                    title="old",
                    url="https://www.douyin.com/video/729000000000000001",
                ),
            ],
        ),
    ]

    async def _inspect(url, **options):
        assert options["anonymous"] is True and not options.get("cookies")
        return replies.pop(0)

    def _fake_enqueue(req: nas_library.NasSaveRequest):
        enqueued.append(req)
        return {"id": f"fake_{len(enqueued)}", "status": "queued"}

    with TemporaryDirectory(dir=Path.cwd()) as directory:
        monkeypatch.setenv("OMNIDOWN_DATA_DIR", directory)
        monkeypatch.setenv("OMNIDOWN_API_KEY", "sub-secret")
        monkeypatch.setattr(storage, "_CONN", None)
        monkeypatch.setattr(cookies, "_read_raw", lambda: pytest.fail("must stay anonymous"))
        monkeypatch.setattr(playlist, "inspect_playlist", _inspect)
        monkeypatch.setattr(sub, "_now", lambda: now[0])
        monkeypatch.setattr(nas_library, "enqueue_nas_save", _fake_enqueue)

        app_sub = FastAPI()
        app_sub.add_middleware(OmniDownSecurityMiddleware)
        app_sub.include_router(sub.router)

        hdrs = {"X-OmniDown-Key": "sub-secret"}
        sub_q = events.subscribe_queue()
        try:
            with TestClient(app_sub, headers=hdrs) as client:
                created = client.post("/api/v1/subscriptions", json={"url": "https://www.douyin.com/user/creator1"})
                assert created.status_code == 201
                key = created.json()["id"]

                # Enable auto_nas
                r_toggle = client.post(f"/api/v1/subscriptions/{key}/auto-nas", json={"enabled": True})
                assert r_toggle.status_code == 200
                assert r_toggle.json()["auto_nas"] is True
                assert client.get("/api/v1/subscriptions").json()[0]["auto_nas"] is True

                # Baseline check must NOT auto-enqueue existing baseline videos
                assert client.post(f"/api/v1/subscriptions/{key}/check").json()["result"] == "baseline"
                assert enqueued == []

                # Advance past cooldown and check again -> only the new video auto-enqueues anonymously!
                now[0] += sub.COOLDOWN + 5
                r_next = client.post(f"/api/v1/subscriptions/{key}/check")
                assert r_next.status_code == 200
                assert r_next.json()["added"] == 1
                assert len(enqueued) == 1
                assert enqueued[0].url == "https://www.douyin.com/video/729000000000000002"
                assert enqueued[0].anonymous is True

                # Verify SSE subscription_update was published
                ev = sub_q.get_nowait()
                assert ev["event"] == "subscription_update"
                assert ev["data"]["added"] == 1
        finally:
            events.unsubscribe_queue(sub_q)
            storage.reset_db_connection_for_tests()

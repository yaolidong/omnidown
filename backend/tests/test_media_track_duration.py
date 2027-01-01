"""Exercise real FFmpeg jobs where the longer track can hide a truncated one."""
import json
import shutil
import subprocess

import pytest

from app import media_validation, proxy
from app.models import TranscodeJobCreateRequest


pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
needs_probe = pytest.mark.skipif(not shutil.which("ffprobe"), reason="FFprobe required")


@pytest.fixture(params=[pytest.param(True, marks=needs_probe), False], ids=["probe", "ffmpeg-only"])
def inspector(request, monkeypatch):
    probe = shutil.which("ffprobe") if request.param else None
    monkeypatch.setattr(media_validation, "resolve_ffprobe", lambda: probe)
    monkeypatch.setattr(proxy, "resolve_ffprobe", lambda: probe)


def _make_mp4(path, video, audio, *, subtitle=False, cover=False):
    cmd = ["ffmpeg", "-nostdin", "-v", "error"]
    if video:
        cmd += ["-f", "lavfi", "-i", f"testsrc2=size=96x64:rate=10:duration={video}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=duration={audio}"]
    if subtitle:
        cmd += ["-f", "srt", "-i", "pipe:0", "-c:s", "mov_text"]
    cmd += ["-c:v", "mjpeg" if cover else "libx264", "-c:a", "aac"]
    if cover:
        cmd += ["-vf", "trim=end_frame=1", "-disposition:v", "attached_pic"]
    subprocess.run([*cmd, str(path)], input=b"1\n00:00:00,000 --> 00:00:09,000\nHi\n\n",
                   check=True, timeout=30)


@pytest.mark.parametrize("expected", [6, None])
@pytest.mark.parametrize("video,audio", [(6, 6), (6, 5.8), (6, 2), (2, 6)])
async def test_mp4_tail(tmp_path, inspector, expected, video, audio):
    path = tmp_path / "output.mp4"
    _make_mp4(path, video, audio)
    check = media_validation.verify_media_output(str(path), "mux_mp4", expected_duration=expected)
    if 2 in (video, audio):
        with pytest.raises(media_validation.MediaError, match="音视频轨"):
            await check
    else:
        await check


async def test_cover_is_not_video(tmp_path, inspector):
    path = tmp_path / "cover.mp4"
    _make_mp4(path, 1, 6, cover=True)
    await media_validation.verify_media_output(str(path), "m4a", expected_duration=6)
    with pytest.raises(media_validation.MediaError, match="缺少视频轨"):
        await media_validation.verify_media_output(str(path), "mux_mp4")


async def test_subtitle_and_single_tracks(tmp_path, inspector):
    path = tmp_path / "sub.mp4"
    _make_mp4(path, 6, 6, subtitle=True)
    await media_validation.verify_media_output(str(path), "h264_mp4", require_subtitle=True)
    for mode, video, audio in [("mute_mp4", 6, None), ("m4a", None, 6)]:
        path = tmp_path / f"{mode}.mp4"
        _make_mp4(path, video, audio)
        await media_validation.verify_media_output(str(path), mode, expected_duration=6)
        with pytest.raises(media_validation.MediaError, match="字幕"):
            await media_validation.verify_media_output(str(path), mode, require_subtitle=True)


@pytest.fixture
def ffmpeg_only(monkeypatch):
    for module in (proxy, media_validation):
        monkeypatch.setattr(module, "resolve_ffprobe", lambda: None)


@pytest.mark.parametrize("case", ["retry", "unknown", "expired", "silent", "split", "mute", "hls"])
async def test_source_audio_job(tmp_path, monkeypatch, ffmpeg_only, case):
    source = tmp_path / "source.mp4"
    _make_mp4(source, 6, None if case in ("silent", "split") else 6)
    separate = None
    if case == "split":
        separate = str(tmp_path / "audio.m4a")
        _make_mp4(separate, None, 6)
    if case == "hls":
        playlist = tmp_path / "clip.m3u8"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), "-c", "copy",
                        "-hls_time", "2", str(playlist)], check=True, timeout=15)
        source = playlist

    real_run = subprocess.run
    probes = []

    def interrupt_probe(cmd, **kwargs):
        if str(source) in cmd and "-i" in cmd:
            probes.append(cmd)
            if case == "expired":
                return subprocess.CompletedProcess(cmd, 1, stderr="Server returned 403 Forbidden")
            if case in ("unknown", "split", "mute") or (case == "retry" and len(probes) == 1):
                return subprocess.CompletedProcess(cmd, 1, stderr="Connection reset by peer")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", interrupt_probe)
    entry = proxy.ProxyEntry(str(source), {}, source.name, audio_url_for_mux=separate, duration_seconds=6)
    mode = "mute_mp4" if case == "mute" else "mux_mp4"
    req = TranscodeJobCreateRequest(token="fixture01", mode=mode, use_aria2=False)
    job = proxy._TranscodeJob(job_id="audio", filename="out.mp4")
    clip = (1, 4) if case in ("retry", "split") else (None, None)
    try:
        await proxy._run_async_ffmpeg_job(job, entry, req, *clip)
        if case in ("unknown", "expired"):
            assert job.status == "failed"
            assert job.out_path is None and job.tmp_dir is None
            assert job.error_code == ("expired" if case == "expired" else "network")
        else:
            assert job.status == "completed", job.error
            silent = case in ("silent", "mute")
            await media_validation.verify_media_output(
                job.out_path, "mute_mp4" if silent else "mux_mp4",
                expected_duration=3 if clip[0] else 6, require_audio=not silent,
            )
        assert len(probes) == {"retry": 2, "unknown": 2, "split": 0, "mute": 0}.get(case, 1)
    finally:
        if job.tmp_dir:
            shutil.rmtree(job.tmp_dir)


@pytest.mark.parametrize("force_h264", [True, False])
async def test_direct_mux_rejects_lost_audio(tmp_path, monkeypatch, ffmpeg_only, force_h264):
    source = tmp_path / "source.mp4"
    _make_mp4(source, 6, 6)
    entry = proxy.ProxyEntry(str(source), {}, "out.mp4", duration_seconds=6)
    real_run = subprocess.run

    def lose_audio(cmd, **kwargs):
        if cmd[-1] == str(tmp_path / "out.mp4"):
            cmd = [*cmd[:-1], "-an", cmd[-1]]
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", lose_audio)
    with pytest.raises(media_validation.MediaError, match="缺少音轨"):
        await proxy._mux_or_transcode_mp4(entry, str(tmp_path), force_h264=force_h264)


def _durations(path):
    data = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration",
        "-of", "json", str(path),
    ], timeout=15)
    return {s["codec_type"]: float(s["duration"]) for s in json.loads(data)["streams"]}


@pytest.mark.parametrize("video,audio,mode,success", [
    (6, 6, "mux_mp4", True),
    (6, 2, "mux_mp4", False),
    (2, 6, "mux_mp4", False),
    (2, 2, "mux_mp4", False),
    (6, 5.8, "mux_mp4", True),
    (None, 6, "m4a", True),
    (None, 2, "m4a", False),
    (6, None, "mute_mp4", True),
])
@needs_probe
async def test_job_checks_each_track(tmp_path, video, audio, mode, success, inspector):
    source = tmp_path / "source.mp4"
    _make_mp4(source, video, audio)
    tracks = {k: v for k, v in (("video", video), ("audio", audio)) if v}
    assert _durations(source) == pytest.approx(tracks, abs=0.1)

    entry = proxy.ProxyEntry(str(source), {}, source.name, duration_seconds=6)
    req = TranscodeJobCreateRequest(token="fixture01", mode=mode)
    job = proxy._TranscodeJob(job_id="tracks", filename="out.m4a" if mode == "m4a" else "out.mp4")
    try:
        await proxy._run_async_ffmpeg_job(job, entry, req, None, None)
        if success:
            assert job.status == "completed", job.error
            assert job.progress_pct == 100
            assert _durations(job.out_path) == pytest.approx(tracks, abs=0.1)
        else:
            assert job.status == "failed"
            assert job.error_code == "invalid_media"
            assert job.progress_pct < 100
            assert job.out_path is None
            assert job.tmp_dir is None
    finally:
        if job.tmp_dir:
            shutil.rmtree(job.tmp_dir)


async def test_matroska_without_stream_duration_uses_container(tmp_path, inspector):
    source = tmp_path / "audio.mka"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=duration=6",
        "-c:a", "aac", str(source),
    ], check=True, timeout=30)
    await media_validation.verify_media_output(str(source), "m4a", expected_duration=6)
    with pytest.raises(media_validation.MediaError, match="输出时长"):
        await media_validation.verify_media_output(str(source), "m4a", expected_duration=12)

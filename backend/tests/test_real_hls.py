"""Generate local media. Exercise real HTTP byte ranges and the production muxer."""
import http.server
import json
import re
import shutil
import subprocess
import threading

import httpx
import pytest

from app import accelerator, proxy
from app.models import TranscodeJobCreateRequest


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg suite required")
async def test_real_hls_single_file(tmp_path, monkeypatch):
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=12",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-t", "6", "-c:v", "libx264", "-g", "24", "-sc_threshold", "0", "-c:a", "aac",
        "-hls_time", "2", "-hls_flags", "single_file", "-hls_list_size", "0",
        str(tmp_path / "clip.m3u8"),
    ], check=True, timeout=30)
    assert (tmp_path / "clip.m3u8").read_text().count("#EXT-X-BYTERANGE:") == 3

    class Origin(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/clip.m3u8", "/clip.ts"):
                return self.send_error(404)
            body = (tmp_path / self.path[1:]).read_bytes()
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
            if match:
                start = int(match[1])
                end = min(int(match[2] or len(body) - 1), len(body) - 1)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
                body = body[start:end+1]
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "video/mp2t" if self.path.endswith(".ts") else "application/vnd.apple.mpegurl")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Origin) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        def fixture_only(url):
            assert url in {base + "/clip.m3u8", base + "/clip.ts"}
            return url
        monkeypatch.setattr(accelerator, "validate_public_url", fixture_only)
        monkeypatch.setattr(accelerator, "build_safe_async_client",
                            lambda **kw: httpx.AsyncClient(trust_env=False, **kw))
        job = proxy._TranscodeJob(job_id="sample")
        try:
            entry = proxy.ProxyEntry(base + "/clip.m3u8", {}, "test.mp4", is_hls=True, duration_seconds=6)
            req = TranscodeJobCreateRequest(token="fixture01", mode="mux_mp4")
            await proxy._run_async_ffmpeg_job(job, entry, req, None, None)
            assert job.status == "completed", job.error
            info = json.loads(subprocess.check_output([
                "ffprobe", "-v", "error", "-count_frames", "-show_entries",
                "stream=codec_type,nb_read_frames:format=duration", "-of", "json", job.out_path
            ], timeout=15))
            tracks = {s["codec_type"]: s for s in info["streams"]}
            assert "audio" in tracks
            assert int(tracks["video"]["nb_read_frames"]) == 72
            assert abs(float(info["format"]["duration"]) - 6) < 0.2
        finally:
            server.shutdown()
            thread.join(timeout=2)
            if job.tmp_dir:
                shutil.rmtree(job.tmp_dir, ignore_errors=True)

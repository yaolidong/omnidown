---
name: omnidown-extractor-ops
description: Diagnose, test, and update OmniDown media extractors for Douyin, Xiaohongshu, X/Twitter, and yt-dlp when platform schemas or anti-bot signatures change.
---

# OmniDown Extractor Operations

Use this skill when debugging failed link extractions, verifying redirect chains, checking anti-bot / WAF behavior, or validating media stream reachability for Douyin, Xiaohongshu, X (Twitter), or universal `yt-dlp` sites.

## Diagnostic Workflow

1. **Run the diagnostic helper script** from the repository root (ensure `PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright` is exported if Playwright fallback is needed):
   ```bash
   PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright python3 /home/antigravity/omnidown/.agents/skills/omnidown-extractor-ops/scripts/diagnose_url.py "<url_or_share_text>"
   ```
2. **Inspect the JSON output**:
   - `detected_urls`: Confirms the share-text sanitizer extracted the URL without trailing punctuation or dropping `xsec_token`.
   - `platform`: Should be one of `douyin`, `xiaohongshu`, `twitter_x`, or `universal`.
   - `redirect_chain`: Verifies `v.douyin.com`, `xhslink.com`, or `t.co` resolved to a canonical public URL.
   - `extraction`: Reports `extractor_engine`, `media_kind`, `variants` count, `gallery` count, and any error.
   - `stream_checks`: Issues a `Range: bytes=0-1023` probe against the primary resolved media stream using the stored platform headers (`Referer`/`User-Agent`) to confirm HTTP `200`/`206` reachability.
3. **Troubleshooting by platform**:
   - **Douyin (`douyin.py`)**: If Tier 1 `_ROUTER_DATA` returns empty `item_list`, check whether Douyin updated the HTML `<script>` container or requires a fresh cookie via `POST /api/v1/settings/cookies`. Verify `playwm` -> `play` replacement and `aweme.snssdk.com` fallback.
   - **Xiaohongshu (`xiaohongshu.py`)**: Always preserve `xsec_token` in query parameters! Check JS `undefined` sanitization before `json.loads()` on `window.__INITIAL_STATE__`, or inspect `video.media.stream` (`h264`/`h265`).
   - **X / Twitter (`twitter_x.py`)**: Compare `api.vxtwitter.com` output against `yt-dlp --dump-single-json`. For age-restricted tweets, configure an X cookie.
   - **Universal (`universal_ytdlp.py`)**: Run `python3 -m pip install -U yt-dlp` and confirm `node --version` >= 22 and `ffmpeg` is on `PATH`.

## Validation

After updating an extractor, run the backend test suite:
```bash
cd /home/antigravity/omnidown/backend && python3 -m pytest -v
```
All unit and integration tests must pass with 0 failures.

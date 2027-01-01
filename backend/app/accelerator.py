from __future__ import annotations

import asyncio
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from app.binaries import resolve_aria2c
from app.sanitizer import (
    build_safe_async_client,
    is_socks_proxy,
    subprocess_proxy_env,
    validate_public_url,
)
from app.media_validation import MediaError, terminate_process

# Only these headers may survive a restart or be given to tools that follow
# redirects without a per-hop credential policy.
PUBLIC_HEADERS = frozenset({'user-agent', 'accept', 'accept-language', 'accept-encoding', 'referer', 'origin'})


def public_headers(headers: dict[str, str]) -> dict[str, str]:
    """Tools and cross-origin requests must not inherit signed page URLs."""
    clean = {}
    for name, value in headers.items():
        key = name.lower()
        if key not in PUBLIC_HEADERS:
            continue
        if key in ('referer', 'origin'):
            try:
                url = urlsplit(value)
                if (url.scheme not in ('http', 'https') or not url.hostname or url.username is not None
                        or '\\' in url.netloc or any(c.isspace() for c in url.netloc)):
                    continue
                value = f'{url.scheme}://{url.netloc}' + ('/' if key == 'referer' else '')
            except ValueError:
                continue
        clean[name] = value
    return clean


def scoped_headers(origin: str, headers: dict[str, str]):
    async def restrict(request: httpx.Request) -> None:
        same_origin = urlsplit(str(request.url))[:2] == urlsplit(origin)[:2]
        for name in headers:
            key = name.lower()
            if key == 'proxy-authorization' or (not same_origin and key not in PUBLIC_HEADERS):
                request.headers.pop(key, None)
        if not same_origin:
            request.headers.pop('cookie', None)
            request.headers.pop('authorization', None)
            for key in ('referer', 'origin'):
                if key in request.headers:
                    value = request.headers.pop(key)
                    request.headers.update(public_headers({key: value}))
    return {'request': [restrict]}


def check_expired(status: int) -> None:
    if status in (403, 404, 410):
        raise MediaError('expired', '链接已失效或受限，请重新解析')


_TIME_TOKEN_RE = re.compile(r"^\d+(?::\d{1,2}){0,2}(?:\.\d{1,3})?$")


def parse_time_to_seconds(value: str | float | int | None) -> float | None:
    """Strictly parse a user timecode ('90', '01:30', '01:02:03.5') into non-negative seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        if val < 0 or val > 86400 * 2:
            raise ValueError("时间范围超出有效区间")
        return round(val, 3)

    s = str(value).strip()
    if not s:
        return None
    if not _TIME_TOKEN_RE.match(s):
        raise ValueError(f"无效的时间格式: {s!r}（请使用 MM:SS 或 HH:MM:SS，例如 00:15 或 01:30）")

    parts = s.split(":")
    total = 0.0
    for p in parts:
        total = total * 60.0 + float(p)
    if total < 0 or total > 86400 * 2:
        raise ValueError("时间范围超出有效区间")
    return round(total, 3)


async def aria2_prefetch_file(
    target_url: str,
    headers: dict[str, str],
    dest_dir: str,
    filename: str,
    *,
    connections: int = 8,
) -> str | None:
    """Download an HTTP(S) media stream with aria2c multi-connection acceleration (-x 8 -s 8)."""
    if any(k.lower() not in PUBLIC_HEADERS for k in headers):
        return None
    if not target_url.startswith(("http://", "https://")):
        return None
    validate_public_url(target_url)
    aria2_bin = resolve_aria2c()
    if not aria2_bin:
        return None

    if is_socks_proxy():
        # aria2c does not natively support SOCKS5 proxies; let httpx/http_prefetch_file handle it instead.
        return None

    conns = max(1, min(connections, 16))
    cmd = [
        aria2_bin,
        "--no-conf",
        "--quiet=true",
        f"-x{conns}",
        f"-s{conns}",
        "-k1M",
        "--file-allocation=none",
        "--auto-file-renaming=false",
        "--allow-overwrite=true",
        "--connect-timeout=10",
        "--timeout=30",
        "--max-tries=2",
        "-d",
        dest_dir,
        "-o",
        filename,
    ]
    for k, v in public_headers(headers).items():
        clean_k = re.sub(r"[\r\n:]+", "", str(k)).strip()
        clean_v = re.sub(r"[\r\n]+", " ", str(v)).strip()
        if clean_k and clean_v:
            cmd.append(f"--header={clean_k}: {clean_v}")
    cmd.append(target_url)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=subprocess_proxy_env(),
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=180.0)
        except asyncio.TimeoutError:
            return None
        finally:
            if proc.returncode is None:
                await terminate_process(proc)

        out_path = os.path.join(dest_dir, filename)
        if proc.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            return out_path
    except Exception:
        return None
    return None


async def http_prefetch_file(
    url: str,
    dst_path: str | Path,
    headers: dict[str, str] | None = None,
    timeout: float = 180.0,
) -> str:
    """Stream a remote HTTP(S) media resource to local disk via safe httpx (supports SOCKS5 & redirect SSRF checks)."""
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"Unsupported prefetch URL: {url!r}")
    validate_public_url(url)

    req_headers = dict(headers or {})
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_name(dst.name + ".part")

    client_timeout = httpx.Timeout(connect=15.0, read=timeout, write=30.0, pool=15.0)
    try:
        async with build_safe_async_client(
            timeout=client_timeout,
            event_hooks=scoped_headers(url, req_headers),
        ) as client:
            async with client.stream("GET", url, headers=req_headers) as resp:
                check_expired(resp.status_code)
                if resp.status_code >= 400:
                    raise MediaError("network", f"上游返回 HTTP {resp.status_code}")
                ct = (resp.headers.get("content-type") or "").lower()
                if ct.startswith(("text/html", "application/xhtml+xml", "application/json")):
                    raise MediaError("expired", "上游没有返回有效媒体，请检查权限或重新解析")
                written = 0
                with part.open("wb") as fp:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        if chunk:
                            fp.write(chunk)
                            written += len(chunk)
        if written <= 0 or not part.is_file():
            raise MediaError("network", "上游返回空媒体流，请稍后重试")
        part.replace(dst)
        return str(dst)
    except MediaError:
        part.unlink(missing_ok=True)
        raise
    except httpx.TimeoutException as exc:
        part.unlink(missing_ok=True)
        raise MediaError("network", "上游连接超时，请稍后重试") from exc
    except httpx.HTTPError as exc:
        part.unlink(missing_ok=True)
        raise MediaError("network", "上游连接中断，请稍后重试") from exc
    except BaseException:
        part.unlink(missing_ok=True)
        raise


async def concurrent_hls_prefetch_ts(
    m3u8_url: str,
    headers: dict[str, str],
    dest_dir: str,
    *,
    concurrency: int = 8,
    on_segment_progress=None,
) -> str | None:
    """N_m3u8DL-RE style concurrent HLS media segment fetcher for unencrypted media playlists."""
    if not m3u8_url.startswith(("http://", "https://")):
        return None
    validate_public_url(m3u8_url)

    try:
        async with build_safe_async_client(timeout=20.0, event_hooks=scoped_headers(m3u8_url, headers)) as client:
            resp = await client.get(m3u8_url, headers=headers)
            check_expired(resp.status_code)
            if resp.status_code >= 400:
                return None
            base_url = str(resp.url)
            manifest = resp.text
            if not manifest.lstrip().startswith("#EXTM3U"):
                return None

            # Resolve single-level HLS master playlist (#EXT-X-STREAM-INF) when no separate
            # audio rendition is required, selecting the highest bandwidth variant.
            if "#EXT-X-STREAM-INF" in manifest:
                if "#EXT-X-MEDIA:" in manifest and "TYPE=AUDIO" in manifest:
                    return None
                variants: dict[str, int] = {}
                pending_bw: int | None = None
                for raw_line in manifest.splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    if line.startswith("#EXT-X-STREAM-INF:"):
                        m_bw = re.search(r"[:,]\s*BANDWIDTH=(\d{1,12})(?:,|$)", line)
                        pending_bw = int(m_bw.group(1)) if m_bw else 0
                    elif not line.startswith("#") and pending_bw is not None:
                        cand = urljoin(base_url, line)
                        variants[cand] = max(pending_bw, variants.get(cand, 0))
                        pending_bw = None
                if not variants:
                    return None
                # Only retry a restricted variant of the same auto-selected master.
                # Bound the number of requests even for malformed or very large lists.
                ranked = sorted(variants, key=variants.get, reverse=True)
                for child in ranked[:8]:
                    validate_public_url(child)
                    resp = await client.get(child, headers=headers)
                    if resp.status_code in (403, 404, 410):
                        continue
                    if resp.status_code != 200:
                        return None
                    base_url = str(resp.url)
                    manifest = resp.text
                    break
                else:
                    check_expired(resp.status_code)

            # Only concatenate self-contained segments. Byte ranges and timeline
            # changes must be interpreted by the HLS demuxer, not plain GETs.
            if "#EXT-X-ENDLIST" not in manifest or not manifest.lstrip().startswith("#EXTM3U") or any(tag in manifest for tag in (
                "#EXT-X-STREAM-INF", "#EXT-X-KEY", "#EXT-X-BYTERANGE", "BYTERANGE=",
                "#EXT-X-DISCONTINUITY", "#EXT-X-GAP", "#EXT-X-PART", "#EXT-X-SKIP",
            )) or manifest.count("#EXT-X-MAP:") > 1:
                return None

            init_map_url: str | None = None
            seg_urls: list[str] = []
            for raw_line in manifest.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("#EXT-X-MAP:"):
                    m = re.search(r'URI="([^"]+)"', line)
                    if m:
                        u = urljoin(base_url, m.group(1))
                        validate_public_url(u)
                        init_map_url = u
                elif not line.startswith("#"):
                    u = urljoin(base_url, line)
                    validate_public_url(u)
                    seg_urls.append(u)

            if not seg_urls or len(seg_urls) > 350:
                return None

            window = max(1, min(concurrency, 16))
            total = len(seg_urls)
            completed = 0

            async def fetch_segment(u: str, path: Path) -> None:
                nonlocal completed
                same_origin = urlsplit(u)[:2] == urlsplit(m3u8_url)[:2]
                safe_headers = {k: v for k, v in headers.items()
                                if same_origin or k.lower() in PUBLIC_HEADERS}
                for attempt in range(3):
                    delay = 0.2 * (2 ** attempt)
                    try:
                        async with client.stream("GET", u, headers=safe_headers) as r:
                            check_expired(r.status_code)
                            if r.status_code in (408, 429) or r.status_code >= 500:
                                retry = r.headers.get("retry-after", "")
                                if retry.isdigit():
                                    delay = max(delay, min(60, int(retry)))
                                raise httpx.ReadError("Temporary segment failure")
                            if (r.status_code != 200 or
                                    r.headers.get("content-type", "").startswith(("text/", "application/json"))):
                                raise ValueError("Invalid media segment")
                            with path.open("wb") as fp:
                                async for data in r.aiter_bytes(65536):
                                    fp.write(data)
                            if path.stat().st_size == 0:
                                raise httpx.ReadError("Empty segment")
                        if path.name != "init":
                            completed += 1
                            if on_segment_progress:
                                on_segment_progress(completed, total)
                        return
                    except httpx.TransportError:
                        if attempt == 2:
                            raise
                        await asyncio.sleep(delay)

            # Keep only one bounded window of segment files. Write in playlist
            # order regardless of response order, and publish only a full file.
            with tempfile.TemporaryDirectory(dir=dest_dir) as scratch:
                tmp = Path(scratch)
                with (tmp / "joined").open("wb") as joined:
                    if init_map_url:
                        await fetch_segment(init_map_url, tmp / "init")
                        with (tmp / "init").open("rb") as src:
                            shutil.copyfileobj(src, joined)
                    for offset in range(0, total, window):
                        batch = seg_urls[offset:offset + window]
                        paths = [tmp / str(offset + n) for n in range(len(batch))]
                        tasks = [asyncio.create_task(fetch_segment(u, path)) for u, path in zip(batch, paths)]
                        try:
                            await asyncio.gather(*tasks)
                        finally:
                            for task in tasks:
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
                        for path in paths:
                            with path.open("rb") as src:
                                shutil.copyfileobj(src, joined)
                            path.unlink()
                out = Path(dest_dir) / "joined_segments.ts"
                (tmp / "joined").replace(out)
                return str(out)
    except MediaError:
        raise
    except (ValueError, OSError, httpx.HTTPError):
        return None

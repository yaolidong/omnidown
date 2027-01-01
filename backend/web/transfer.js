/* Recoverable browser transfers. Temporary media is stored separately from history. */
(() => {
  "use strict";

  const id = () => [...crypto.getRandomValues(new Uint8Array(16))]
    .map(n => n.toString(16).padStart(2, "0")).join("");
  const error = (message, status = 0) => Object.assign(new Error(message), {status});
  const abort = signal => { if (signal.aborted) throw new DOMException("Aborted", "AbortError"); };
  const wait = (ms, signal) => new Promise((resolve, reject) => {
    abort(signal);
    const cancel = () => { clearTimeout(timer); reject(new DOMException("Aborted", "AbortError")); };
    const timer = setTimeout(() => { signal.removeEventListener("abort", cancel); resolve(); }, ms);
    signal.addEventListener("abort", cancel, {once: true});
  });

  let database;
  function openCache() {
    return database ||= new Promise((resolve, reject) => {
      const req = indexedDB.open("omnidown-parts", 1);
      req.onupgradeneeded = () => req.result.createObjectStore("parts");
      req.onsuccess = () => resolve(req.result);
      req.onerror = req.onblocked = () => reject(new Error("浏览器缓存不可用"));
    });
  }

  async function cache(key, operation, value) {
    if (!key) return [];
    const db = await openCache();
    return new Promise((resolve, reject) => {
      const tx = db.transaction("parts", operation === "read" ? "readonly" : "readwrite");
      const parts = tx.objectStore("parts");
      const range = IDBKeyRange.bound([key, 0], [key, Number.MAX_SAFE_INTEGER]);
      let req;
      if (operation === "read") req = parts.getAll(range);
      if (operation === "delete") parts.delete(range);
      if (operation === "write") parts.put(value, [key, value.offset]);
      tx.oncomplete = () => resolve(req?.result || []);
      tx.onerror = tx.onabort = () => reject(tx.error);
    });
  }

  function discard(item) {
    cache(item._cacheKey, "delete").catch(() => {});
    item._cacheKey = null;
    item._validator = null;
    item._chunks = [];
    item._receivedBytes = item._totalBytes = 0;
  }

  const strongTag = value => typeof value === "string" && /^"[!#-~\x80-\xff]*"$/.test(value);

  async function digest(data) {
    const hash = await crypto.subtle.digest("SHA-256", await data.arrayBuffer());
    return Array.from(new Uint8Array(hash), n => n.toString(16).padStart(2, "0")).join("");
  }

  async function restore(item) {
    if (item._chunks?.length && item._validator) return;
    const rows = await cache(item._cacheKey, "read").catch(() => []);
    item._chunks = [];
    item._receivedBytes = 0;
    for (const part of rows) {
      if (!strongTag(part.validator) || part.offset !== item._receivedBytes ||
          !(part.data instanceof Blob) || !part.data.size || !Number.isSafeInteger(part.total) ||
          part.offset + part.data.size >= part.total ||
          (item._validator && item._validator !== part.validator) ||
          (part.offset && item._totalBytes !== part.total) || !crypto.subtle ||
          !part.sha256 || part.sha256 !== await digest(part.data).catch(() => null)) {
        discard(item);
        break;
      }
      item._validator = part.validator;
      item._totalBytes = part.total;
      item._chunks.push(part.data);
      item._receivedBytes += part.data.size;
    }
  }

  function inspect(resp, item) {
    const type = (resp.headers.get("content-type") || "application/octet-stream").toLowerCase();
    if (/^(text\/html|application\/(json|xhtml\+xml))/.test(type)) {
      throw error("服务返回网页或错误信息，请检查访问权限");
    }
    const tag = resp.headers.get("etag");
    const validator = strongTag(tag) ? tag : null;
    const length = Number(resp.headers.get("content-length") || 0);
    let total = length;
    if (resp.status === 206) {
      const match = /^bytes (\d+)-(\d+)\/(\d+)$/.exec(resp.headers.get("content-range") || "");
      const [start, end, size] = match ? match.slice(1).map(Number) : [];
      if (!match || start !== item._receivedBytes || end !== size - 1 || end < start ||
          (length && length !== end - start + 1) ||
          (start && (!validator || validator !== item._validator || size !== item._totalBytes))) {
        throw error("续传位置或资源已变化", 416);
      }
      total = size;
    } else if (resp.status === 200) {
      if (item._receivedBytes) discard(item);
    } else {
      throw error("媒体响应无效");
    }
    return {type, validator, total};
  }

  const statusMessage = {
    401: "访问密钥无效，请更新设置",
    403: "链接失效或访问受限，请确认页面可以播放",
    404: "找不到媒体，请重新解析",
    410: "媒体地址已过期，请重新解析",
    416: "资源已改变，无法续传",
    429: "请求过于频繁，请稍后重试",
    502: "上游返回异常，请检查网络和访问权限",
    503: "服务暂时不可用，请稍后重试",
  };

  function clipCount(item) {
    const count = item.raw_metadata?.clip_count;
    return Number.isSafeInteger(count) && count > 0 ? count : 0;
  }

  function retainClipCount(fresh, previous) {
    const count = clipCount(previous);
    if (count > clipCount(fresh)) fresh.raw_metadata = {...fresh.raw_metadata, clip_count: count};
  }

  function variantOffset(item) {
    return item.media_kind === 'gallery' && item.zip_download_url && item.gallery?.length ? 1 : 0;
  }

  // The current picker can change after a file was handed to the browser.
  function targetVariant(item, url) {
    const index = item._dlOpts?.choiceIndex ?? item._selectedChoiceIdx;
    const selected = item.variants?.[index - variantOffset(item)];
    if (selected && selected.download_url === url) return selected;
    return item.variants?.find(v => v.download_url === url);
  }

  function remap(item, fresh) {
    const prev = item._dlTargetUrl;
    const variant = targetVariant(item, prev);
    let replacement;
    const link = ["zip_download_url", "audio_extract_url", "gif_convert_url"].find(k => item[k] === prev);
    let url = fresh[link];
    if (variant) {
      const matches = (fresh.variants || []).filter(v => v.format === variant.format &&
        v.quality === variant.quality && Boolean(v.is_audio_only) === Boolean(variant.is_audio_only) &&
        ["vcodec", "width", "height", "audio_id"].every(k => (v[k] ?? null) === (variant[k] ?? null)));
      const candidates = matches.filter(v => variant.member_id ? v.member_id === variant.member_id :
        variant.id && v.id === variant.id);
      const exact = candidates.filter(v => v.id === variant.id);
      const selected = exact.length ? exact : candidates;
      replacement = selected.length === 1 ? selected[0] : null;
      url = replacement?.download_url;
    }
    for (const sub of item.subtitles || []) {
      if (sub.download_url === prev) url = fresh.subtitles?.find(t => t.lang === sub.lang)?.download_url;
    }
    for (const image of item.gallery || []) {
      for (const prop of ["live_video_url", "download_url"]) {
        if (image[prop] !== prev) continue;
        const matches = fresh.gallery?.filter(g => image.member_id && g.member_id === image.member_id);
        url = matches?.length === 1 && matches[0][prop];
      }
    }
    if (!url || fresh.platform !== item.platform || fresh.media_kind !== item.media_kind) {
      throw error("原选规格已不可用，请重新选择画质或音轨");
    }
    if (url === prev) throw error("链接仍不可用，请检查访问权限");
    const previousMembers = new Set(item.variants?.map(v => v.member_id).filter(Boolean));
    if ([...previousMembers].some(id => !fresh.variants?.some(v => v.member_id === id)) ||
        (item.gallery?.length || 0) !== (fresh.gallery?.length || 0) ||
        item.gallery?.some(g => !g.member_id || !fresh.gallery?.some(next =>
          next.member_id === g.member_id && Boolean(next.live_video_url) === Boolean(g.live_video_url)))) {
      throw error("作品成员已变化，请重新选择");
    }
    const job = item._dlOpts.jobPayload;
    if (job) {
      const token = new URL(url, location.origin).searchParams.get("token");
      if (!token) throw error("未找到可用的处理地址");
      if (job.subtitle_token) {
        const old = item.subtitles?.find(t => t.token === job.subtitle_token);
        const sub = old && fresh.subtitles?.find(t => t.lang === old.lang && t.token);
        if (!sub) throw error("所选字幕已失效，请重新选择");
        job.subtitle_token = sub.token;
      }
      job.token = token;
      item._dlJobSig = JSON.stringify(job);
    }
    retainClipCount(fresh, item);
    Object.assign(item, fresh, {task_id: item.task_id, _dlTargetUrl: url, _jobId: null, _requestId: null});
    if (replacement) {
      const next = item.variants.indexOf(replacement) + variantOffset(item);
      item._selectedChoiceIdx = next;
      item._dlOpts.choiceIndex = next;
    }
    discard(item);
  }

  function engine({api, save, update, render, filenameUrl, handoff, saveBlob, size, threshold}) {
    async function request(url, options) {
      const resp = await api(url, options);
      if (!resp.ok) {
        const status = resp.status === 502 && resp.headers.get("X-OmniDown-Error") === "expired" ? 410 : resp.status;
        const e = error(statusMessage[status] || `HTTP ${status}`, status);
        e.retryAfter = Math.min(120000, Number(resp.headers.get("retry-after")) * 1000 || 0);
        await resp.body?.cancel();
        throw e;
      }
      return resp;
    }

    async function transcode(item, payload, signal) {
      let delay = 0;
      if (!item._jobId) {
        item._requestId ||= id();
        save(item);
        const response = await request("/api/v1/jobs", {
          method: "POST", signal, headers: {"Content-Type": "application/json"},
          body: JSON.stringify({...payload, request_id: item._requestId}),
        });
        item._jobId = (await response.json()).job_id;
        if (!item._jobId) throw error("服务未返回任务编号");
        save(item);
      }
      let attempts = 0;
      for (;;) {
        await wait(delay, signal);
        let resp;
        try {
          resp = await request(`/api/v1/jobs/${encodeURIComponent(item._jobId)}`, {signal});
        } catch (e) {
          if (e.status === 429 && attempts++ < 6) {
            delay = e.retryAfter || 5000;
            continue;
          }
          if (e.status === 404) {
            item._requestId = item._jobId = null;
            throw error("处理记录已过期", 409);
          }
          throw e;
        }
        const st = await resp.json();
        if (["failed", "cancelled", "interrupted"].includes(st.status)) {
          item._requestId = item._jobId = null;
          const code = st.status === "interrupted" ? 409 : st.error_code === "expired" ? 410 : 0;
          throw error(st.error || "任务已中断，可重试", code);
        }
        if (st.status === "completed" && st.download_url) return st.download_url;
        item._progress = {active: true, pct: st.progress_pct || 1,
          label: `${st.stage || "转码中"} · ${st.progress_pct || 0}%`};
        update(item);
        delay = 1500;
      }
    }

    function payloadFor(item) {
      const opts = item._dlOpts;
      if (opts.jobPayload) return opts.jobPayload;
      const u = new URL(item._dlTargetUrl, location.origin);
      const token = u.searchParams.get("token");
      if (!token) return null;
      let mode;
      if (u.pathname.endsWith("/audio")) mode = u.searchParams.get("format") || "mp3";
      if (u.pathname.endsWith("/gif")) mode = "gif";
      if (opts.forceH264 && opts.isVideo && u.pathname.endsWith("/stream")) mode = "h264_mp4";
      return mode ? {token, mode, filename: item._dlFilename, use_aria2: true} : null;
    }

    async function transfer(item, signal) {
      const filename = item._dlFilename;
      const opts = item._dlOpts;
      const payload = payloadFor(item);
      const url = payload ? await transcode(item, payload, signal) :
        filenameUrl(item._dlTargetUrl, filename, opts.isVideo, opts.forceH264);
      abort(signal);
      if (!payload && opts.filesize > threshold() && !item._receivedBytes) {
        return handoff(url, filename, signal);
      }

      if (!strongTag(item._validator) && item._receivedBytes) discard(item);
      const start = item._receivedBytes || 0;
      const headers = start ? {Range: `bytes=${start}-`, "If-Range": item._validator} : {};
      const response = await request(url, {headers, signal});
      let meta;
      try {
        meta = inspect(response, item);
      } catch (e) {
        await response.body?.cancel();
        throw e;
      }
      const {total, validator, type} = meta;
      if (total > threshold() && !item._receivedBytes) {
        await response.body?.cancel();
        return handoff(url, filename, signal);
      }
      if (!response.body) throw error("下载内容为空");
      item._totalBytes = total;
      item._validator = validator;
      item._chunks ||= [];
      item._cacheKey ||= id();
      save(item);
      const reader = response.body.getReader();
      const since = performance.now();
      let received = 0;
      let offset = item._receivedBytes || 0;
      let buffered = [];
      let lastSave = since;
      const checkpoint = async () => {
        if (!buffered.length || !validator || !total) return;
        const data = new Blob(buffered);
        buffered = [];
        try {
          const sha256 = await digest(data);
          await cache(item._cacheKey, "write", {data, offset, validator, total, sha256});
          offset += data.size;
          save(item);
        } catch (_) {
          // The current download remains usable without persistent storage.
          item._cacheUnavailable = true;
        }
      };
      try {
        while (true) {
          const {done, value} = await reader.read();
          if (done) break;
          abort(signal);
          received += value.byteLength;
          item._receivedBytes = (item._receivedBytes || 0) + value.byteLength;
          if (item._receivedBytes > threshold()) {
            await reader.cancel();
            discard(item);
            return handoff(url, filename, signal);
          }
          item._chunks.push(value);
          if (validator && total && crypto.subtle && !item._cacheUnavailable) buffered.push(value);
          const elapsed = Math.max((performance.now() - since) / 1000, 0.1);
          const pct = total ? Math.min(99, Math.floor(item._receivedBytes / total * 100)) : 0;
          item._progress = {active: true, pct,
            label: `${size(item._receivedBytes)}${total ? " / " + size(total) : ""} · ${size(received / elapsed)}/s`};
          update(item);
          if (item._receivedBytes - offset >= 2 ** 20 || performance.now() - lastSave > 1500) {
            await checkpoint();
            lastSave = performance.now();
          }
        }
      } catch (e) {
        if (signal.reason !== "CANCEL") await checkpoint();
        throw e;
      } finally {
        reader.releaseLock();
      }
      abort(signal);
      const blob = new Blob(item._chunks, {type});
      if (!blob.size || (total && blob.size !== total)) {
        await checkpoint();
        throw error("文件长度不匹配，请重试", 502);
      }
      saveBlob(blob, filename);
    }

    async function refresh(item, signal) {
      item._progress.label = "正在重新解析原链接…";
      update(item);
      const resp = await request("/api/v1/extract", {
        method: "POST", signal, headers: {"Content-Type": "application/json"},
        body: JSON.stringify({text: item.source_url, quality_preset: "manual", force_h264: false}),
      });
      const {items = []} = await resp.json();
      abort(signal);
      if (items.length !== 1) throw error("重新解析失败，请检查原链接与登录状态");
      remap(item, items[0]);
      item._refreshRequested = false;
      save(item);
      render();
    }

    async function run(item, signal) {
      let refreshed = Boolean(item._refreshRequested);
      if (refreshed) await refresh(item, signal);
      else await restore(item);
      let restarted = false;
      let retries = 0;
      while (true) {
        abort(signal);
        try {
          item._nativeHandoff = Boolean(await transfer(item, signal));
          abort(signal);
          discard(item);
          return;
        } catch (e) {
          abort(signal);
          if (e.status === 416 && !restarted) {
            discard(item);
            restarted = true;
            continue;
          }
          if (e.status === 409 && !restarted) {
            item._jobId = item._requestId = null;
            discard(item);
            restarted = true;
            continue;
          }
          if ([403, 404, 410].includes(e.status) && !refreshed && item.source_url) {
            refreshed = true;
            await refresh(item, signal);
            continue;
          }
          if (retries < 2 && (e instanceof TypeError || e.name === "TimeoutError" ||
              [408, 429, 500, 502, 503, 504].includes(e.status))) {
            const delay = e.retryAfter || 700 * 2 ** retries;
            retries++;
            item._progress.label = `连接中断，准备重试（${retries}/2）`;
            update(item);
            await wait(delay, signal);
            continue;
          }
          throw e;
        }
      }
    }
    return {run, discard};
  }
  window.OmniTransfer = {engine, clipCount, retainClipCount, targetVariant};
})();

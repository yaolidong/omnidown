/* OmniDown v2.0 Web / PWA Client */
(() => {
  "use strict";

  const STORAGE_KEY = "omnidown_queue_v2";
  const PREFS_KEY = "omnidown_prefs_v2";
  const SAMPLE_SHARE_TEXT =
    "https://x.com/CTVJLaidlaw/status/1600649710662213632";

  const state = {
    items: [],
    filter: "all",
    preset: "best",
    autoDownload: false,
    forceH264: false,
    namingTemplate: "{author}_{title}",
    maxConcurrency: 2,
    largeFileMb: 80,
    theme: "dark",
    deferredInstallPrompt: null,
    dragDepth: 0,
    busyCount: 0,
    playlistEntries: [],
  };

  // Runtime active/queued download tasks keyed by task_id
  const dlControllers = new Map();
  const dlWaitQueue = [];
  let activeDownloadsCount = 0;

  const $ = (id) => document.getElementById(id);
  const urlInput = $("url-input");
  const extractForm = $("extract-form");
  const btnExtract = $("btn-extract");
  const btnExtractLabel = $("btn-extract-label");
  const btnClearInput = $("btn-clear-input");
  const btnDownloadAll = $("btn-download-all");
  const queueList = $("queue-list");
  const queueEmpty = $("queue-empty");
  const queueCountBadge = $("queue-count-badge");
  const dropOverlay = $("drop-overlay");
  const engineStatus = $("engine-status");
  const toastStack = $("toast-stack");

  function loadPrefs() {
    try {
      const raw = localStorage.getItem(PREFS_KEY);
      if (!raw) return;
      const p = JSON.parse(raw);
      if (p.theme === "light" || p.theme === "dark") state.theme = p.theme;
      if (["best", "audio", "manual"].includes(p.preset)) state.preset = p.preset;
      state.autoDownload = Boolean(p.autoDownload);
      state.forceH264 = Boolean(p.forceH264);
      if (p.namingTemplate && typeof p.namingTemplate === "string") {
        state.namingTemplate = p.namingTemplate;
      }
      if ([1, 2, 3, 5].includes(Number(p.maxConcurrency))) {
        state.maxConcurrency = Number(p.maxConcurrency);
      }
      if ([40, 80, 200].includes(Number(p.largeFileMb))) {
        state.largeFileMb = Number(p.largeFileMb);
      }
    } catch (_) {}
  }

  function savePrefs() {
    try {
      localStorage.setItem(
        PREFS_KEY,
        JSON.stringify({
          theme: state.theme,
          preset: state.preset,
          autoDownload: state.autoDownload,
          forceH264: state.forceH264,
          namingTemplate: state.namingTemplate,
          maxConcurrency: state.maxConcurrency,
          largeFileMb: state.largeFileMb,
        })
      );
    } catch (_) {}
  }

  function loadQueue() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY) || localStorage.getItem("omnidown_queue_v1");
      if (!raw) return;
      const list = JSON.parse(raw);
      if (Array.isArray(list)) {
        state.items = list
          .filter((it) => it && !it._skeleton)
          .map((it) => {
            // Reset transient in-flight states on reload
            if (it._progress && it._progress.active) {
              it._progress = null;
            }
            return it;
          });
      }
    } catch (_) {}
  }

  function saveQueue() {
    try {
      const persist = state.items
        .filter((it) => !it._skeleton)
        .slice(0, 80)
        .map((it) => {
          const copy = { ...it };
          delete copy._chunks;
          return copy;
        });
      localStorage.setItem(STORAGE_KEY, JSON.stringify(persist));
    } catch (_) {}
  }

  function toast(message, kind = "info") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = message;
    toastStack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s ease";
      setTimeout(() => el.remove(), 220);
    }, 3400);
  }

  function applyTheme(theme) {
    state.theme = theme;
    document.documentElement.setAttribute("data-theme", theme);
    $("theme-icon-sun").hidden = theme === "light";
    $("theme-icon-moon").hidden = theme === "dark";
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", theme === "dark" ? "#131518" : "#f5f4f0");
    savePrefs();
  }

  function applyPresetUI() {
    document.querySelectorAll('.preset-bar .seg-btn').forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.preset === state.preset);
    });
    $("toggle-auto-download").checked = state.autoDownload;
    $("toggle-h264").checked = state.forceH264;
  }

  function formatDuration(sec) {
    if (!sec || Number.isNaN(Number(sec))) return "";
    const s = Math.floor(Number(sec));
    const m = Math.floor(s / 60);
    const rem = s % 60;
    const h = Math.floor(m / 60);
    if (h > 0) return `${h}:${String(m % 60).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
    return `${m}:${String(rem).padStart(2, "0")}`;
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "";
    const units = ["B", "KB", "MB", "GB"];
    let val = bytes;
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function sanitizeSegment(s, maxLen = 60) {
    return String(s || "")
      .replace(/[\\/:*?"<>|\r\n\t]+/g, "_")
      .trim()
      .slice(0, maxLen) || "omnidown";
  }

  function formatFilename(item, suffix = ".mp4", quality = "HD") {
    const tpl = (state.namingTemplate || "{author}_{title}").trim() || "{author}_{title}";
    const today = new Date().toISOString().slice(0, 10);
    const rendered = tpl
      .replace(/\{platform\}/g, sanitizeSegment(item.platform_label || item.platform, 20))
      .replace(/\{author\}/g, sanitizeSegment(item.author || "Author", 28))
      .replace(/\{title\}/g, sanitizeSegment(item.title || "Media", 52))
      .replace(/\{quality\}/g, sanitizeSegment(quality || "HD", 16))
      .replace(/\{date\}/g, today);
    const cleanBase = sanitizeSegment(rendered, 92);
    return `${cleanBase}${suffix}`;
  }

  function decorateStreamUrl(rawUrl, filename, isVideo = true) {
    const u = new URL(rawUrl, window.location.origin);
    if (filename) u.searchParams.set("filename", filename);
    if (isVideo && state.forceH264 && u.pathname.endsWith("/stream")) {
      u.searchParams.set("h264", "true");
    }
    return u.pathname + u.search;
  }

  function extractTokenFromUrl(rawUrl) {
    try {
      const u = new URL(rawUrl, window.location.origin);
      return u.searchParams.get("token");
    } catch (_) {
      return null;
    }
  }

  function pickDefaultDownload(item) {
    if (state.preset === "audio") {
      if (item.audio_extract_url) {
        const name = formatFilename(item, ".mp3", "MP3");
        return { url: item.audio_extract_url, name, isVideo: false, mode: "mp3" };
      }
      const audioVar = (item.variants || []).find((v) => v.is_audio_only);
      if (audioVar) {
        const name = formatFilename(item, `.${audioVar.format}`, audioVar.quality);
        return { url: audioVar.download_url, name, isVideo: false };
      }
    }
    if (item.media_kind === "gallery" && item.zip_download_url) {
      const name = formatFilename(item, "_gallery.zip", "ZIP");
      return { url: item.zip_download_url, name, isVideo: false };
    }
    if (item.variants && item.variants.length > 0) {
      const vid = item.variants.find((v) => !v.is_audio_only) || item.variants[0];
      const name = formatFilename(item, `.${vid.format || "mp4"}`, vid.quality);
      return { url: vid.download_url, name, isVideo: !vid.is_audio_only, filesize: vid.filesize };
    }
    if (item.zip_download_url) {
      const name = formatFilename(item, "_gallery.zip", "ZIP");
      return { url: item.zip_download_url, name, isVideo: false };
    }
    return null;
  }

  function exportMetadataJson(item) {
    const payload = {
      platform: item.platform,
      title: item.title,
      author: item.author,
      author_handle: item.author_handle,
      source_url: item.source_url,
      resolved_url: item.resolved_url,
      duration_seconds: item.duration_seconds,
      media_kind: item.media_kind,
      subtitles: item.subtitles,
      extractor_engine: item.extractor_engine,
      created_at: item.created_at,
      raw_metadata: item.raw_metadata,
    };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    saveBlob(blob, formatFilename(item, ".json", "meta"));
    toast("已导出元数据 JSON", "success");
  }

  // Concurrency Queue Scheduler + Pause / Resume / Cancel + Large File Direct Offload
  function enqueueDownload(item, rawUrl, filename, opts = {}) {
    if (item._progress && item._progress.active && !item._progress.paused) {
      toast("该任务正在下载中", "info");
      return;
    }

    // Reset partial buffer if URL changed
    if (item._dlTargetUrl !== rawUrl) {
      item._chunks = [];
      item._receivedBytes = 0;
      item._totalBytes = 0;
      item._dlTargetUrl = rawUrl;
      item._dlFilename = filename;
      item._dlOpts = opts;
    }

    if (activeDownloadsCount >= state.maxConcurrency) {
      item._progress = {
        active: true,
        queued: true,
        paused: false,
        pct: item._totalBytes ? Math.round(((item._receivedBytes || 0) / item._totalBytes) * 100) : 0,
        label: `排队等待中（并发上限 ${state.maxConcurrency}）…`,
      };
      if (!dlWaitQueue.some((q) => q.item.task_id === item.task_id)) {
        dlWaitQueue.push({ item, rawUrl, filename, opts });
      }
      renderQueue();
      return;
    }

    startDownloadWorker(item, rawUrl, filename, opts);
  }

  function pumpWaitQueue() {
    while (activeDownloadsCount < state.maxConcurrency && dlWaitQueue.length > 0) {
      const next = dlWaitQueue.shift();
      if (next && next.item && next.item._progress && next.item._progress.queued) {
        startDownloadWorker(next.item, next.rawUrl, next.filename, next.opts);
      }
    }
  }

  async function runAsyncFfmpegJob(item, token, mode, filename, controller) {
    item._progress = { active: true, paused: false, pct: 5, label: "提交服务端转码/封装队列…" };
    renderQueue();
    const createResp = await fetch("/api/v1/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token, mode, filename }),
      signal: controller.signal,
    });
    const job = await createResp.json();
    if (!createResp.ok) throw new Error(job.detail || "创建转码任务失败");

    while (true) {
      if (controller.signal.aborted) throw new DOMException("Aborted", "AbortError");
      await new Promise((r) => setTimeout(r, 700));
      const stResp = await fetch(`/api/v1/jobs/${job.job_id}`, { signal: controller.signal });
      const st = await stResp.json();
      if (!stResp.ok) throw new Error(st.detail || "查询进度失败");
      if (st.status === "failed") throw new Error(st.error || "FFmpeg 处理失败");
      item._progress = {
        active: true,
        paused: false,
        pct: st.progress_pct || 15,
        label: `${st.stage || "处理中…"} (${st.progress_pct || 0}%)`,
      };
      updateProgressDOM(item);
      if (st.status === "completed" && st.download_url) {
        return st.download_url;
      }
    }
  }

  async function startDownloadWorker(item, rawUrl, filename, opts = {}) {
    activeDownloadsCount += 1;
    const controller = new AbortController();
    dlControllers.set(item.task_id, controller);

    const isVideo = opts.isVideo !== false;
    let fetchUrl = decorateStreamUrl(rawUrl, filename, isVideo);
    const thresholdBytes = state.largeFileMb * 1024 * 1024;

    // Fast path: if known filesize exceeds RAM threshold, offload directly to browser native stream download!
    if (opts.filesize && opts.filesize > thresholdBytes && !(state.forceH264 && isVideo)) {
      activeDownloadsCount = Math.max(0, activeDownloadsCount - 1);
      dlControllers.delete(item.task_id);
      directBrowserDownload(fetchUrl, filename);
      item._completed = true;
      item._progress = {
        active: false,
        pct: 100,
        label: `大文件 (${formatBytes(opts.filesize)}) 已交由浏览器原生流式落盘`,
      };
      saveQueue();
      renderQueue();
      pumpWaitQueue();
      return;
    }

    try {
      // Use Async FFmpeg Job API with real-time % progress when extracting MP3 or Force H.264!
      const tok = extractTokenFromUrl(rawUrl);
      if (tok && (rawUrl.includes("/api/v1/audio") || (state.forceH264 && isVideo && rawUrl.includes("/api/v1/stream")))) {
        const mode = rawUrl.includes("/api/v1/audio") ? "mp3" : "h264_mp4";
        fetchUrl = await runAsyncFfmpegJob(item, tok, mode, filename, controller);
      }

      const startByte = item._receivedBytes || 0;
      const reqHeaders = {};
      if (startByte > 0) {
        reqHeaders["Range"] = `bytes=${startByte}-`;
      }

      item._progress = {
        active: true,
        paused: false,
        pct: item._totalBytes ? Math.round((startByte / item._totalBytes) * 100) : 5,
        label: startByte > 0 ? `断点续传中 (${formatBytes(startByte)})…` : "连接流媒体…",
      };
      renderQueue();

      const resp = await fetch(fetchUrl, { headers: reqHeaders, signal: controller.signal });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);

      // If server did not honor Range (returned 200 instead of 206), reset partial chunks cleanly
      if (startByte > 0 && resp.status === 200) {
        item._chunks = [];
        item._receivedBytes = 0;
      }

      const contentLen = Number(resp.headers.get("content-length") || 0);
      const total = resp.status === 206
        ? (item._receivedBytes || 0) + contentLen
        : contentLen;
      if (total > 0) item._totalBytes = total;

      // Memory guard: if Content-Length exceeds RAM threshold, abort fetch and hand off to browser native stream!
      if (total > thresholdBytes && (item._receivedBytes || 0) === 0) {
        controller.abort("LARGE_FILE_OFFLOAD");
        directBrowserDownload(fetchUrl, filename);
        item._completed = true;
        item._progress = {
          active: false,
          pct: 100,
          label: `大文件 (${formatBytes(total)}) 已自动切换浏览器流式直下`,
        };
        saveQueue();
        renderQueue();
        return;
      }

      if (!item._chunks) item._chunks = [];
      if (!resp.body) {
        const blob = await resp.blob();
        saveBlob(blob, filename);
      } else {
        const reader = resp.body.getReader();
        const startTs = performance.now();
        let sessionBytes = 0;
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          item._chunks.push(value);
          item._receivedBytes = (item._receivedBytes || 0) + value.byteLength;
          sessionBytes += value.byteLength;

          const elapsed = Math.max((performance.now() - startTs) / 1000, 0.1);
          const speed = sessionBytes / elapsed;
          const pct = item._totalBytes > 0
            ? Math.min(100, Math.round((item._receivedBytes / item._totalBytes) * 100))
            : 40;
          item._progress = {
            active: true,
            paused: false,
            pct,
            label: item._totalBytes
              ? `${pct}% · ${formatBytes(item._receivedBytes)} / ${formatBytes(item._totalBytes)} · ${formatBytes(speed)}/s`
              : `已接收 ${formatBytes(item._receivedBytes)} · ${formatBytes(speed)}/s`,
          };
          updateProgressDOM(item);
        }
        const contentType = resp.headers.get("content-type") || "application/octet-stream";
        const blob = new Blob(item._chunks, { type: contentType });
        saveBlob(blob, filename);
      }

      item._chunks = [];
      item._receivedBytes = 0;
      item._completed = true;
      item._progress = { active: false, pct: 100, label: `下载完成 · ${filename}` };
      saveQueue();
      renderQueue();
      toast(`已完成下载：${filename}`, "success");
    } catch (err) {
      if (controller.signal.aborted) {
        const reason = controller.signal.reason;
        if (reason === "PAUSE") {
          const pct = item._totalBytes
            ? Math.round(((item._receivedBytes || 0) / item._totalBytes) * 100)
            : 0;
          item._progress = {
            active: true,
            paused: true,
            pct,
            label: `已暂停 · 已缓存 ${formatBytes(item._receivedBytes || 0)}`,
          };
          renderQueue();
          return;
        }
        if (reason === "CANCEL") {
          item._chunks = [];
          item._receivedBytes = 0;
          item._progress = null;
          renderQueue();
          toast("已取消下载", "info");
          return;
        }
        if (reason === "LARGE_FILE_OFFLOAD") {
          return;
        }
      }
      item._chunks = [];
      item._receivedBytes = 0;
      item._progress = null;
      renderQueue();
      directBrowserDownload(fetchUrl, filename);
      toast(`已交由浏览器直接下载（${err.message}）`, "info");
    } finally {
      dlControllers.delete(item.task_id);
      activeDownloadsCount = Math.max(0, activeDownloadsCount - 1);
      pumpWaitQueue();
    }
  }

  function pauseDownload(item) {
    // If queued, remove from wait queue
    const qIdx = dlWaitQueue.findIndex((q) => q.item.task_id === item.task_id);
    if (qIdx >= 0) {
      dlWaitQueue.splice(qIdx, 1);
      item._progress = { active: true, paused: true, pct: 0, label: "已暂停排队" };
      renderQueue();
      return;
    }
    const ctrl = dlControllers.get(item.task_id);
    if (ctrl) ctrl.abort("PAUSE");
  }

  function resumeDownload(item) {
    if (!item._dlTargetUrl) return;
    enqueueDownload(item, item._dlTargetUrl, item._dlFilename || formatFilename(item), item._dlOpts || {});
  }

  function cancelDownload(item) {
    const qIdx = dlWaitQueue.findIndex((q) => q.item.task_id === item.task_id);
    if (qIdx >= 0) dlWaitQueue.splice(qIdx, 1);
    const ctrl = dlControllers.get(item.task_id);
    if (ctrl) {
      ctrl.abort("CANCEL");
    } else {
      item._chunks = [];
      item._receivedBytes = 0;
      item._progress = null;
      renderQueue();
    }
  }

  function directBrowserDownload(url, filename) {
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function saveBlob(blob, filename) {
    const objectUrl = URL.createObjectURL(blob);
    directBrowserDownload(objectUrl, filename);
    setTimeout(() => URL.revokeObjectURL(objectUrl), 15000);
  }

  function updateProgressDOM(item) {
    const card = queueList.querySelector(`[data-task-id="${item.task_id}"]`);
    if (!card || !item._progress) return;
    const fill = card.querySelector(".progress-fill");
    const label = card.querySelector(".progress-label-text");
    if (fill) {
      fill.style.width = `${item._progress.pct || 20}%`;
      fill.classList.toggle("done", Boolean(item._completed));
    }
    if (label) label.textContent = item._progress.label;
  }

  async function runExtract(rawText) {
    const text = (rawText || "").trim();
    if (!text) {
      toast("请先粘贴视频链接或分享口令", "error");
      urlInput.focus();
      return;
    }

    const skelId = `skel_${Date.now()}_${Math.random().toString(16).slice(2, 6)}`;
    state.items.unshift({ task_id: skelId, _skeleton: true });
    state.busyCount += 1;
    btnExtract.disabled = true;
    btnExtractLabel.textContent = "解析中…";
    renderQueue();

    try {
      const resp = await fetch("/api/v1/extract", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text,
          quality_preset: state.preset,
          force_h264: state.forceH264,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.detail || `解析失败 (HTTP ${resp.status})`);
      }

      state.items = state.items.filter((x) => x.task_id !== skelId);

      const addedItems = data.items || [];
      const addedErrors = data.errors || [];

      for (const err of addedErrors) {
        state.items.unshift({
          task_id: `err_${Date.now()}_${Math.random().toString(16).slice(2, 6)}`,
          _error: true,
          platform: err.platform || "universal",
          source_url: err.url,
          error: err.error,
          hint: err.hint,
        });
      }

      for (const media of addedItems) {
        state.items.unshift(media);
      }

      saveQueue();
      renderQueue();

      if (addedItems.length > 0) {
        toast(`成功解析 ${addedItems.length} 个任务`, "success");
        urlInput.value = "";
        btnClearInput.hidden = true;
        if (state.autoDownload) {
          for (const media of addedItems) {
            const target = pickDefaultDownload(media);
            if (target) {
              enqueueDownload(media, target.url, target.name, {
                isVideo: target.isVideo,
                filesize: target.filesize,
              });
            }
          }
        }
      } else if (addedErrors.length > 0) {
        toast("常规解析受限，可点击卡片上的「UGE 深度嗅探」或安装浏览器扩展重试", "error");
      }
    } catch (err) {
      state.items = state.items.filter((x) => x.task_id !== skelId);
      state.items.unshift({
        task_id: `err_${Date.now()}`,
        _error: true,
        platform: "universal",
        source_url: text.slice(0, 200),
        error: err.message,
        hint: "请检查链接格式或点击下方「UGE 深度嗅探」尝试捕获网页媒体流。",
      });
      renderQueue();
      toast(err.message, "error");
    } finally {
      state.busyCount = Math.max(0, state.busyCount - 1);
      if (state.busyCount === 0) {
        btnExtract.disabled = false;
        btnExtractLabel.textContent = "立即解析";
      }
    }
  }

  async function runUgeSniff(rawText) {
    const text = (rawText || urlInput.value || "").trim();
    if (!text) {
      toast("请先输入或粘贴需要嗅探的网页链接", "error");
      urlInput.focus();
      return;
    }
    const skelId = `skel_uge_${Date.now()}`;
    state.items.unshift({ task_id: skelId, _skeleton: true });
    renderQueue();
    toast("正在启动 UGE 无头浏览器渲染并嗅探媒体流…", "info");

    try {
      const resp = await fetch("/api/v1/uge/sniff", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: text, wait_ms: 3500 }),
      });
      const media = await resp.json();
      state.items = state.items.filter((x) => x.task_id !== skelId);
      if (!resp.ok) {
        throw new Error(media.detail || `HTTP ${resp.status}`);
      }
      state.items.unshift(media);
      saveQueue();
      renderQueue();
      toast(`UGE 嗅探成功，捕获到 ${(media.variants || []).length} 条媒体流`, "success");
    } catch (err) {
      state.items = state.items.filter((x) => x.task_id !== skelId);
      renderQueue();
      toast(`UGE 嗅探未捕获到流：${err.message}`, "error");
    }
  }

  async function openPlaylistInspector() {
    const text = (urlInput.value || "").trim();
    if (!text) {
      toast("请先粘贴播放列表、B站多P或合集链接", "error");
      urlInput.focus();
      return;
    }
    toast("正在读取播放列表 / 分集目录…", "info");
    try {
      const resp = await fetch("/api/v1/playlist/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: text, limit: 50 }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
      if (!data.entries || data.entries.length === 0) {
        throw new Error("未找到任何分集");
      }
      if (!data.is_playlist && data.entries.length === 1) {
        toast("该链接为单个视频，已直接转入常规解析", "info");
        runExtract(data.entries[0].url);
        return;
      }

      state.playlistEntries = data.entries.map((e) => ({ ...e, selected: true }));
      $("modal-playlist-title").textContent = data.playlist_title || "选择要下载的分集";
      $("modal-playlist-sub").textContent = `共识别 ${data.entries.length} 个分集${data.uploader ? ` · ${data.uploader}` : ""}`;
      renderPlaylistModalEntries();
      $("modal-playlist").hidden = false;
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function renderPlaylistModalEntries() {
    const box = $("playlist-entries");
    const selCount = state.playlistEntries.filter((e) => e.selected).length;
    $("pl-selected-count").textContent = `已选 ${selCount} / ${state.playlistEntries.length} 项`;
    $("btn-pl-confirm").disabled = selCount === 0;
    $("btn-pl-confirm").textContent = `批量加入队列 (${selCount})`;

    box.innerHTML = state.playlistEntries
      .map(
        (e, i) => `
      <label class="playlist-item">
        <input type="checkbox" data-pl-idx="${i}" ${e.selected ? "checked" : ""} />
        <span class="playlist-item-title">${escapeHtml(`${e.index}. ${e.title}`)}</span>
        <span class="playlist-item-dur">${escapeHtml(formatDuration(e.duration_seconds) || "")}</span>
      </label>`
      )
      .join("");

    box.querySelectorAll("[data-pl-idx]").forEach((chk) => {
      chk.addEventListener("change", () => {
        const idx = Number(chk.getAttribute("data-pl-idx"));
        if (state.playlistEntries[idx]) {
          state.playlistEntries[idx].selected = chk.checked;
          renderPlaylistModalEntries();
        }
      });
    });
  }

  function filteredItems() {
    return state.items.filter((item) => {
      if (item._skeleton || item._error) return state.filter === "all";
      if (state.filter === "video") return item.media_kind === "video";
      if (state.filter === "gallery") return item.media_kind === "gallery";
      if (state.filter === "completed") return Boolean(item._completed);
      return true;
    });
  }

  function renderQueue() {
    const validCount = state.items.filter((x) => !x._skeleton && !x._error).length;
    queueCountBadge.textContent = String(validCount);
    btnDownloadAll.disabled = validCount === 0;

    Array.from(queueList.querySelectorAll(".task-card, .skeleton-card")).forEach((el) => el.remove());

    const list = filteredItems();
    queueEmpty.style.display = list.length === 0 ? "block" : "none";

    for (const item of list) {
      if (item._skeleton) {
        const skel = document.createElement("div");
        skel.className = "skeleton-card";
        skel.innerHTML = `
          <div class="skel skel-thumb"></div>
          <div>
            <div class="skel skel-line" style="width: 32%;"></div>
            <div class="skel skel-line" style="width: 84%; height: 18px;"></div>
            <div class="skel skel-line" style="width: 56%;"></div>
          </div>`;
        queueList.appendChild(skel);
        continue;
      }

      const card = document.createElement("article");
      card.dataset.taskId = item.task_id;

      if (item._error) {
        card.className = "task-card is-error";
        card.innerHTML = `
          <div class="task-top-row">
            <span class="plat-badge ${escapeHtml(item.platform)}">解析受限</span>
            <button type="button" class="remove-btn" data-action="remove" aria-label="移除">✕</button>
          </div>
          <p class="error-title">${escapeHtml(item.error)}</p>
          <div class="error-url">${escapeHtml(item.source_url)}</div>
          ${item.hint ? `<p class="error-hint">${escapeHtml(item.hint)}</p>` : ""}
          <div class="error-actions">
            <button type="button" class="variant-btn" data-action="uge-retry">🔍 尝试 UGE 深度嗅探提取</button>
          </div>
        `;
        card.querySelector('[data-action="remove"]').addEventListener("click", () => {
          state.items = state.items.filter((x) => x.task_id !== item.task_id);
          saveQueue();
          renderQueue();
        });
        card.querySelector('[data-action="uge-retry"]').addEventListener("click", () => {
          runUgeSniff(item.source_url);
        });
        queueList.appendChild(card);
        continue;
      }

      card.className = `task-card${item._completed ? " is-done" : ""}`;
      const duration = formatDuration(item.duration_seconds);
      const thumbHtml = item.cover_url
        ? `<img src="${escapeHtml(item.cover_url)}" alt="${escapeHtml(item.title)}" loading="lazy" />`
        : `<svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="2" y="6" width="20" height="12" rx="2"/><polygon points="10 9 15 12 10 15 10 9"/></svg>`;

      const variantButtons = [];
      (item.variants || []).forEach((v, idx) => {
        const isPrimary =
          (state.preset !== "audio" && idx === 0 && !v.is_audio_only) ||
          (state.preset === "audio" && v.is_audio_only);
        const sz = v.filesize ? ` · ${formatBytes(v.filesize)}` : "";
        variantButtons.push(
          `<button type="button" class="variant-btn${isPrimary ? " is-primary" : ""}" data-dl-url="${escapeHtml(v.download_url)}" data-dl-ext=".${escapeHtml(v.format || "mp4")}" data-dl-q="${escapeHtml(v.quality || "HD")}" data-dl-video="${!v.is_audio_only}" data-dl-size="${v.filesize || 0}">↓ ${escapeHtml(v.label)}${escapeHtml(sz)}</button>`
        );
      });

      if (item.audio_extract_url && !(item.variants || []).some((v) => v.format === "mp3")) {
        const isPrimary = state.preset === "audio";
        variantButtons.push(
          `<button type="button" class="variant-btn${isPrimary ? " is-primary" : ""}" data-dl-url="${escapeHtml(item.audio_extract_url)}" data-dl-ext=".mp3" data-dl-q="MP3" data-dl-video="false">♪ 提取 MP3 (含封面)</button>`
        );
      }

      if (item.zip_download_url && (item.gallery || []).length > 0) {
        variantButtons.push(
          `<button type="button" class="variant-btn is-primary" data-dl-url="${escapeHtml(item.zip_download_url)}" data-dl-ext="_gallery.zip" data-dl-q="ZIP" data-dl-video="false">打包 ZIP (${item.gallery.length})</button>`
        );
      }

      (item.subtitles || []).forEach((sub) => {
        variantButtons.push(
          `<button type="button" class="variant-btn is-subtle" data-dl-url="${escapeHtml(sub.download_url)}" data-dl-ext=".${escapeHtml(sub.lang)}.srt" data-dl-q="${escapeHtml(sub.lang)}" data-dl-video="false">CC ${escapeHtml(sub.label)}</button>`
        );
      });

      variantButtons.push(
        `<button type="button" class="variant-btn is-subtle" data-action="meta">导出 JSON</button>`
      );

      let galleryHtml = "";
      if ((item.gallery || []).length > 0) {
        galleryHtml =
          `<div class="gallery-grid">` +
          item.gallery
            .map(
              (g) => `
          <div class="gallery-item">
            <img src="${escapeHtml(g.preview_url)}" alt="图集 ${g.index}" loading="lazy" />
            <div class="gallery-actions">
              ${g.live_video_url ? `<button type="button" class="gallery-chip" data-dl-url="${escapeHtml(g.live_video_url)}" data-dl-ext="_live_${g.index}.mp4" data-dl-q="Live" data-dl-video="true">实况</button>` : ""}
              <button type="button" class="gallery-chip" data-dl-url="${escapeHtml(g.download_url)}" data-dl-ext="_${String(g.index).padStart(2, "0")}.jpg" data-dl-q="IMG${g.index}" data-dl-video="false">保存</button>
            </div>
          </div>`
            )
            .join("") +
          `</div>`;
      }

      const showProgress = item._progress && (item._progress.active || item._completed);
      let ctrlBtnsHtml = "";
      if (item._progress && item._progress.active) {
        if (item._progress.paused) {
          ctrlBtnsHtml = `
            <div class="progress-controls">
              <button type="button" class="mini-ctrl-btn" data-action="resume">继续</button>
              <button type="button" class="mini-ctrl-btn danger" data-action="cancel">取消</button>
            </div>`;
        } else {
          ctrlBtnsHtml = `
            <div class="progress-controls">
              <button type="button" class="mini-ctrl-btn" data-action="pause">暂停</button>
              <button type="button" class="mini-ctrl-btn danger" data-action="cancel">取消</button>
            </div>`;
        }
      }

      const progressHtml = showProgress
        ? `<div class="progress-wrap">
            <div class="progress-meta">
              <span class="progress-label-text">${escapeHtml(item._progress.label || "")}</span>
              ${ctrlBtnsHtml}
            </div>
            <div class="progress-track">
              <div class="progress-fill${item._completed ? " done" : ""}" style="width:${item._completed ? 100 : (item._progress.pct || 20)}%"></div>
            </div>
          </div>`
        : "";

      card.innerHTML = `
        <div class="task-main">
          <div class="thumb-wrap">
            ${thumbHtml}
            ${duration ? `<span class="duration-badge">${escapeHtml(duration)}</span>` : ""}
          </div>
          <div class="task-content">
            <div class="task-top-row">
              <div class="task-badges">
                <span class="plat-badge ${escapeHtml(item.platform)}">${escapeHtml(item.platform_label || item.platform)}</span>
                <span class="engine-tag">${escapeHtml(item.extractor_engine || "")}</span>
                ${item._completed ? `<span class="status-pill">已完成</span>` : ""}
              </div>
              <button type="button" class="remove-btn" data-action="remove" title="移除任务" aria-label="移除任务">✕</button>
            </div>
            <h3 class="task-title">${escapeHtml(item.title)}</h3>
            <div class="task-author">${escapeHtml(item.author)}${item.author_handle ? ` · ${escapeHtml(item.author_handle)}` : ""}</div>
            <div class="variant-row">${variantButtons.join("")}</div>
            ${progressHtml}
          </div>
        </div>
        ${galleryHtml}
      `;

      card.querySelector('[data-action="remove"]').addEventListener("click", () => {
        cancelDownload(item);
        state.items = state.items.filter((x) => x.task_id !== item.task_id);
        saveQueue();
        renderQueue();
      });

      const pauseBtn = card.querySelector('[data-action="pause"]');
      if (pauseBtn) pauseBtn.addEventListener("click", () => pauseDownload(item));
      const resumeBtn = card.querySelector('[data-action="resume"]');
      if (resumeBtn) resumeBtn.addEventListener("click", () => resumeDownload(item));
      const cancelBtn = card.querySelector('[data-action="cancel"]');
      if (cancelBtn) cancelBtn.addEventListener("click", () => cancelDownload(item));

      const metaBtn = card.querySelector('[data-action="meta"]');
      if (metaBtn) metaBtn.addEventListener("click", () => exportMetadataJson(item));

      card.querySelectorAll("[data-dl-url]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const dlUrl = btn.getAttribute("data-dl-url");
          const ext = btn.getAttribute("data-dl-ext") || ".mp4";
          const q = btn.getAttribute("data-dl-q") || "HD";
          const isVideo = btn.getAttribute("data-dl-video") === "true";
          const fsize = Number(btn.getAttribute("data-dl-size") || 0);
          enqueueDownload(item, dlUrl, formatFilename(item, ext, q), {
            isVideo,
            filesize: fsize,
          });
        });
      });

      queueList.appendChild(card);
    }
  }

  async function refreshHealth() {
    try {
      const resp = await fetch("/api/v1/health");
      const data = await resp.json();
      engineStatus.textContent = `引擎就绪 v${data.version} · yt-dlp ${data.yt_dlp_version}${data.ffmpeg_available ? " · FFmpeg" : ""}`;
    } catch (_) {
      engineStatus.textContent = "解析引擎离线";
    }
  }

  async function openClientsModal() {
    const modal = $("modal-clients");
    const body = $("clients-body");
    modal.hidden = false;
    body.innerHTML = `<p class="loading-copy">正在获取各平台构建状态…</p>`;
    try {
      const resp = await fetch("/api/v1/clients/info");
      const data = await resp.json();
      const rows = [];

      if (data.browser_extension) {
        rows.push(`
          <div class="client-row">
            <div class="client-info">
              <h4>Chrome / Edge 浏览器扩展 (Manifest V3)</h4>
              <p>${escapeHtml((data.browser_extension.features || []).join(" · "))}</p>
              <span class="client-meta">解压后在 chrome://extensions 开启开发者模式「加载已解压的扩展程序」</span>
            </div>
            ${data.browser_extension.ready
              ? `<a class="primary-btn client-link-btn" href="${escapeHtml(data.browser_extension.download_url)}" download="omnidown-browser-extension.zip">下载扩展 ZIP</a>`
              : `<span class="plat-chip">未就绪</span>`}
          </div>`);
      }

      rows.push(`
        <div class="client-row">
          <div class="client-info">
            <h4>Android 原生安装包 (.apk)</h4>
            <p>${escapeHtml((data.android.features || []).join(" · "))}</p>
            <span class="client-meta">${data.android.ready ? `已就绪 · ${data.android.size_mb} MB` : "等待构建完成"}</span>
          </div>
          ${data.android.ready
            ? `<a class="primary-btn client-link-btn" href="${escapeHtml(data.android.download_url)}" download="omnidown-android.apk">下载 APK</a>`
            : `<span class="plat-chip">构建中</span>`}
        </div>`);

      rows.push(`
        <div class="client-row">
          <div class="client-info">
            <h4>macOS 桌面端 (.dmg)</h4>
            <p>${escapeHtml(data.macos.note)}</p>
            <span class="client-meta">${escapeHtml(data.macos.filename)}</span>
          </div>
          <a class="secondary-btn client-link-btn" href="${escapeHtml(data.macos.actions_url)}" target="_blank" rel="noopener">GitHub 构建产物</a>
        </div>`);

      rows.push(`
        <div class="client-row">
          <div class="client-info">
            <h4>Windows 桌面端 (x64)</h4>
            <p>${escapeHtml(data.windows.note)}</p>
            <span class="client-meta">${escapeHtml(data.windows.filename)}</span>
          </div>
          <a class="secondary-btn client-link-btn" href="${escapeHtml(data.windows.actions_url)}" target="_blank" rel="noopener">GitHub 构建产物</a>
        </div>`);

      rows.push(`
        <div class="client-row">
          <div class="client-info">
            <h4>Web / PWA 应用（支持系统分享）</h4>
            <p>${escapeHtml(data.pwa.note)}</p>
            <span class="client-meta">Mac · Windows · Android 通用</span>
          </div>
          <button type="button" id="btn-install-pwa" class="secondary-btn client-link-btn">
            ${state.deferredInstallPrompt ? "立即安装" : "如何安装"}
          </button>
        </div>`);

      body.innerHTML = rows.join("");
      const installBtn = $("btn-install-pwa");
      if (installBtn) {
        installBtn.addEventListener("click", async () => {
          if (state.deferredInstallPrompt) {
            state.deferredInstallPrompt.prompt();
            await state.deferredInstallPrompt.userChoice;
            state.deferredInstallPrompt = null;
            toast("已发起 PWA 安装", "success");
          } else {
            toast("请在浏览器地址栏点击「安装 OmniDown」或「添加到主屏幕」", "info");
          }
        });
      }
    } catch (err) {
      body.innerHTML = `<p class="error-title">获取客户端信息失败：${escapeHtml(err.message)}</p>`;
    }
  }

  function updateNamingPreview() {
    const sampleItem = {
      platform_label: "抖音",
      author: "小木同学",
      title: "TRAE宝跨年成长动画",
    };
    const tplVal = ($("input-naming-tpl").value || "{author}_{title}").trim();
    const prev = state.namingTemplate;
    state.namingTemplate = tplVal;
    $("naming-preview").textContent = `预览：${formatFilename(sampleItem, ".mp4", "1080p")}`;
    state.namingTemplate = prev;
  }

  function openPrefsModal() {
    $("input-naming-tpl").value = state.namingTemplate;
    updateNamingPreview();
    document.querySelectorAll("#concurrency-group .seg-btn").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.conc) === state.maxConcurrency);
    });
    document.querySelectorAll("#threshold-group .seg-btn").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.thresh) === state.largeFileMb);
    });
    $("modal-prefs").hidden = false;
  }

  async function openCookiesModal() {
    const modal = $("modal-cookies");
    const body = $("cookies-body");
    modal.hidden = false;
    body.innerHTML = `<p class="loading-copy">读取 Cookie 配置中…</p>`;
    try {
      const resp = await fetch("/api/v1/settings/cookies");
      const data = await resp.json();
      const labels = {
        douyin: "抖音 (douyin.com)",
        xiaohongshu: "小红书 (xiaohongshu.com)",
        twitter_x: "X / Twitter (x.com)",
        universal: "通用站点 (YouTube / Bilibili / Vimeo 等)",
      };
      body.innerHTML = Object.entries(labels)
        .map(([key, label]) => {
          const info = (data.cookies && data.cookies[key]) || { configured: false };
          return `
          <div class="cookie-item" data-cookie-plat="${key}">
            <div class="cookie-head">
              <strong>${escapeHtml(label)}</strong>
              <span class="cookie-status${info.configured ? " configured" : ""}">
                ${info.configured ? `已配置 · ${escapeHtml(info.preview)}` : "未配置"}
              </span>
            </div>
            <div class="cookie-input-row">
              <input type="password" placeholder="粘贴 Cookie 请求头字符串（例如 k1=v1; k2=v2）" />
              <button type="button" class="secondary-btn" data-save-cookie="${key}">保存</button>
              ${info.configured ? `<button type="button" class="ghost-btn" data-del-cookie="${key}">清除</button>` : ""}
            </div>
          </div>`;
        })
        .join("");

      body.querySelectorAll("[data-save-cookie]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const plat = btn.getAttribute("data-save-cookie");
          const input = btn.closest(".cookie-item").querySelector("input");
          const val = (input.value || "").trim();
          if (!val) {
            toast("请输入 Cookie 内容", "error");
            return;
          }
          const r = await fetch("/api/v1/settings/cookies", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ platform: plat, cookie: val }),
          });
          if (r.ok) {
            toast("Cookie 已安全保存", "success");
            openCookiesModal();
          } else {
            toast("保存 Cookie 失败", "error");
          }
        });
      });

      body.querySelectorAll("[data-del-cookie]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const plat = btn.getAttribute("data-del-cookie");
          const r = await fetch(`/api/v1/settings/cookies/${plat}`, { method: "DELETE" });
          if (r.ok) {
            toast("已清除该平台 Cookie", "info");
            openCookiesModal();
          }
        });
      });
    } catch (err) {
      body.innerHTML = `<p class="error-title">读取失败：${escapeHtml(err.message)}</p>`;
    }
  }

  function wireEvents() {
    extractForm.addEventListener("submit", (e) => {
      e.preventDefault();
      runExtract(urlInput.value);
    });

    urlInput.addEventListener("input", () => {
      btnClearInput.hidden = !urlInput.value.trim();
    });

    urlInput.addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        runExtract(urlInput.value);
      }
    });

    $("btn-paste").addEventListener("click", async () => {
      try {
        const text = await navigator.clipboard.readText();
        if (text) {
          urlInput.value = text;
          btnClearInput.hidden = false;
          toast("已粘贴剪贴板内容", "info");
          urlInput.focus();
        } else {
          toast("剪贴板为空", "info");
        }
      } catch (_) {
        toast("浏览器未授予剪贴板权限，请直接按 Cmd/Ctrl + V", "info");
        urlInput.focus();
      }
    });

    $("btn-playlist").addEventListener("click", openPlaylistInspector);
    $("btn-uge").addEventListener("click", () => runUgeSniff(urlInput.value));

    $("btn-sample").addEventListener("click", () => {
      urlInput.value = SAMPLE_SHARE_TEXT;
      btnClearInput.hidden = false;
      urlInput.focus();
    });

    btnClearInput.addEventListener("click", () => {
      urlInput.value = "";
      btnClearInput.hidden = true;
      urlInput.focus();
    });

    $("btn-clear-history").addEventListener("click", () => {
      state.items.forEach((it) => cancelDownload(it));
      state.items = [];
      saveQueue();
      renderQueue();
      toast("已清空任务队列历史", "info");
    });

    btnDownloadAll.addEventListener("click", () => {
      const valid = state.items.filter((x) => !x._skeleton && !x._error);
      let count = 0;
      valid.forEach((item) => {
        const t = pickDefaultDownload(item);
        if (t) {
          count += 1;
          enqueueDownload(item, t.url, t.name, {
            isVideo: t.isVideo,
            filesize: t.filesize,
          });
        }
      });
      if (count > 0) toast(`已将 ${count} 个任务加入下载调度队列`, "info");
    });

    document.querySelectorAll(".filter-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        state.filter = tab.dataset.filter;
        document.querySelectorAll(".filter-tab").forEach((t) =>
          t.classList.toggle("active", t === tab)
        );
        renderQueue();
      });
    });

    document.querySelectorAll(".preset-bar .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.preset = btn.dataset.preset;
        applyPresetUI();
        savePrefs();
        renderQueue();
      });
    });

    $("toggle-auto-download").addEventListener("change", (e) => {
      state.autoDownload = Boolean(e.target.checked);
      savePrefs();
    });

    $("toggle-h264").addEventListener("change", (e) => {
      state.forceH264 = Boolean(e.target.checked);
      savePrefs();
      toast(
        state.forceH264
          ? "已开启强制 H.264 兼容编码（下载非 H.264 视频时自动转换）"
          : "已恢复原始流极速直传",
        "info"
      );
    });

    $("btn-theme-toggle").addEventListener("click", () => {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    $("btn-open-clients").addEventListener("click", openClientsModal);
    $("btn-open-prefs").addEventListener("click", openPrefsModal);
    $("btn-open-cookies").addEventListener("click", openCookiesModal);

    // Preferences modal interactions
    $("input-naming-tpl").addEventListener("input", updateNamingPreview);
    document.querySelectorAll("[data-tpl]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("input-naming-tpl").value = btn.getAttribute("data-tpl");
        updateNamingPreview();
      });
    });
    document.querySelectorAll("#concurrency-group .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#concurrency-group .seg-btn").forEach((b) =>
          b.classList.toggle("active", b === btn)
        );
      });
    });
    document.querySelectorAll("#threshold-group .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#threshold-group .seg-btn").forEach((b) =>
          b.classList.toggle("active", b === btn)
        );
      });
    });
    $("btn-save-prefs").addEventListener("click", () => {
      state.namingTemplate = ($("input-naming-tpl").value || "{author}_{title}").trim();
      const activeConc = document.querySelector("#concurrency-group .seg-btn.active");
      if (activeConc) state.maxConcurrency = Number(activeConc.dataset.conc);
      const activeThresh = document.querySelector("#threshold-group .seg-btn.active");
      if (activeThresh) state.largeFileMb = Number(activeThresh.dataset.thresh);
      savePrefs();
      $("modal-prefs").hidden = true;
      pumpWaitQueue();
      toast("下载偏好与命名模板已生效", "success");
    });

    // Playlist modal interactions
    $("btn-pl-all").addEventListener("click", () => {
      state.playlistEntries.forEach((e) => {
        e.selected = true;
      });
      renderPlaylistModalEntries();
    });
    $("btn-pl-invert").addEventListener("click", () => {
      state.playlistEntries.forEach((e) => {
        e.selected = !e.selected;
      });
      renderPlaylistModalEntries();
    });
    $("btn-pl-confirm").addEventListener("click", () => {
      const urls = state.playlistEntries.filter((e) => e.selected).map((e) => e.url);
      $("modal-playlist").hidden = true;
      if (urls.length > 0) {
        runExtract(urls.join("\n"));
      }
    });

    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $(btn.dataset.close).hidden = true;
      });
    });

    document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) backdrop.hidden = true;
      });
    });

    // Global paste shortcut
    document.addEventListener("paste", (e) => {
      const tag = (document.activeElement && document.activeElement.tagName) || "";
      if (tag === "INPUT" || tag === "TEXTAREA") return;
      const pasted = e.clipboardData && e.clipboardData.getData("text");
      if (pasted && /https?:\/\//i.test(pasted)) {
        e.preventDefault();
        urlInput.value = pasted;
        btnClearInput.hidden = false;
        runExtract(pasted);
      }
    });

    // Full-window Drag & Drop
    window.addEventListener("dragenter", (e) => {
      e.preventDefault();
      state.dragDepth += 1;
      dropOverlay.classList.add("visible");
    });
    window.addEventListener("dragover", (e) => {
      e.preventDefault();
    });
    window.addEventListener("dragleave", () => {
      state.dragDepth = Math.max(0, state.dragDepth - 1);
      if (state.dragDepth === 0) dropOverlay.classList.remove("visible");
    });
    window.addEventListener("drop", (e) => {
      e.preventDefault();
      state.dragDepth = 0;
      dropOverlay.classList.remove("visible");
      const text =
        (e.dataTransfer &&
          (e.dataTransfer.getData("text/uri-list") || e.dataTransfer.getData("text/plain"))) ||
        "";
      if (text.trim()) {
        urlInput.value = text.trim();
        btnClearInput.hidden = false;
        runExtract(text.trim());
      }
    });

    window.addEventListener("beforeinstallprompt", (e) => {
      e.preventDefault();
      state.deferredInstallPrompt = e;
    });
  }

  function handleShareTargetParams() {
    const params = new URLSearchParams(window.location.search);
    const shared = [params.get("url"), params.get("text"), params.get("title")]
      .filter(Boolean)
      .join(" ")
      .trim();
    if (shared && /https?:\/\//i.test(shared)) {
      urlInput.value = shared;
      btnClearInput.hidden = false;
      window.history.replaceState({}, document.title, window.location.pathname);
      runExtract(shared);
    }
  }

  function registerSW() {
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
  }

  loadPrefs();
  loadQueue();
  applyTheme(state.theme);
  applyPresetUI();
  renderQueue();
  wireEvents();
  refreshHealth();
  handleShareTargetParams();
  registerSW();
})();

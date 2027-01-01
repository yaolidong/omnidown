/* OmniDown v3.6.1 Web / PWA Client */
(() => {
  "use strict";

  const STORAGE_KEY = "omnidown_queue_v3";
  const PREFS_KEY = "omnidown_prefs_v3";
  const SAMPLE_SHARE_TEXT =
    "https://x.com/CTVJLaidlaw/status/1600649710662213632";

  const sites = {douyin: '抖音', xiaohongshu: '小红书', kuaishou: '快手', bilibili: '哔哩哔哩',
    weibo: '微博', twitter_x: 'X / Twitter', youtube: 'YouTube', weixin: '微信 / 公众号'};
  const presetLabels = {best: '最佳视频', audio: '仅音频', manual: '手动'};
  const presetFor = item => state.sitePresets[item.platform] ?? state.preset;

  const state = {
    sitePresets: Object.create(null),
    items: [],
    filter: "all",
    preset: "best",
    autoDownload: false,
    forceH264: false,
    autoUgeFallback: true,
    namingTemplate: "{author}_{title}",
    maxConcurrency: 2,
    largeFileMb: 80,
    apiKey: "",
    theme: "dark",
    deferredInstallPrompt: null,
    dragDepth: 0,
    busyCount: 0,
    playlistEntries: [],
  };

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
      const raw = localStorage.getItem(PREFS_KEY) || localStorage.getItem("omnidown_prefs_v2");
      if (!raw) return;
      const p = JSON.parse(raw);
      if (p.theme === "light" || p.theme === "dark") state.theme = p.theme;
      if (typeof p.preset === 'string' && Object.hasOwn(presetLabels, p.preset)) state.preset = p.preset;
      for (const site of Object.keys(sites)) {
        const value = p.sitePresets?.[site];
        if (typeof value === 'string' && Object.hasOwn(presetLabels, value)) state.sitePresets[site] = value;
      }
      state.autoDownload = Boolean(p.autoDownload);
      state.forceH264 = Boolean(p.forceH264);
      if (typeof p.autoUgeFallback === "boolean") state.autoUgeFallback = p.autoUgeFallback;
      if (p.namingTemplate && typeof p.namingTemplate === "string") {
        state.namingTemplate = p.namingTemplate;
      }
      if ([1, 2, 3, 5].includes(Number(p.maxConcurrency))) {
        state.maxConcurrency = Number(p.maxConcurrency);
      }
      if ([40, 80, 200].includes(Number(p.largeFileMb))) {
        state.largeFileMb = Number(p.largeFileMb);
      }
      state.apiKey = sessionStorage.getItem("omnidown_session") ||
        (typeof p.apiKey === "string" ? p.apiKey : "");
      localStorage.removeItem("omnidown_prefs_v2");
    } catch (_) {}
  }

  function savePrefs() {
    try {
      if (state.apiKey) sessionStorage.setItem("omnidown_session", state.apiKey);
      else sessionStorage.removeItem("omnidown_session");
      localStorage.setItem(
        PREFS_KEY,
        JSON.stringify({
          theme: state.theme,
          preset: state.preset,
          sitePresets: state.sitePresets,
          autoDownload: state.autoDownload,
          forceH264: state.forceH264,
          autoUgeFallback: state.autoUgeFallback,
          namingTemplate: state.namingTemplate,
          maxConcurrency: state.maxConcurrency,
          largeFileMb: state.largeFileMb,
        })
      );
    } catch (_) {}
  }

  function localPath(raw) {
    const u = new URL(raw, location.origin);
    if (u.origin !== location.origin || !u.pathname.startsWith("/api/v1/")) {
      throw new Error("仅可连接当前 OmniDown 服务");
    }
    u.searchParams.delete("api_key");
    u.searchParams.delete("ticket");
    return u.pathname + u.search;
  }

  async function nativeHandoff(raw, filename, signal) {
    const u = new URL(localPath(raw), location.origin);
    if (state.apiKey) {
      const res = await apiFetch("/api/v1/download-ticket", {
        method: "POST", signal, headers: {"Content-Type": "application/json"},
        body: JSON.stringify({path: u.pathname + u.search}),
      });
      if (!res.ok) throw new Error("未能授权下载，请检查访问密钥");
      u.searchParams.set("ticket", (await res.json()).ticket);
    }
    if (signal?.aborted) return false;
    directBrowserDownload(u.toString(), filename);
    return true;
  }

  function previewSource(raw) {
    if (!raw) return "";
    try {
      const url = new URL(raw, location.origin);
      if (!["http:", "https:"].includes(url.protocol)) return "";
      if (url.origin === location.origin) {
        const attr = state.apiKey ? "data-preview" : "src";
        return `${attr}="${escapeHtml(localPath(raw))}"`;
      }
      return `src="${escapeHtml(url.href)}" referrerpolicy="no-referrer"`;
    } catch (_) { return ""; }
  }

  async function showPreview(img) {
    try {
      const res = await apiFetch(img.dataset.preview);
      if (!res.ok || !img.isConnected) return;
      const blob = await res.blob();
      if (!img.isConnected) return;
      const url = URL.createObjectURL(blob);
      img.onload = img.onerror = () => URL.revokeObjectURL(url);
      img.src = url;
    } catch (_) { /* Thumbnails are optional. */ }
  }

  async function apiFetch(url, options = {}) {
    const hdrs = { ...(options.headers || {}) };
    if (state.apiKey) {
      hdrs["X-OmniDown-Key"] = state.apiKey;
    }
    const resp = await fetch(localPath(url), { ...options, headers: hdrs, redirect: "error" });
    if (resp.status === 401) {
      toast("该服务启用了访问密钥保护，请在「偏好与引擎」中填写 API Key", "error");
      if ($("modal-prefs").hidden) openPrefsModal();
      setTimeout(() => $("input-api-key") && $("input-api-key").focus(), 80);
    }
    return resp;
  }

  async function readJsonSafe(resp) {
    const raw = await resp.text();
    try {
      return JSON.parse(raw);
    } catch (_) {
      return { detail: raw ? raw.slice(0, 180) : `HTTP ${resp.status}` };
    }
  }

  // Track membership separately so a late progress callback can never insert a row.
  const knownTasks = new Set();
  // Cover both server cancellation and the subsequent asynchronous queue commit.
  const stopping = new WeakSet();
  function storedQueue() {
    const raw = localStorage.getItem(STORAGE_KEY) || localStorage.getItem("omnidown_queue_v2") ||
      localStorage.getItem("omnidown_queue_v1");
    const list = raw ? JSON.parse(raw) : [];
    return Array.isArray(list) ? list.filter(it => it?.task_id && !it._skeleton) : [];
  }

  function historySource(raw) {
    if (typeof raw !== 'string') return raw;
    // A signed note URL is useful only for the current extraction. Preserve
    // its identity across restarts, including notes linked via a creator page.
    try {
      const u = new URL(raw);
      if (!/(^|\.)(xiaohongshu\.com|rednote\.com|xhslink\.(?:com|cn))$/i.test(u.hostname)) return raw;
      const pathId = u.pathname.match(/^\/(?:explore|item|discovery\/item|user\/profile\/[^/]+)\/([a-f0-9]{16,32})\/?$/i);
      const queryIds = [...u.searchParams.getAll('note_id'), ...u.searchParams.getAll('noteId')];
      const id = pathId?.[1] || (/^\/user\/profile\/[^/]+\/?$/.test(u.pathname) && queryIds.length === 1 && queryIds[0]);
      if (id && /^[a-f0-9]{16,32}$/i.test(id)) return `https://www.xiaohongshu.com/explore/${id.toLowerCase()}`;
      return u.origin + u.pathname;
    } catch (_) { return /xsec_token/i.test(raw) ? '' : raw; }
  }

  function queueRecord(item) {
    const copy = { ...item, source_url: historySource(item.source_url), resolved_url: historySource(item.resolved_url) };
    delete copy._chunks;
    const count = window.OmniTransfer.clipCount(item);
    if (count) copy.raw_metadata = {clip_count: count};
    else delete copy.raw_metadata;
    delete copy.direct_headers;
    // Older services can echo a signed link in a diagnostic. Do not copy
    // those messages into history even if the source URL was already clean.
    if (/xsec_token/i.test(copy.error)) copy.error = '上次解析失败，请重新分享笔记';
    if (/xsec_token/i.test(copy.hint)) delete copy.hint;
    delete copy._receivedBytes;
    delete copy._totalBytes;
    return copy;
  }

  function restoreQueueItem(it) {
    delete it._chunks;
    if (it._confirmationVersion !== 1) {
      if (it._completed) it._progress = null;
      it._completed = false;
      if (!it._serverArchive) {
        it.already_downloaded = false;
        delete it.archived_outputs;
      }
      delete it._savedOutputs;
    }
    const job = it._dlOpts?.jobPayload;
    if (job?.subtitle_token && !MODE_EXT_MAP[job.mode]?.endsWith(".mp4")) {
      job.subtitle_token = null;
      it._dlJobSig = JSON.stringify(job);
    }
    it._receivedBytes = 0;
    if (it._progress?.active) {
      it._progress = it._dlTargetUrl ? { ...it._progress, queued: false, paused: true,
        label: it._jobId ? "可继续查询原转码任务" : "下载中断，继续时将核对缓存" } : null;
    }
    return it;
  }

  function loadQueue() {
    try {
      state.items = storedQueue().map(restoreQueueItem);
      for (const it of state.items) knownTasks.add(it.task_id);
    } catch (_) {}
  }

  function isCompletedHistory(item) {
    return item._completed && !item._progress?.active;
  }

  async function saveQueue(changed, { remove = [], historyOnly = false } = {}) {
    try {
      const removed = new Set(remove.map(it => it.task_id));
      const update = changed && structuredClone(queueRecord(changed));
      const candidates = removed.size ? [] : (changed ? [changed] : state.items)
        .filter(it => !it._skeleton && !knownTasks.has(it.task_id));
      if (!removed.size && !candidates.length && !update) return true;

      const commit = () => {
        const latest = storedQueue();
        const resumed = new Map();
        if (historyOnly) {
          // A task may have resumed here or in another tab while waiting for the lock.
          for (const it of state.items) {
            if (!isCompletedHistory(it)) removed.delete(it.task_id);
          }
          for (const it of latest) {
            if (!isCompletedHistory(it) && removed.delete(it.task_id)) resumed.set(it.task_id, it);
          }
        }
        // Retry a failed first write, but never insert a late progress update for
        // a previously committed row deleted in this tab or another tab.
        const additions = candidates.filter(it => !knownTasks.has(it.task_id) && state.items.includes(it));
        const rows = new Map(additions.map(it => [it.task_id, it]));
        for (const it of latest) {
          if (!removed.has(it.task_id)) rows.set(it.task_id, update?.task_id === it.task_id ? update : it);
        }
        let history = 0;
        const persist = [...rows.values()].filter(it => !it._completed || ++history <= 80);
        localStorage.setItem(STORAGE_KEY, JSON.stringify(persist.map(queueRecord)));
        for (const it of additions) knownTasks.add(it.task_id);
        if (resumed.size) {
          state.items = state.items.map(it => resumed.has(it.task_id)
            ? restoreQueueItem(resumed.get(it.task_id)) : it);
        }
        // A disappearing card must already be absent on immediate reload.
        if (removed.size) {
          state.items = state.items.filter(it => !removed.has(it.task_id));
          for (const id of removed) knownTasks.delete(id);
        }
      };
      if (navigator.locks) await navigator.locks.request(STORAGE_KEY, commit);
      else commit();
      return true;
    } catch (_) {
      if (!state.storageWarning) toast("本地队列写入失败，部分进度可能无法恢复", "error");
      state.storageWarning = true;
      return false;
    }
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
    if (meta) meta.setAttribute("content", theme === "dark" ? "#0c0d10" : "#f6f6f4");
    savePrefs();
  }

  function applyPresetUI() {
    document.querySelectorAll(".preset-bar .seg-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.preset === state.preset);
    });
    $("toggle-auto-download").disabled = state.preset === "manual";
    $("toggle-auto-download").checked = state.preset !== "manual" && state.autoDownload;
    $("toggle-h264").checked = state.forceH264;
  }

  function formatDuration(sec) {
    if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return "";
    const s = Math.floor(Number(sec));
    if (s <= 0 && Number(sec) <= 0) return "0:00";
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
    return (
      String(s || "")
        .replace(/[\\/:*?"<>|\r\n\t]+/g, "_")
        .trim()
        .slice(0, maxLen) || "omnidown"
    );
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

  function decorateStreamUrl(rawUrl, filename, isVideo, forceH264) {
    const u = new URL(rawUrl, window.location.origin);
    if (filename) u.searchParams.set("filename", filename);
    u.searchParams.delete("h264");
    if (isVideo && forceH264 && u.pathname.endsWith("/stream")) {
      u.searchParams.set("h264", "true");
    }
    return localPath(u);
  }

  function extractTokenFromUrl(rawUrl) {
    try {
      const u = new URL(rawUrl, window.location.origin);
      return u.searchParams.get("token");
    } catch (_) {
      return null;
    }
  }

  function downloadChoices(item) {
    const choices = [];
    const galleryLen = (item.gallery || []).length;
    if (item.media_kind === "gallery" && item.zip_download_url && galleryLen > 0) {
      choices.push({
        label: `打包图集 (${galleryLen}张)`,
        shortLabel: `打包下载 (${galleryLen}张)`,
        url: item.zip_download_url,
        ext: "_gallery.zip",
        q: "ZIP",
        isVideo: false,
        size: 0,
        isAudio: false,
      });
    }

    (item.variants || []).forEach((v) => {
      const sz = v.filesize ? ` · ${formatBytes(v.filesize)}` : "";
      choices.push({
        label: `${v.label}${sz}`,
        shortLabel: `下载 ${v.label}`,
        url: v.download_url,
        ext: `.${v.format || "mp4"}`,
        q: v.quality || "HD",
        isVideo: !v.is_audio_only,
        size: v.filesize || 0,
        isAudio: Boolean(v.is_audio_only),
      });
    });

    if (item.audio_extract_url && !(item.variants || []).some((v) => v.format === "mp3")) {
      choices.push({
        label: "提取 MP3 音频 (含封面)",
        shortLabel: "提取 MP3 音频",
        url: item.audio_extract_url,
        ext: ".mp3",
        q: "MP3",
        isVideo: false,
        size: 0,
        isAudio: true,
      });
    }

    let activeIdx = item._selectedChoiceIdx;
    if (!Number.isInteger(activeIdx) || !choices[activeIdx]) {
      if (presetFor(item) === "audio") {
        activeIdx = choices.findIndex((c) => c.isAudio && c.ext === ".mp3");
        if (activeIdx < 0) activeIdx = choices.findIndex((c) => c.isAudio);
      } else {
        activeIdx = choices.findIndex((c) => !c.isAudio);
        if (activeIdx < 0 && choices.length) activeIdx = 0;
      }
    }
    return { choices, activeIdx };
  }

  function pickDefaultDownload(item) {
    if (stopping.has(item) || item._skeleton || item._error || item._handedOff || item._failed || item._progress?.active) return null;
    const { choices, activeIdx } = downloadChoices(item);
    const target = choices[activeIdx];
    if (!target) return null;
    if (item._completed || (presetFor(item) !== "manual" && item._selectedChoiceIdx == null && !item._playlistSelected)) {
      const { outputKey } = confirmedOutputs({ ...item, _dlTargetUrl: target.url,
        _dlOpts: { isVideo: target.isVideo, forceH264: state.forceH264 } });
      if (item._completed && outputKey && outputKey === JSON.stringify(item._savedOutputs)) return null;
      // Legacy already_downloaded is a display hint without an output specification.
      if (outputKey && Array.isArray(item.archived_outputs) && item.archived_outputs.includes(outputKey)) return null;
    }
    return { ...target, name: formatFilename(item, target.ext, target.q), filesize: target.size };
  }

  function awaitSaveConfirmation(item, filename) {
    item._chunks = [];
    item._receivedBytes = 0;
    item._jobId = item._requestId = null;
    item._handedOff = true;
    item._progress = { active: false, pct: 100, label: `已交给浏览器 · ${filename}` };
    saveQueue(item);
    renderQueue();
  }

  function confirmedOutputs(item) {
    const url = item._dlTargetUrl;
    const gallery = item.gallery || [];
    const videos = (item.variants || []).filter(v => item.media_kind === "audio" || !v.is_audio_only);
    const saved = new Map(item._savedOutputs || []);
    const required = new Set();
    // Legacy single-video responses describe alternate qualities without member IDs.
    const ambiguous = videos.some(v => !v.member_id) &&
      (videos.some(v => /^#/.test(v.id)) || (videos.length > 1 &&
        (videos.some(v => v.member_id) || item.platform === "twitter_x" ||
         new Set(videos.map(v => v.quality)).size !== videos.length)));
    const key = v => `media:${v.member_id || (ambiguous ? v.id : "main")}`;
    for (const v of videos) required.add(key(v));
    const missingClips = window.OmniTransfer.clipCount(item) > required.size;
    if (gallery.length || item.media_kind === "gallery") required.add("gallery");
    const candidate = window.OmniTransfer.targetVariant(item, url);
    const variant = videos.includes(candidate) ? candidate : null;
    let primary = false;
    if (!item._dlOpts?.jobPayload && variant && item.media_kind !== "gallery") {
      const h264 = item._dlOpts?.forceH264 && item._dlOpts.isVideo;
      const spec = [h264 ? "mp4" : variant.format, variant.quality, h264 ? "h264" : "source"];
      const codec = h264 ? "" : (variant.vcodec || "").trim().toLowerCase();
      if (codec || variant.audio_id != null) spec.push(codec);
      if (variant.audio_id != null) spec.push(variant.audio_id);
      saved.set(key(variant), spec);
      primary = true;
    } else if (gallery.length && url && url === item.zip_download_url) {
      saved.set("gallery", ["zip", gallery.map(g => [g.member_id || g.index, !!g.live_video_url]).sort()]);
      primary = true;
    }
    const whole = primary && !ambiguous && !missingClips && (videos.length || item.media_kind === "gallery") &&
      [...required].every(k => saved.has(k));
    const outputs = [...saved].sort();
    return {outputs, outputKey: whole ? JSON.stringify(outputs) : null};
  }

  async function confirmSaved(item, button) {
    if (!item._handedOff || button.disabled) return;
    button.disabled = true;
    const url = item._dlTargetUrl;
    const {outputs, outputKey} = confirmedOutputs(item);
    try {
      if (outputKey) {
        const { platform, source_url, title, author } = item;
        const response = await apiFetch("/api/v1/archive/mark", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ platform, source_url: historySource(source_url), title, author, output_key: outputKey }),
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
      }
      if (item._dlTargetUrl !== url || !item._handedOff) return;
      if (outputKey) {
        item.already_downloaded = true;
        if (Array.isArray(item.archived_outputs) && !item.archived_outputs.includes(outputKey)) {
          item.archived_outputs.push(outputKey);
        }
      }
      item._confirmationVersion = 1;
      item._savedOutputs = outputs;
      item._completed = Boolean(outputKey);
      item._handedOff = false;
      const status = outputKey ? "已保存" : "此文件已保存，作品待完成";
      item._progress = { active: false, pct: 100, label: `${status} · ${item._dlFilename}` };
      await saveQueue(item);
      renderQueue();
    } catch (_) {
      button.disabled = false;
      toast("保存记录未同步，请再次确认，无需重新下载", "error");
    }
  }

  function publicSource(raw) {
    try {
      const u = new URL(raw);
      const safe = new URL(u.origin + u.pathname);
      for (const key of ["p", "v"]) {
        if (u.searchParams.has(key)) safe.searchParams.set(key, u.searchParams.get(key));
      }
      return safe.toString();
    } catch (_) { return ""; }
  }

  function exportMetadataJson(item) {
    const payload = {
      platform: item.platform,
      title: item.title,
      author: item.author,
      author_handle: item.author_handle,
      source_url: publicSource(item.source_url),
      resolved_url: publicSource(item.resolved_url),
      duration_seconds: item.duration_seconds,
      media_kind: item.media_kind,
      subtitles: (item.subtitles || []).map(({lang, label}) => ({lang, label})),
      chapters: item.chapters,
      sponsor_segments: item.sponsor_segments,
      extractor_engine: item.extractor_engine,
      created_at: item.created_at,
    };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    saveBlob(blob, formatFilename(item, ".json", "meta"));
    toast("已导出元数据 JSON", "success");
  }

  async function enqueueDownload(item, rawUrl, filename, opts = {}) {
    if (stopping.has(item) || cancelling.has(item) || !state.items.includes(item)) return;
    if (item._progress && item._progress.active && !item._progress.paused) {
      toast("该任务正在处理中", "info");
      return;
    }

    opts.forceH264 ??= state.forceH264;
    if (!Number.isInteger(opts.choiceIndex)) {
      const { choices, activeIdx } = downloadChoices(item);
      if (choices[activeIdx]?.url === rawUrl) opts.choiceIndex = activeIdx;
    }
    if (opts.isVideo && opts.forceH264 && !opts.jobPayload && rawUrl.includes("/api/v1/stream")) {
      filename = filename.replace(/\.[^.]+$/, ".mp4");
    }
    const jobSig = opts.jobPayload ? JSON.stringify(opts.jobPayload) : "";
    if (item._dlTargetUrl !== rawUrl || (item._dlJobSig || "") !== jobSig ||
        item._dlOpts?.choiceIndex !== opts.choiceIndex || item._dlFilename !== filename ||
        item._dlOpts?.forceH264 !== opts.forceH264) {
      if ((item._jobId || item._requestId) && !await cancelServerJob(item)) return;
      item._refreshRequested = false;
      transfers.discard(item);
      item._dlTargetUrl = rawUrl;
      item._dlJobSig = jobSig;
      item._dlFilename = filename;
      item._dlOpts = opts;
    }

    item._completed = false;
    item._handedOff = false;
    item._failed = false;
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
      saveQueue(item);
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

  const transfers = window.OmniTransfer.engine({
    api: apiFetch, save: saveQueue, update: updateProgressDOM, render: renderQueue,
    filenameUrl: decorateStreamUrl, handoff: nativeHandoff, saveBlob, size: formatBytes,
    threshold: () => state.largeFileMb * 1024 * 1024,
  });

  const cancelling = new WeakSet();
  async function cancelServerJob(item) {
    if (cancelling.has(item)) return false;
    const id = item._jobId || item._requestId;
    if (!id) return true;
    cancelling.add(item);
    try {
      const response = await apiFetch(`/api/v1/jobs/${encodeURIComponent(id)}`, {method: "DELETE"});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const result = await response.json();
      if (!["cancelled", "completed", "failed", "interrupted"].includes(result.status)) {
        throw new Error("服务端仍在处理");
      }
      item._jobId = item._requestId = null;
      return true;
    } catch (err) {
      item._failed = false;
      item._progress = {active: true, paused: true, pct: item._progress?.pct || 0,
        label: `取消未确认（${err.message}），请重试取消或继续查询`};
      saveQueue(item);
      renderQueue();
      return false;
    } finally {
      cancelling.delete(item);
    }
  }

  async function startDownloadWorker(item) {
    activeDownloadsCount += 1;
    const controller = new AbortController();
    dlControllers.set(item.task_id, controller);
    item._progress = {active: true, pct: item._progress?.pct || 0, label: "正在核对文件与进度…"};
    saveQueue(item);
    renderQueue();
    try {
      await transfers.run(item, controller.signal);
      awaitSaveConfirmation(item, item._dlFilename);
    } catch (err) {
      if (controller.signal.reason === "PAUSE") {
        item._progress = {active: true, paused: true, pct: item._progress?.pct || 0,
          label: item._jobId ? "已暂停接收，服务端继续处理" : "已暂停，继续时将核对进度"};
      } else if (controller.signal.reason === "CANCEL") {
        // cancelDownload owns cleanup once the server acknowledges cancellation.
        return;
      } else {
        item._failed = true;
        item._progress = {active: false, pct: 0, label: `下载失败 · ${err.message}`};
        toast(item._progress.label, "error");
      }
      saveQueue(item);
      renderQueue();
    } finally {
      dlControllers.delete(item.task_id);
      activeDownloadsCount = Math.max(0, activeDownloadsCount - 1);
      pumpWaitQueue();
    }
  }

  function pauseDownload(item) {
    const qIdx = dlWaitQueue.findIndex((q) => q.item.task_id === item.task_id);
    if (qIdx >= 0) {
      dlWaitQueue.splice(qIdx, 1);
      item._progress = { active: true, paused: true, pct: 0, label: "已暂停排队" };
      saveQueue(item);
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

  async function cancelDownload(item, { remove = false } = {}) {
    if (stopping.has(item) || cancelling.has(item)) return false;
    stopping.add(item);
    try {
      const qIdx = dlWaitQueue.findIndex((q) => q.item.task_id === item.task_id);
      if (qIdx >= 0) dlWaitQueue.splice(qIdx, 1);
      dlControllers.get(item.task_id)?.abort("CANCEL");
      renderQueue();
      if (!await cancelServerJob(item)) return false;
      transfers.discard(item);
      item._progress = null;
      item._failed = item._refreshRequested = false;
      // Keep controls disabled until this write succeeds or fails.
      return await (remove ? saveQueue(null, { remove: [item] }) : saveQueue(item));
    } finally {
      stopping.delete(item);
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
    updateSummary();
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

  async function runExtract(rawText, reselected = new Set(), { fromSubscription = false } = {}) {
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
      const resp = await apiFetch("/api/v1/extract", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text,
          quality_preset: state.preset,
          force_h264: false,
          auto_uge_fallback: state.autoUgeFallback,
        }),
      });
      const data = await readJsonSafe(resp);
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
          source_url: historySource(err.url),
          error: err.error,
          hint: err.hint,
        });
      }

      for (const media of addedItems) {
        for (const previous of state.items) {
          if (media.source_url && previous.source_url === media.source_url &&
              previous.platform === media.platform && previous.media_kind === media.media_kind) {
            window.OmniTransfer.retainClipCount(media, previous);
          }
        }
        media._serverArchive = true;
        media._playlistSelected = reselected.has(media.source_url);
        state.items.unshift(media);
      }

      await saveQueue();
      renderQueue();

      if (addedItems.length > 0) {
        toast(`成功解析 ${addedItems.length} 个任务`, "success");
        if (!fromSubscription && urlInput.value.trim() === text) {
          urlInput.value = "";
          btnClearInput.hidden = true;
        }
        if (!fromSubscription && state.autoDownload && state.preset !== "manual") {
          for (const media of addedItems) {
            if (presetFor(media) === 'manual') continue;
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
        toast("常规解析受限，可点击卡片上的「UGE 深度嗅探」或导入浏览器 Cookie 重试", "error");
      }
    } catch (err) {
      state.items = state.items.filter((x) => x.task_id !== skelId);
      state.items.unshift({
        task_id: `err_${Date.now()}`,
        _error: true,
        platform: "universal",
        source_url: historySource(text.split(/\s+/)[0]).slice(0, 200),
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
      const resp = await apiFetch("/api/v1/uge/sniff", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: text, wait_ms: 3500 }),
      });
      const media = await resp.json();
      state.items = state.items.filter((x) => x.task_id !== skelId);
      if (!resp.ok) {
        throw new Error(media.detail || `HTTP ${resp.status}`);
      }
      media._serverArchive = true;
      state.items.unshift(media);
      await saveQueue();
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
      toast("请先粘贴播放列表、多P合集或抖音/小红书/微博/B站博主主页链接", "error");
      urlInput.focus();
      return;
    }
    toast("正在扫描分集 / 博主主页目录…", "info");
    try {
      const resp = await apiFetch("/api/v1/playlist/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: text, limit: 60 }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
      if (!data.entries || data.entries.length === 0) {
        throw new Error("未找到任何分集或主页作品");
      }
      if (!data.is_playlist && data.entries.length === 1) {
        toast("该链接为单个作品，已直接转入常规解析", "info");
        runExtract(data.entries[0].url);
        return;
      }

      state.playlistEntries = data.entries.map((e) => ({ ...e, selected: true }));
      $("modal-playlist-title").textContent = data.playlist_title || "选择要下载的分集";
      const archNote =
        data.skipped_archived_count > 0
          ? `（其中 ${data.skipped_archived_count} 项已在历史账本中）`
          : "";
      $("modal-playlist-sub").textContent = `共识别 ${data.entries.length} 个项目${data.uploader ? ` · ${data.uploader}` : ""}${archNote}`;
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
        ${e.already_downloaded ? `<span class="archive-pill">已下载过</span>` : ""}
        <span class="playlist-item-dur">${escapeHtml(formatDuration(e.duration_seconds) || "")}</span>
      </label>`
      )
      .join("");

    box.querySelectorAll("[data-pl-idx]").forEach((chk) => {
      chk.addEventListener("change", () => {
        const idx = Number(chk.getAttribute("data-pl-idx"));
        if (state.playlistEntries[idx]) {
          state.playlistEntries[idx].selected = chk.checked;
          state.playlistEntries[idx].explicit = chk.checked;
          renderPlaylistModalEntries();
        }
      });
    });
  }

  function filteredItems() {
    const terms = $("queue-search").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    return state.items.filter((item) => {
      if (terms.length) {
        let host = "";
        try { host = new URL(item.source_url).hostname; } catch (_) {}
        const fields = [item.title, item.author, item.author_handle, item.platform, item.platform_label, host]
          .filter(Boolean).join(" ").toLowerCase();
        if (!terms.every(term => fields.includes(term))) return false;
      }
      if (item._skeleton || item._error) return state.filter === "all";
      if (state.filter === "video") return item.media_kind === "video";
      if (state.filter === "gallery") return item.media_kind === "gallery";
      if (state.filter === "completed") return Boolean(item._completed);
      return true;
    });
  }

  const MODE_EXT_MAP = {
    h264_mp4: ".mp4",
    mux_mp4: ".mp4",
    mute_mp4: "_muted.mp4",
    gif: ".gif",
    mp3: ".mp3",
    m4a: ".m4a",
    flac: ".flac",
    wav: ".wav",
    opus: ".opus",
  };

  function updateSummary() {
    const running = state.items.filter(it => it._progress?.active);
    const failures = state.items.filter(it => it._failed);
    const awaiting = state.items.filter(it => it._handedOff);
    const paused = running.filter(it => it._progress?.paused);
    const done = state.items.filter(it => it._completed);
    const summary = [];
    if (running.length > paused.length) {
      const mean = running.reduce((n,it) => n + (it._progress?.pct || 0), 0) / running.length;
      summary.push(`处理中 ${running.length - paused.length} · 平均进度 ${Math.round(mean)}%`);
    }
    if (paused.length) summary.push(`暂停 ${paused.length}`);
    if (awaiting.length) summary.push(`待确认 ${awaiting.length}`);
    if (failures.length) summary.push(`失败 ${failures.length}`);
    if (done.length) summary.push(`已保存 ${done.length}`);
    $("transfer-summary").textContent = summary.join(" · ");
    $("btn-retry-failed").hidden = !failures.length;
    $("btn-resume-all").hidden = !paused.length;
    $("transfer-toolbar").hidden = !summary.length;
  }

  function renderQueue() {
    updateSummary();
    const validCount = state.items.filter((x) => !x._skeleton && !x._error).length;
    queueCountBadge.textContent = String(validCount);
    btnDownloadAll.disabled = !state.items.some(pickDefaultDownload);

    Array.from(queueList.querySelectorAll(".task-card, .skeleton-card")).forEach((el) => el.remove());

    const list = filteredItems();
    queueEmpty.style.display = list.length === 0 ? "block" : "none";
    const searching = Boolean($("queue-search").value.trim());
    queueEmpty.querySelector(".empty-title").textContent = searching ? "未找到匹配的任务" : "等待链接输入";
    queueEmpty.querySelector(".empty-desc").hidden = searching;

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
            <button type="button" class="variant-btn" data-action="uge-retry">尝试 UGE 深度嗅探提取</button>
          </div>
        `;
        card.querySelector('[data-action="remove"]').addEventListener("click", async () => {
          await saveQueue(null, { remove: [item] });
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
      const coverSrc = previewSource(item.cover_url);
      const thumbHtml = coverSrc
        ? `<img ${coverSrc} alt="${escapeHtml(item.title)}" loading="lazy" />`
        : `<svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="2" y="6" width="20" height="12" rx="2"/><polygon points="10 9 15 12 10 15 10 9"/></svg>`;

      const galleryLen = (item.gallery || []).length;
      const { choices, activeIdx } = downloadChoices(item);

      const actionControls = [];
      if (activeIdx >= 0) {
        const activeChoice = choices[activeIdx];
        actionControls.push(
          `<button type="button" class="variant-btn is-primary" data-dl-url="${escapeHtml(activeChoice.url)}" data-dl-ext="${escapeHtml(activeChoice.ext)}" data-dl-q="${escapeHtml(activeChoice.q)}" data-dl-video="${activeChoice.isVideo}" data-dl-size="${activeChoice.size || 0}">` +
            `<svg class="variant-dl-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="4" x2="12" y2="16"/><polyline points="7.5 11.5 12 16 16.5 11.5"/><line x1="7" y1="20" x2="17" y2="20"/></svg>` +
            `<span>${escapeHtml(activeChoice.shortLabel)}</span>` +
          `</button>`
        );
      }

      if (activeIdx < 0 && choices.length) {
        actionControls.push('<span class="archive-pill">无音轨，请选择其他格式</span>');
      }
      if (choices.length > 1 || (activeIdx < 0 && choices.length)) {
        const optionsHtml = choices
          .map(
            (c, idx) =>
              `<option value="${idx}"${idx === activeIdx ? " selected" : ""}>${escapeHtml(c.label)}</option>`
          )
          .join("");
        actionControls.push(
          `<select class="format-picker-select" data-action="select-format" aria-label="切换清晰度或格式">${activeIdx < 0 ? '<option selected disabled>选择格式</option>' : ""}${optionsHtml}</select>`
        );
      }

      const primaryVideoVar = choices[activeIdx]?.isVideo ? choices[activeIdx] : null;
      const primaryToken = primaryVideoVar ? extractTokenFromUrl(primaryVideoVar.url) : null;
      const activeChoiceToken = activeIdx >= 0 ? extractTokenFromUrl(choices[activeIdx].url) : null;

      if (activeChoiceToken || (item.media_kind === "gallery" && galleryLen > 0)) {
        actionControls.push(
          `<button type="button" class="variant-btn" data-action="save-nas" title="离线保存到 NAS 媒体库（自动生成 NFO、封面与字幕）">存到 NAS</button>`
        );
      }

      const moreMenuItems = [];
      if (primaryToken) {
        moreMenuItems.push(
          `<button type="button" class="variant-btn is-menu-item" data-action="toggle-studio">裁剪与转码工坊</button>`
        );
      }

      const hasGifVariant = (item.variants || []).some((v) => v.is_gif_source);
      if (item.gif_convert_url && (hasGifVariant || (item.duration_seconds && item.duration_seconds <= 30))) {
        moreMenuItems.push(
          `<button type="button" class="variant-btn is-menu-item" data-dl-url="${escapeHtml(item.gif_convert_url)}" data-dl-ext=".gif" data-dl-q="GIF" data-dl-video="false">导出真 GIF 动图</button>`
        );
      }

      if (item.media_kind !== "gallery" && item.zip_download_url && galleryLen > 0) {
        moreMenuItems.push(
          `<button type="button" class="variant-btn is-menu-item" data-dl-url="${escapeHtml(item.zip_download_url)}" data-dl-ext="_gallery.zip" data-dl-q="ZIP" data-dl-video="false">打包图集 ZIP (${galleryLen}张)</button>`
        );
      }

      const subTracks = item.subtitles || [];
      if (subTracks.length >= 2 && subTracks[0].token && subTracks[1].token) {
        const biUrl = `/api/v1/subtitle?token=${encodeURIComponent(subTracks[0].token)}&secondary_token=${encodeURIComponent(subTracks[1].token)}&format=srt`;
        moreMenuItems.push(
          `<button type="button" class="variant-btn is-menu-item" data-dl-url="${escapeHtml(biUrl)}" data-dl-ext=".bilingual.srt" data-dl-q="bilingual" data-dl-video="false">合并双语字幕 · ${escapeHtml(subTracks[0].lang)}+${escapeHtml(subTracks[1].lang)} (.SRT)</button>`
        );
      }
      if (subTracks.length >= 1 && subTracks[0].token) {
        const mdUrl = `/api/v1/subtitle?token=${encodeURIComponent(subTracks[0].token)}&format=md`;
        moreMenuItems.push(
          `<button type="button" class="variant-btn is-menu-item" data-dl-url="${escapeHtml(mdUrl)}" data-dl-ext=".transcript.md" data-dl-q="transcript" data-dl-video="false">导出带时间戳逐字稿 (.MD)</button>`
        );
      }
      if (item.danmaku_url) {
        moreMenuItems.push(
          `<button type="button" class="variant-btn is-menu-item" data-dl-url="${escapeHtml(item.danmaku_url)}" data-dl-ext=".danmaku.ass" data-dl-q="danmaku" data-dl-video="false">下载 B 站原生弹幕 (.ASS)</button>`
        );
      }

      subTracks.forEach((sub) => {
        moreMenuItems.push(
          `<button type="button" class="variant-btn is-menu-item" data-dl-url="${escapeHtml(sub.download_url)}" data-dl-ext=".${escapeHtml(sub.lang)}.srt" data-dl-q="${escapeHtml(sub.lang)}" data-dl-video="false">下载字幕 · ${escapeHtml(sub.label)}</button>`
        );
      });

      moreMenuItems.push(
        `<button type="button" class="variant-btn is-menu-item" data-action="meta">导出元数据 JSON</button>`
      );

      actionControls.push(
        `<details class="card-more-menu">` +
          `<summary class="variant-btn is-subtle">` +
            `<span>更多</span>` +
            `<svg class="card-more-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>` +
          `</summary>` +
          `<div class="card-more-popover">${moreMenuItems.join("")}</div>` +
        `</details>`
      );

      // Creator Clipping & Format Studio Drawer
      let studioHtml = "";
      if (primaryToken) {
        const subOpts = (item.subtitles || [])
          .filter((s) => s.token)
          .map((s) => `<option value="${escapeHtml(s.token)}">内封软字幕: ${escapeHtml(s.label)}</option>`)
          .join("");
        const chapters = item.chapters || [];
        const chaptersHtml =
          chapters.length > 0
            ? `<div class="chapter-strip">` +
              chapters
                .slice(0, 12)
                .map(
                  (c) =>
                    `<button type="button" class="chapter-chip" data-ch-start="${escapeHtml(formatDuration(c.start_seconds))}" data-ch-end="${escapeHtml(formatDuration(c.end_seconds))}">${escapeHtml(c.title)} (${escapeHtml(formatDuration(c.start_seconds))})</button>`
                )
                .join("") +
              `</div>`
            : "";
        const sbCount = (item.sponsor_segments || []).length;
        const sbHtml =
          sbCount > 0
            ? `<label class="studio-field"><input type="checkbox" class="studio-sb" checked /> 剔除 SponsorBlock 广告段 (${sbCount} 处)</label>`
            : "";

        studioHtml = `
          <div class="studio-drawer" ${item._studioOpen ? "" : "hidden"}>
            ${chaptersHtml}
            <div class="studio-grid">
              <label class="studio-field">
                <span>截取区间</span>
                <input type="text" class="time-input studio-start" placeholder="00:00" value="${escapeHtml(item._clipStart || "")}" />
                <span>~</span>
                <input type="text" class="time-input studio-end" placeholder="${escapeHtml(duration || "结束")}" value="${escapeHtml(item._clipEnd || "")}" />
              </label>
              <label class="studio-field">
                <span>输出格式</span>
                <select class="studio-mode">
                  <option value="h264_mp4">兼容 H.264 视频 (.mp4)</option>
                  <option value="mux_mp4">原流快速封装 (.mp4)</option>
                  <option value="mute_mp4">纯画面静音流 (.mp4)</option>
                  <option value="gif">高清调色板动图 (.gif)</option>
                  <option value="mp3">MP3 320k 含专辑封面 (.mp3)</option>
                  <option value="m4a">M4A 原生音频含封面 (.m4a)</option>
                  <option value="flac">FLAC 无损音乐含封面 (.flac)</option>
                  <option value="wav">WAV 无损剪辑原声 (.wav)</option>
                  <option value="opus">OPUS 高压缩音频 (.opus)</option>
                </select>
              </label>
              ${subOpts ? `<label class="studio-field"><select class="studio-sub"><option value="">不内封字幕</option>${subOpts}</select></label>` : ""}
              ${(item.subtitles || []).filter((s) => s.token).length >= 2 ? `<label class="studio-field"><select class="studio-sub-secondary"><option value="">双语副字幕（可选）</option>${subOpts}</select></label>` : ""}
              ${sbHtml}
              <button type="button" class="primary-btn studio-run-btn" data-action="run-studio">开始处理并下载</button>
              <button type="button" class="secondary-btn studio-run-btn" data-action="run-studio-nas">交由 NAS 离线处理</button>
            </div>
          </div>`;
      }

      let galleryHtml = "";
      if ((item.gallery || []).length > 0) {
        galleryHtml =
          `<div class="gallery-grid">` +
          item.gallery
            .map(
              (g) => `
          <div class="gallery-item">
            <img ${previewSource(g.preview_url)} alt="图集 ${g.index}" loading="lazy" />
            <div class="gallery-actions">
              ${g.live_video_url ? `<button type="button" class="gallery-chip" data-dl-url="${escapeHtml(g.live_video_url)}" data-dl-ext="_live_${g.index}.mp4" data-dl-q="Live" data-dl-video="true">实况</button>` : ""}
              <button type="button" class="gallery-chip" data-dl-url="${escapeHtml(g.download_url)}" data-dl-ext="_${String(g.index).padStart(2, "0")}.jpg" data-dl-q="IMG${g.index}" data-dl-video="false">保存</button>
            </div>
          </div>`
            )
            .join("") +
          `</div>`;
      }

      const showProgress = Boolean(item._progress);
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

      if (item._handedOff) {
        ctrlBtnsHtml = '<button type="button" class="mini-ctrl-btn" data-action="confirm-save">确认已保存</button>';
        if (item._nativeHandoff && item.source_url) {
          ctrlBtnsHtml += '<button type="button" class="mini-ctrl-btn" data-action="refresh-download">失败？刷新链接再下载</button>';
        }
      } else if (item._failed) {
        ctrlBtnsHtml = '<button type="button" class="mini-ctrl-btn" data-action="retry">重试</button>';
      }

      const progressHtml = showProgress
        ? `<div class="progress-wrap">
            <div class="progress-meta">
              <span class="progress-label-text">${escapeHtml(item._progress.label || "")}</span>
              ${ctrlBtnsHtml}
            </div>
            <div class="progress-track">
              <div class="progress-fill${item._completed ? " done" : ""}" style="width:${item._completed ? 100 : item._progress.pct || 20}%"></div>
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
                ${(item.sponsor_segments || []).length > 0 ? `<span class="archive-pill">SponsorBlock ${(item.sponsor_segments || []).length}段</span>` : ""}
                ${item.already_downloaded && !item._completed ? `<span class="archive-pill">已下载过</span>` : ""}
                ${item._completed ? `<span class="status-pill">已完成</span>` : ""}
              </div>
              <button type="button" class="remove-btn" data-action="remove" title="移除任务" aria-label="移除任务">✕</button>
            </div>
            <h3 class="task-title">${escapeHtml(item.title)}</h3>
            <div class="task-author">${escapeHtml(item.author)}${item.author_handle ? ` · ${escapeHtml(item.author_handle)}` : ""}</div>
            <div class="variant-row">${actionControls.join("")}</div>
            ${studioHtml}
            ${progressHtml}
          </div>
        </div>
        ${galleryHtml}
      `;

      card.querySelector('[data-action="remove"]').addEventListener("click", () =>
        cancelDownload(item, { remove: true }));

      const formatSelect = card.querySelector('[data-action="select-format"]');
      if (formatSelect) {
        formatSelect.addEventListener("change", () => {
          item._selectedChoiceIdx = Number(formatSelect.value);
          if (item._completed) {
            item._completed = false;
            item._progress = null;
          }
          saveQueue(item);
          renderQueue();
        });
      }

      const moreDetails = card.querySelector(".card-more-menu");
      const closeMoreMenu = () => {
        if (moreDetails) moreDetails.open = false;
      };

      const confirm = card.querySelector('[data-action="confirm-save"]');
      if (confirm) confirm.addEventListener("click", () => confirmSaved(item, confirm));
      card.querySelector('[data-action="refresh-download"]')?.addEventListener("click", () => {
        item._refreshRequested = true;
        resumeDownload(item);
      });
      const retry = card.querySelector('[data-action="retry"]');
      if (retry) retry.addEventListener("click", () => resumeDownload(item));
      const pauseBtn = card.querySelector('[data-action="pause"]');
      if (pauseBtn) pauseBtn.addEventListener("click", () => pauseDownload(item));
      const resumeBtn = card.querySelector('[data-action="resume"]');
      if (resumeBtn) resumeBtn.addEventListener("click", () => resumeDownload(item));
      const cancelBtn = card.querySelector('[data-action="cancel"]');
      if (cancelBtn) cancelBtn.addEventListener("click", () => cancelDownload(item));

      const metaBtn = card.querySelector('[data-action="meta"]');
      if (metaBtn) {
        metaBtn.addEventListener("click", () => {
          closeMoreMenu();
          exportMetadataJson(item);
        });
      }

      const saveNasBtn = card.querySelector('[data-action="save-nas"]');
      if (saveNasBtn) {
        saveNasBtn.addEventListener("click", async () => {
          saveNasBtn.disabled = true;
          try {
            const isGalleryOnly = item.media_kind === "gallery" && !activeChoiceToken;
            const nasMode = isGalleryOnly
              ? "gallery"
              : (state.forceH264 && choices[activeIdx]?.isVideo ? "h264_mp4" : "direct");
            const resp = await apiFetch("/api/v1/nas/save", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                token: activeChoiceToken || null,
                task_id: item.task_id,
                url: activeChoiceToken ? null : item.source_url,
                mode: nasMode,
                naming_template: state.namingTemplate.includes("/")
                  ? state.namingTemplate
                  : `{platform}/{author}/${state.namingTemplate}`,
                include_nfo: true,
                include_cover: true,
                include_subtitles: true,
                include_danmaku: true,
              }),
            });
            const data = await readJsonSafe(resp);
            if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
            toast(`已加入 NAS 离线归档队列：${item.title}`, "success");
          } catch (err) {
            toast(`NAS 入队失败：${err.message}`, "error");
          } finally {
            saveNasBtn.disabled = false;
          }
        });
      }

      const toggleStudioBtn = card.querySelector('[data-action="toggle-studio"]');
      if (toggleStudioBtn) {
        toggleStudioBtn.addEventListener("click", () => {
          closeMoreMenu();
          item._studioOpen = !item._studioOpen;
          const drawer = card.querySelector(".studio-drawer");
          if (drawer) drawer.hidden = !item._studioOpen;
        });
      }

      card.querySelectorAll("[data-ch-start]").forEach((chip) => {
        chip.addEventListener("click", () => {
          const stIn = card.querySelector(".studio-start");
          const edIn = card.querySelector(".studio-end");
          if (stIn) stIn.value = chip.getAttribute("data-ch-start") || "";
          if (edIn) edIn.value = chip.getAttribute("data-ch-end") || "";
        });
      });

      const studioMode = card.querySelector(".studio-mode");
      const studioSub = card.querySelector(".studio-sub");
      const studioSubSec = card.querySelector(".studio-sub-secondary");
      studioMode?.addEventListener("change", () => {
        if (!studioSub) return;
        const disabled = !MODE_EXT_MAP[studioMode.value]?.endsWith(".mp4");
        studioSub.disabled = disabled;
        if (disabled) studioSub.value = "";
        if (studioSubSec) {
          studioSubSec.disabled = disabled;
          if (disabled) studioSubSec.value = "";
        }
      });
      const collectStudioPayload = () => {
        const stVal = (card.querySelector(".studio-start")?.value || "").trim();
        const edVal = (card.querySelector(".studio-end")?.value || "").trim();
        const modeVal = card.querySelector(".studio-mode")?.value || "h264_mp4";
        const subTok = MODE_EXT_MAP[modeVal]?.endsWith(".mp4") ? studioSub?.value : null;
        const subSecTok = MODE_EXT_MAP[modeVal]?.endsWith(".mp4") && subTok ? studioSubSec?.value : null;
        const rmSb = Boolean(card.querySelector(".studio-sb")?.checked);

        const parseTimeSec = (t) => {
          if (!t) return null;
          if (!/^\d+(?::\d{1,2}){0,2}(?:\.\d{1,3})?$/.test(t)) return NaN;
          return t.split(":").reduce((acc, part) => acc * 60 + Number(part), 0);
        };
        const stSec = parseTimeSec(stVal);
        const edSec = parseTimeSec(edVal);
        if (Number.isNaN(stSec) || Number.isNaN(edSec)) {
          toast("时间格式无效，请使用 MM:SS 或 HH:MM:SS（如 00:10 ~ 00:35）", "error");
          return null;
        }
        if (stSec !== null && edSec !== null && edSec <= stSec) {
          toast("截取结束时间必须大于开始时间", "error");
          return null;
        }

        item._clipStart = stVal;
        item._clipEnd = edVal;

        const ext = MODE_EXT_MAP[modeVal] || ".mp4";
        const clipLabel = stVal || edVal ? `${stVal || "0"}_${edVal || "end"}` : modeVal.toUpperCase();
        const fname = formatFilename(item, ext, clipLabel);
        return {
          modeVal,
          fname,
          jobPayload: {
            token: primaryToken,
            mode: modeVal,
            filename: fname,
            start_time: stVal || null,
            end_time: edVal || null,
            subtitle_token: subTok || null,
            secondary_subtitle_token: subSecTok && subSecTok !== subTok ? subSecTok : null,
            remove_sponsor: rmSb,
            sponsor_segments: rmSb ? item.sponsor_segments || [] : [],
            use_aria2: true,
          },
        };
      };
      const runStudioBtn = card.querySelector('[data-action="run-studio"]');
      if (runStudioBtn && primaryToken) {
        runStudioBtn.addEventListener("click", () => {
          const built = collectStudioPayload();
          if (!built) return;
          enqueueDownload(item, primaryVideoVar.url, built.fname, {
            isVideo: !["mp3", "m4a", "flac", "wav", "opus", "gif"].includes(built.modeVal),
            jobPayload: built.jobPayload,
          });
        });
      }
      const runStudioNasBtn = card.querySelector('[data-action="run-studio-nas"]');
      if (runStudioNasBtn && primaryToken) {
        runStudioNasBtn.addEventListener("click", async () => {
          const built = collectStudioPayload();
          if (!built) return;
          runStudioNasBtn.disabled = true;
          try {
            const r = await apiFetch("/api/v1/nas/save", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                ...built.jobPayload,
                task_id: item.task_id,
                naming_template: state.namingTemplate.includes("/")
                  ? state.namingTemplate
                  : `{platform}/{author}/${state.namingTemplate}`,
                include_nfo: true,
                include_cover: true,
                include_subtitles: true,
                include_danmaku: true,
              }),
            });
            const d = await readJsonSafe(r);
            if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
            toast(`已交由 NAS 离线转码归档：${item.title}`, "success");
          } catch (err) {
            toast(`NAS 入队失败：${err.message}`, "error");
          } finally {
            runStudioNasBtn.disabled = false;
          }
        });
      }

      card.querySelectorAll("[data-dl-url]").forEach((btn) => {
        btn.addEventListener("click", () => {
          closeMoreMenu();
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

      if (stopping.has(item)) {
        card.setAttribute("aria-busy", "true");
        card.querySelectorAll("button, input, select").forEach(control => { control.disabled = true; });
      }
      queueList.appendChild(card);
      card.querySelectorAll("img[data-preview]").forEach(showPreview);
    }
  }

  async function refreshHealth() {
    try {
      const resp = await fetch("/api/v1/health");
      const data = await resp.json();
      state.lastHealth = data;
      const hwBit = data.hwaccel_available && data.hwaccel_encoder ? ` · 硬件加速 ${data.hwaccel_encoder}` : "";
      engineStatus.textContent = (data.auth_required ? "服务已连接 · 密钥保护" : "服务已连接") + hwBit;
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
      const resp = await apiFetch("/api/v1/clients/info");
      const data = await readJsonSafe(resp);
      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
      const rows = [];

      if (data.browser_extension) {
        rows.push(`
          <div class="client-row">
            <div class="client-info">
              <h4>Chrome / Edge 浏览器扩展 (Manifest V3 · v3.6.1)</h4>
              <p>${escapeHtml((data.browser_extension.features || []).join(" · "))}</p>
              <span class="client-meta">解压后在 chrome://extensions 开启开发者模式「加载已解压的扩展程序」</span>
            </div>
            ${
              data.browser_extension.ready
                ? `<a class="primary-btn client-link-btn" href="${escapeHtml(localPath(data.browser_extension.download_url))}" download="omnidown-browser-extension.zip">下载扩展 ZIP</a>`
                : `<span class="plat-chip">未就绪</span>`
            }
          </div>`);
      }

      rows.push(`
        <div class="client-row">
          <div class="client-info">
            <h4>Android 原生安装包 (.apk)</h4>
            <p>${escapeHtml((data.android.features || []).join(" · "))}</p>
            <span class="client-meta">${data.android.ready ? `已就绪 · ${data.android.size_mb} MB` : "等待构建完成"}</span>
          </div>
          ${
            data.android.ready
              ? `<a class="primary-btn client-link-btn" href="${escapeHtml(localPath(data.android.download_url))}" download="omnidown-android.apk">下载 APK</a>`
              : `<span class="plat-chip">构建中</span>`
          }
        </div>`);

      rows.push(`
        <div class="client-row">
          <div class="client-info">
            <h4>macOS 桌面端 (.dmg + 内嵌 FFmpeg/Sidecar)</h4>
            <p>${escapeHtml(data.macos.note)}</p>
            <span class="client-meta">${escapeHtml(data.macos.filename)}</span>
          </div>
          <a class="secondary-btn client-link-btn" href="${escapeHtml(data.macos.actions_url)}" target="_blank" rel="noopener">GitHub 构建产物</a>
        </div>`);

      rows.push(`
        <div class="client-row">
          <div class="client-info">
            <h4>Windows 桌面端 (x64 + 内嵌 FFmpeg/Sidecar)</h4>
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
      for (const link of body.querySelectorAll("a[download]")) {
        link.addEventListener("click", event => {
          event.preventDefault();
          nativeHandoff(link.href, link.download).catch(e => toast(e.message, "error"));
        });
      }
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

  async function refreshEngineMetaInPrefs() {
    const el = $("engine-detail-meta");
    if (!el) return;
    const applyFallback = () => {
      if (state.lastHealth) {
        const h = state.lastHealth;
        el.textContent = `yt-dlp ${h.yt_dlp_version}${h.yt_dlp_hot_patched ? " (热更)" : ""} · 已去重账本 ${h.archive_count || 0} 条`;
      }
    };
    try {
      const resp = await apiFetch("/api/v1/system/engine");
      if (!resp.ok) {
        applyFallback();
        return;
      }
      const d = await readJsonSafe(resp);
      el.textContent = `yt-dlp ${d.yt_dlp_version} · 去重记录 ${d.archive_count} 条 · 临时缓存 ${d.temp_cache_mb} MB`;
      const probe = await apiFetch("/api/v1/system/diagnostics");
      if (probe.ok) {
        const diag = await probe.json();
        const dnsMap = {
          ok: { text: "DNS 抽检正常", cls: "diag-ok" },
          fake_ip: { text: "Fake-IP 代理 DNS（已放行）", cls: "diag-ok" },
          reserved: { text: "域名解析到保留地址，请检查 DNS 或代理", cls: "diag-warn" },
          unavailable: { text: "DNS 抽检失败", cls: "diag-warn" },
        };
        const dnsInfo = dnsMap[diag.dns] || { text: "未检查 DNS", cls: "" };
        const items = [
          dnsInfo,
          diag.proxy_configured ? { text: "出站代理已配置", cls: "diag-ok" } : null,
          diag.fake_ip_allowed && diag.dns !== "fake_ip" ? { text: "Fake-IP 已允许", cls: "diag-ok" } : null,
          diag.ffmpeg_available
            ? { text: diag.hwaccel_available ? `FFmpeg + ${diag.hwaccel_encoder}` : "FFmpeg 可用", cls: "diag-ok" }
            : { text: "缺少 FFmpeg，无法转码", cls: "diag-warn" },
          { text: diag.ffprobe_available ? "FFprobe 可用" : "使用 FFmpeg 检查成片", cls: "" },
          { text: diag.aria2_available ? "aria2 可用" : "未安装 aria2", cls: "" },
          { text: diag.chromium_available ? "深度嗅探浏览器可用" : "深度嗅探浏览器不可用，可安装 Chrome 或 Edge，也可使用扩展", cls: diag.chromium_available ? "diag-ok" : "diag-warn" },
          diag.js_runtime_available
            ? (diag.js_solver_available === false
                ? { text: "脚本运行环境可用（缺少 yt-dlp-ejs 求解器）", cls: "diag-warn" }
                : { text: "脚本运行环境 · 可用", cls: "diag-ok" })
            : { text: "缺少脚本运行环境，YouTube 可能无法解析", cls: "diag-warn" },
        ].filter(Boolean);
        const baseText = `yt-dlp ${d.yt_dlp_version} · 去重记录 ${d.archive_count} 条 · 临时缓存 ${d.temp_cache_mb} MB`;
        el.innerHTML =
          escapeHtml(baseText) +
          " · " +
          items
            .map((item) =>
              item.cls
                ? `<span class="${item.cls}">${escapeHtml(item.text)}</span>`
                : escapeHtml(item.text)
            )
            .join(" · ");
      }
    } catch (_) {
      applyFallback();
    }
  }

  function openPrefsModal() {
    const fields = $("site-preset-fields");
    fields.replaceChildren();
    for (const [site, title] of Object.entries(sites)) {
      const row = document.createElement('label');
      const select = document.createElement('select');
      select.dataset.sitePreset = site;
      select.add(new Option('跟随全局', ''));
      for (const [value, label] of Object.entries(presetLabels)) select.add(new Option(label, value));
      select.value = state.sitePresets[site] ?? '';
      row.append(title, select);
      fields.append(row);
    }
    $("input-naming-tpl").value = state.namingTemplate;
    $("input-api-key").value = state.apiKey;
    if ($("chk-auto-uge")) $("chk-auto-uge").checked = Boolean(state.autoUgeFallback);
    updateNamingPreview();
    document.querySelectorAll("#concurrency-group .seg-btn").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.conc) === state.maxConcurrency);
    });
    document.querySelectorAll("#threshold-group .seg-btn").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.thresh) === state.largeFileMb);
    });
    $("modal-prefs").hidden = false;
    refreshEngineMetaInPrefs();
  }

  async function openCookiesModal() {
    const modal = $("modal-cookies");
    const body = $("cookies-body");
    modal.hidden = false;
    body.innerHTML = `<p class="loading-copy">读取 Cookie 与本机浏览器配置中…</p>`;
    try {
      const resp = await apiFetch("/api/v1/settings/cookies");
      const data = await readJsonSafe(resp);
      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
      const browsers = data.local_browsers || [];
      const browserBtns = browsers
        .map(
          (b) =>
            `<button type="button" class="${b.detected ? "secondary-btn" : "ghost-btn"}" data-import-browser="${escapeHtml(b.id)}">${escapeHtml(b.label)}${b.detected ? " (已检测)" : ""}</button>`
        )
        .join("");

      const browserCard = `
        <div class="cookie-item">
          <div class="cookie-head">
            <strong>从本机桌面浏览器一键导入登录态</strong>
            <span class="cookie-status">仅同步下列站点，不支持保存通用 Cookie</span>
          </div>
          <div class="pref-actions-row cookie-browser-row">
            ${browserBtns}
          </div>
        </div>`;

      const labels = {
        twitter_x: "X / Twitter (x.com)",
        douyin: "抖音 (douyin.com)",
        xiaohongshu: "小红书 (xiaohongshu.com)",
        bilibili: "哔哩哔哩 (bilibili.com)",
        kuaishou: "快手 (kuaishou.com)",
        weibo: "微博 (weibo.com / m.weibo.cn)",
        youtube: "YouTube (youtube.com)",
        weixin: "微信 / 公众号 (mp.weixin.qq.com)",
      };

      const slotsHtml = Object.entries(labels)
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

      body.innerHTML = browserCard + slotsHtml;

      body.querySelectorAll("[data-import-browser]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const bid = btn.getAttribute("data-import-browser");
          btn.disabled = true;
          toast(`正在读取本机 ${bid} 浏览器登录 Cookie…`, "info");
          try {
            const r = await apiFetch("/api/v1/settings/browser-cookies/import", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ browser: bid }),
            });
            const res = await r.json();
            if (!r.ok) throw new Error(res.detail || "导入失败");
            toast(`成功从 ${bid} 同步 ${res.total_platforms_imported} 个平台登录态`, "success");
            openCookiesModal();
          } catch (err) {
            toast(err.message, "error");
          } finally {
            btn.disabled = false;
          }
        });
      });

      body.querySelectorAll("[data-save-cookie]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const plat = btn.getAttribute("data-save-cookie");
          const input = btn.closest(".cookie-item").querySelector("input");
          const val = (input.value || "").trim();
          if (!val) {
            toast("请输入 Cookie 内容", "error");
            return;
          }
          const r = await apiFetch("/api/v1/settings/cookies", {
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
          const r = await apiFetch(`/api/v1/settings/cookies/${plat}`, { method: "DELETE" });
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
    $("queue-search").addEventListener("input", renderQueue);
    $("btn-subscriptions").addEventListener("click", () => {
      if (!window.OmniSubscriptions) return toast("订阅面板未加载，请刷新页面", "error");
      const modal = $("modal-subscriptions");
      modal.hidden = false;
      window.OmniSubscriptions.mount({
        root: $("subscriptions-root"), apiFetch, toast,
        onExtract: async urls => {
          modal.hidden = true;
          await runExtract(urls.join("\n"), new Set(urls), {fromSubscription: true});
        },
      });
      modal.querySelector("input")?.focus();
    });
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

    $("btn-retry-failed").addEventListener("click", () => {
      state.items.filter(it => it._failed).forEach(resumeDownload);
    });
    $("btn-resume-all").addEventListener("click", () => {
      state.items.filter(it => it._progress?.paused).forEach(resumeDownload);
    });
    $("btn-clear-history").addEventListener("click", async () => {
      const remove = state.items.filter(isCompletedHistory);
      if (!remove.length || !await saveQueue(null, { remove, historyOnly: true })) return;
      renderQueue();
      toast("已清空已完成记录", "info");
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
      renderQueue();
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
    $("btn-open-nas")?.addEventListener("click", openNasModal);

    // Preferences & Engine Hot-Update interactions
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

    $("btn-hot-update-ytdlp").addEventListener("click", async () => {
      const btn = $("btn-hot-update-ytdlp");
      btn.disabled = true;
      btn.textContent = "正在检查并热更新…";
      try {
        const resp = await apiFetch("/api/v1/system/update-ytdlp", { method: "POST" });
        const d = await resp.json();
        if (!resp.ok) throw new Error(d.detail || "热更新失败");
        toast(d.message || "内核检查完成", "success");
        await refreshEngineMetaInPrefs();
        await refreshHealth();
      } catch (err) {
        toast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "在线热更新 yt-dlp 内核";
      }
    });

    document.addEventListener("click", (e) => {
      document.querySelectorAll(".card-more-menu[open]").forEach((menu) => {
        if (!menu.contains(e.target)) {
          menu.open = false;
        }
      });
    });

    $("btn-clear-archive").addEventListener("click", async () => {
      const r = await apiFetch("/api/v1/archive", { method: "DELETE" });
      if (r.ok) {
        toast("已清空 SQLite 已下载去重账本", "info");
        refreshEngineMetaInPrefs();
      }
    });

    $("btn-cleanup-cache").addEventListener("click", async () => {
      const r = await apiFetch("/api/v1/system/cleanup-cache", { method: "POST" });
      if (r.ok) {
        toast("已清理服务端临时转码缓存", "success");
        refreshEngineMetaInPrefs();
      }
    });

    $("btn-save-prefs").addEventListener("click", () => {
      for (const select of $("site-preset-fields").querySelectorAll('select')) {
        const site = select.dataset.sitePreset;
        if (Object.hasOwn(sites, site) && Object.hasOwn(presetLabels, select.value)) {
          state.sitePresets[site] = select.value;
        } else {
          delete state.sitePresets[site];
        }
      }
      state.namingTemplate = ($("input-naming-tpl").value || "{author}_{title}").trim();
      state.apiKey = ($("input-api-key").value || "").trim();
      if ($("chk-auto-uge")) state.autoUgeFallback = Boolean($("chk-auto-uge").checked);
      renderQueue();
      const activeConc = document.querySelector("#concurrency-group .seg-btn.active");
      if (activeConc) state.maxConcurrency = Number(activeConc.dataset.conc);
      const activeThresh = document.querySelector("#threshold-group .seg-btn.active");
      if (activeThresh) state.largeFileMb = Number(activeThresh.dataset.thresh);
      savePrefs();
      $("modal-prefs").hidden = true;
      pumpWaitQueue();
      refreshHealth().finally(() => connectEventStream());
      toast("偏好设置与访问密钥已生效", "success");
    });

    // Playlist / Profile modal interactions
    $("btn-pl-all").addEventListener("click", () => {
      state.playlistEntries.forEach((e) => {
        e.selected = e.explicit = true;
      });
      renderPlaylistModalEntries();
    });
    $("btn-pl-invert").addEventListener("click", () => {
      state.playlistEntries.forEach((e) => {
        e.selected = e.explicit = !e.selected;
      });
      renderPlaylistModalEntries();
    });
    $("btn-pl-skip-done").addEventListener("click", () => {
      state.playlistEntries.forEach((e) => {
        e.selected = !e.already_downloaded;
        e.explicit = false;
      });
      renderPlaylistModalEntries();
      toast("已自动跳过历史已下载作品", "info");
    });
    $("btn-pl-confirm").addEventListener("click", () => {
      const urls = state.playlistEntries.filter((e) => e.selected).map((e) => e.url);
      $("modal-playlist").hidden = true;
      if (urls.length > 0) {
        const reselected = new Set(state.playlistEntries.filter(e => e.selected && e.explicit).map(e => e.url));
        runExtract(urls.join("\n"), reselected);
      }
    });

    function closeModalById(id) {
      const target = $(id);
      if (!target) return;
      target.hidden = true;
      if (id === "modal-nas" && nasController) {
        nasController.destroy?.();
        nasController = null;
      }
    }

    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => {
        closeModalById(btn.dataset.close);
      });
    });

    document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) closeModalById(backdrop.id);
      });
    });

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
    const params = new URLSearchParams(location.hash.startsWith("#url=") ? location.hash.slice(1) : location.search);
    if (params.get("demo") === "1") {
      if (!state.items.some((x) => x.task_id === "demo_v34")) {
        state.items.unshift({
          task_id: "demo_v34",
          platform: "douyin",
          platform_label: "抖音",
          title: "山川云海延时摄影 4K HDR 无水印原片",
          author: "视觉行者",
          author_handle: "@visual_walker",
          duration_seconds: 24,
          media_kind: "video",
          already_downloaded: false,
          audio_extract_url: "/api/v1/audio?token=demo",
          gif_convert_url: "/api/v1/gif?token=demo",
          variants: [
            {
              id: "v1080",
              label: "1080p MP4",
              format: "mp4",
              quality: "1080p",
              filesize: 18450000,
              is_audio_only: false,
              download_url: "/api/v1/stream?token=demo",
            },
            {
              id: "v720",
              label: "720p MP4",
              format: "mp4",
              quality: "720p",
              filesize: 9200000,
              is_audio_only: false,
              download_url: "/api/v1/stream?token=demo2",
            },
          ],
          subtitles: [
            { lang: "zh-CN", label: "中文 SRT", download_url: "/api/v1/subtitle?token=sub1" },
          ],
        });
        renderQueue();
      }
      return;
    }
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

  let nasController = null;
  let sseController = null;
  let sseReconnectTimer = null;
  let sseBackoffMs = 2000;

  function openNasModal() {
    const modal = $("modal-nas");
    const root = $("nas-root");
    if (!modal || !root || !window.OmniNas) return;
    if (nasController) {
      nasController.destroy?.();
      nasController = null;
    }
    modal.hidden = false;
    nasController = window.OmniNas.mount({
      root,
      apiFetch,
      nativeHandoff,
      getApiKey: () => state.apiKey,
      getNamingTemplate: () =>
        state.namingTemplate.includes("/")
          ? state.namingTemplate
          : `{platform}/{author}/${state.namingTemplate}`,
      toast,
    });
  }

  async function handleSseMessage(eventType, rawData) {
    try {
      const data = JSON.parse(rawData || "{}");
      if (eventType === "ready") {
        sseBackoffMs = 2000;
      } else if (eventType === "queue_push") {
        const item = data.item;
        if (!item || !item.task_id) return;
        if (!state.items.some((x) => x.task_id === item.task_id)) {
          item._serverArchive = true;
          state.items.unshift(item);
          await saveQueue(item);
          renderQueue();
          toast(`收到推送任务：${item.title || item.task_id}`, "success");
        }
      } else if (eventType === "nas_update") {
        nasController?.onNasEvent?.(data);
        if (data.status === "completed") {
          toast(`NAS 归档完成：${data.title}`, "success");
        }
      } else if (eventType === "nas_deleted") {
        nasController?.onNasDeleted?.(data.id);
      } else if (eventType === "subscription_update") {
        if (data.added > 0) {
          toast(`订阅发现 ${data.added} 个新作品${data.auto_nas ? "（已自动加入 NAS 离线队列）" : ""}`, "info");
        }
      }
    } catch (_) {}
  }

  async function connectEventStream() {
    if (sseReconnectTimer) {
      clearTimeout(sseReconnectTimer);
      sseReconnectTimer = null;
    }
    if (sseController) {
      sseController.abort();
      sseController = null;
    }
    if (state.lastHealth?.auth_required && !state.apiKey) return;
    const controller = new AbortController();
    sseController = controller;
    let shouldRetry = true;
    try {
      const hdrs = { Accept: "text/event-stream" };
      if (state.apiKey) hdrs["X-OmniDown-Key"] = state.apiKey;
      const resp = await fetch("/api/v1/events", {
        headers: hdrs,
        signal: controller.signal,
        cache: "no-store",
      });
      if (resp.status === 401 || resp.status === 403) {
        shouldRetry = false;
        return;
      }
      if (!resp.ok || !resp.body) return;
      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
        let splitIdx;
        while ((splitIdx = buffer.indexOf("\n\n")) !== -1) {
          const frame = buffer.slice(0, splitIdx);
          buffer = buffer.slice(splitIdx + 2);
          let evName = "message";
          const dataLines = [];
          for (const line of frame.split("\n")) {
            if (line.startsWith("event:")) evName = line.slice(6).trim();
            else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
          }
          if (dataLines.length) {
            await handleSseMessage(evName, dataLines.join("\n"));
          }
        }
      }
    } catch (err) {
      if (err && err.name === "AbortError") shouldRetry = false;
    } finally {
      if (sseController === controller) {
        sseController = null;
        if (shouldRetry && !controller.signal.aborted) {
          const delay = sseBackoffMs;
          sseBackoffMs = Math.min(30000, Math.round(sseBackoffMs * 1.8));
          sseReconnectTimer = setTimeout(() => {
            if (!sseController) connectEventStream();
          }, delay);
        }
      }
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
  refreshHealth().finally(() => connectEventStream());
  handleShareTargetParams();
  registerSW();
})();

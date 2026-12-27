/* OmniDown Web / PWA Client */
(() => {
  "use strict";

  const STORAGE_KEY = "omnidown_queue_v1";
  const PREFS_KEY = "omnidown_prefs_v1";
  const SAMPLE_SHARE_TEXT =
    "https://x.com/CTVJLaidlaw/status/1600649710662213632";

  const state = {
    items: [],
    filter: "all",
    preset: "best",
    autoDownload: false,
    theme: "dark",
    deferredInstallPrompt: null,
    dragDepth: 0,
    busyCount: 0,
  };

  // DOM helpers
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
        })
      );
    } catch (_) {}
  }

  function loadQueue() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return;
      const list = JSON.parse(raw);
      if (Array.isArray(list)) {
        state.items = list.filter((it) => it && !it._skeleton);
      }
    } catch (_) {}
  }

  function saveQueue() {
    try {
      const persist = state.items.filter((it) => !it._skeleton).slice(0, 60);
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
    }, 3200);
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
    document.querySelectorAll(".seg-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.preset === state.preset);
    });
    $("toggle-auto-download").checked = state.autoDownload;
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

  function guessDownloadName(item, suffix = ".mp4") {
    const clean = (item.title || "omnidown_media")
      .replace(/[\\/:*?"<>|\r\n\t]+/g, "_")
      .trim()
      .slice(0, 60);
    return `${clean || "omnidown_media"}${suffix}`;
  }

  function pickDefaultDownload(item) {
    if (state.preset === "audio") {
      if (item.audio_extract_url) {
        return { url: item.audio_extract_url, name: guessDownloadName(item, ".mp3") };
      }
      const audioVar = (item.variants || []).find((v) => v.is_audio_only);
      if (audioVar) return { url: audioVar.download_url, name: guessDownloadName(item, `.${audioVar.format}`) };
    }
    if (item.media_kind === "gallery" && item.zip_download_url) {
      return { url: item.zip_download_url, name: guessDownloadName(item, "_gallery.zip") };
    }
    if (item.variants && item.variants.length > 0) {
      const vid = item.variants.find((v) => !v.is_audio_only) || item.variants[0];
      return { url: vid.download_url, name: guessDownloadName(item, `.${vid.format || "mp4"}`) };
    }
    if (item.zip_download_url) {
      return { url: item.zip_download_url, name: guessDownloadName(item, "_gallery.zip") };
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
      extractor_engine: item.extractor_engine,
      created_at: item.created_at,
      raw_metadata: item.raw_metadata,
    };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    const blobUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = blobUrl;
    a.download = guessDownloadName(item, ".json");
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 5000);
    toast("已导出元数据 JSON", "success");
  }

  async function triggerStreamDownload(item, url, filename) {
    item._progress = { active: true, pct: 0, label: "连接流媒体…" };
    renderQueue();
    try {
      const resp = await fetch(url);
      if (!resp.ok) {
        throw new Error(`HTTP ${resp.status}`);
      }
      const total = Number(resp.headers.get("content-length") || 0);
      if (!resp.body) {
        const blob = await resp.blob();
        saveBlob(blob, filename);
      } else {
        const reader = resp.body.getReader();
        const chunks = [];
        let received = 0;
        const startTs = performance.now();
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          chunks.push(value);
          received += value.byteLength;
          const elapsed = Math.max((performance.now() - startTs) / 1000, 0.1);
          const speed = received / elapsed;
          const pct = total > 0 ? Math.min(100, Math.round((received / total) * 100)) : 0;
          item._progress = {
            active: true,
            pct,
            label: total
              ? `${pct}% · ${formatBytes(received)} / ${formatBytes(total)} · ${formatBytes(speed)}/s`
              : `已接收 ${formatBytes(received)} · ${formatBytes(speed)}/s`,
          };
          updateProgressDOM(item);
        }
        const contentType = resp.headers.get("content-type") || "application/octet-stream";
        const blob = new Blob(chunks, { type: contentType });
        saveBlob(blob, filename);
      }
      item._completed = true;
      item._progress = { active: false, pct: 100, label: "下载完成" };
      saveQueue();
      renderQueue();
      toast(`已完成下载：${filename}`, "success");
    } catch (err) {
      // Fallback to direct anchor download (useful when browser streaming is interrupted)
      item._progress = { active: false, pct: 0, label: "" };
      renderQueue();
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      toast(`已交由浏览器直接下载（${err.message}）`, "info");
    }
  }

  function saveBlob(blob, filename) {
    const objectUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objectUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 15000);
  }

  function updateProgressDOM(item) {
    const card = queueList.querySelector(`[data-task-id="${item.task_id}"]`);
    if (!card || !item._progress) return;
    const fill = card.querySelector(".progress-fill");
    const label = card.querySelector(".progress-label-text");
    if (fill) {
      fill.style.width = `${item._progress.pct || 25}%`;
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
        body: JSON.stringify({ text, quality_preset: state.preset }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.detail || `解析失败 (HTTP ${resp.status})`);
      }

      // Remove skeleton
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
            if (target) triggerStreamDownload(media, target.url, target.name);
          }
        }
      } else if (addedErrors.length > 0) {
        toast("解析未成功，请查看卡片提示", "error");
      }
    } catch (err) {
      state.items = state.items.filter((x) => x.task_id !== skelId);
      state.items.unshift({
        task_id: `err_${Date.now()}`,
        _error: true,
        platform: "universal",
        source_url: text.slice(0, 120),
        error: err.message,
        hint: "请检查链接格式或确认后端服务正常运行。",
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

    // Clear previous cards except empty placeholder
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
            <span class="plat-badge ${escapeHtml(item.platform)}">解析失败</span>
            <button type="button" class="remove-btn" data-action="remove" aria-label="移除">✕</button>
          </div>
          <p class="error-title">${escapeHtml(item.error)}</p>
          <div class="error-url">${escapeHtml(item.source_url)}</div>
          ${item.hint ? `<p class="error-hint">${escapeHtml(item.hint)}</p>` : ""}
        `;
        card.querySelector('[data-action="remove"]').addEventListener("click", () => {
          state.items = state.items.filter((x) => x.task_id !== item.task_id);
          renderQueue();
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
          `<button type="button" class="variant-btn${isPrimary ? " is-primary" : ""}" data-dl-url="${escapeHtml(v.download_url)}" data-dl-ext=".${escapeHtml(v.format || "mp4")}">↓ ${escapeHtml(v.label)}${escapeHtml(sz)}</button>`
        );
      });

      if (item.audio_extract_url && !(item.variants || []).some((v) => v.format === "mp3")) {
        const isPrimary = state.preset === "audio";
        variantButtons.push(
          `<button type="button" class="variant-btn${isPrimary ? " is-primary" : ""}" data-dl-url="${escapeHtml(item.audio_extract_url)}" data-dl-ext=".mp3">♪ 提取 MP3</button>`
        );
      }

      if (item.zip_download_url && (item.gallery || []).length > 0) {
        variantButtons.push(
          `<button type="button" class="variant-btn is-primary" data-dl-url="${escapeHtml(item.zip_download_url)}" data-dl-ext="_gallery.zip">打包 ZIP (${item.gallery.length})</button>`
        );
      }

      variantButtons.push(
        `<button type="button" class="variant-btn is-subtle" data-action="meta">导出 JSON</button>`
      );

      let galleryHtml = "";
      if ((item.gallery || []).length > 0) {
        galleryHtml = `<div class="gallery-grid">` + item.gallery.map((g) => `
          <div class="gallery-item">
            <img src="${escapeHtml(g.preview_url)}" alt="图集 ${g.index}" loading="lazy" />
            <div class="gallery-actions">
              ${g.live_video_url ? `<button type="button" class="gallery-chip" data-dl-url="${escapeHtml(g.live_video_url)}" data-dl-ext="_live_${g.index}.mp4">实况</button>` : ""}
              <button type="button" class="gallery-chip" data-dl-url="${escapeHtml(g.download_url)}" data-dl-ext="_${String(g.index).padStart(2, "0")}.jpg">保存</button>
            </div>
          </div>`).join("") + `</div>`;
      }

      const showProgress = item._progress && (item._progress.active || item._completed);
      const progressHtml = showProgress
        ? `<div class="progress-wrap">
            <div class="progress-meta">
              <span class="progress-label-text">${escapeHtml(item._progress.label || "")}</span>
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
        state.items = state.items.filter((x) => x.task_id !== item.task_id);
        saveQueue();
        renderQueue();
      });

      const metaBtn = card.querySelector('[data-action="meta"]');
      if (metaBtn) metaBtn.addEventListener("click", () => exportMetadataJson(item));

      card.querySelectorAll("[data-dl-url]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const dlUrl = btn.getAttribute("data-dl-url");
          const ext = btn.getAttribute("data-dl-ext") || ".mp4";
          triggerStreamDownload(item, dlUrl, guessDownloadName(item, ext));
        });
      });

      queueList.appendChild(card);
    }
  }

  async function refreshHealth() {
    try {
      const resp = await fetch("/api/v1/health");
      const data = await resp.json();
      engineStatus.textContent = `引擎就绪 · yt-dlp ${data.yt_dlp_version}${data.ffmpeg_available ? " · FFmpeg" : ""}`;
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
          <a class="secondary-btn client-link-btn" href="${escapeHtml(data.macos.release_url)}" target="_blank" rel="noopener">GitHub Releases</a>
        </div>`);

      rows.push(`
        <div class="client-row">
          <div class="client-info">
            <h4>Windows 桌面端 (x64)</h4>
            <p>${escapeHtml(data.windows.note)}</p>
            <span class="client-meta">${escapeHtml(data.windows.filename)}</span>
          </div>
          <a class="secondary-btn client-link-btn" href="${escapeHtml(data.windows.release_url)}" target="_blank" rel="noopener">GitHub Releases</a>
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
        universal: "通用站点 (yt-dlp)",
      };
      body.innerHTML = Object.entries(labels).map(([key, label]) => {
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
      }).join("");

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
          triggerStreamDownload(item, t.url, t.name);
        }
      });
      if (count > 0) toast(`已开始批量下载 ${count} 个任务`, "info");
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

    document.querySelectorAll(".seg-btn").forEach((btn) => {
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

    $("btn-theme-toggle").addEventListener("click", () => {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    $("btn-open-clients").addEventListener("click", openClientsModal);
    $("btn-open-cookies").addEventListener("click", openCookiesModal);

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

    // Global paste shortcut (Downie signature UX)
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
        (e.dataTransfer && (e.dataTransfer.getData("text/uri-list") || e.dataTransfer.getData("text/plain"))) || "";
      if (text.trim()) {
        urlInput.value = text.trim();
        btnClearInput.hidden = false;
        runExtract(text.trim());
      }
    });

    // PWA Install Prompt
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
      // Clean URL without reloading
      window.history.replaceState({}, document.title, window.location.pathname);
      runExtract(shared);
    }
  }

  function registerSW() {
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
  }

  // Init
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

/* OmniDown Browser Extension Popup Controller (v3.4) */
(() => {
  const DEFAULT_SERVER = "http://localhost:8080";
  const statusLine = document.getElementById("status-line");
  const tabTitleEl = document.getElementById("tab-title");
  const tabUrlEl = document.getElementById("tab-url");
  const chkAutoCookie = document.getElementById("chk-auto-cookie");
  const btnSend = document.getElementById("btn-send");
  const btnSendLabel = document.getElementById("btn-send-label");
  const btnSniff = document.getElementById("btn-sniff");
  const btnOpenPanel = document.getElementById("btn-open-panel");
  const btnExtTheme = document.getElementById("btn-ext-theme");
  const extIconSun = document.getElementById("ext-icon-sun");
  const extIconMoon = document.getElementById("ext-icon-moon");
  const resultBox = document.getElementById("result-box");
  const inputServer = document.getElementById("input-server");
  const inputApiKey = document.getElementById("input-api-key");
  const btnSaveServer = document.getElementById("btn-save-server");

  let activeTab = null;
  let serverUrl = DEFAULT_SERVER;
  let apiKey = "";
  let currentTheme = "dark";

  function esc(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function resolveInitialTheme(saved) {
    if (saved === "light" || saved === "dark") return saved;
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches
      ? "light"
      : "dark";
  }

  function applyExtTheme(theme, persist = false) {
    currentTheme = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", currentTheme);
    if (extIconSun) extIconSun.hidden = currentTheme === "light";
    if (extIconMoon) extIconMoon.hidden = currentTheme === "dark";
    if (persist) {
      chrome.storage.local.set({ extTheme: currentTheme });
    }
  }

  function buildDownloadUrl(path) {
    const target = new URL(path, serverUrl + "/");
    if (target.origin !== new URL(serverUrl).origin || !target.pathname.startsWith("/api/v1/")) {
      throw new Error("下载地址与当前服务不匹配");
    }
    target.searchParams.delete("api_key");
    return target.toString();
  }

  resultBox.addEventListener("click", async (event) => {
    const link = event.target.closest("a.dl-link");
    if (!link) return;
    event.preventDefault();
    try {
      const target = new URL(buildDownloadUrl(link.href));
      if (apiKey) {
        const response = await fetch(`${serverUrl}/api/v1/download-ticket`, {
          method: "POST", redirect: "error",
          headers: { "X-OmniDown-Key": apiKey, "Content-Type": "application/json" },
          body: JSON.stringify({path: target.pathname + target.search}),
        });
        if (!response.ok) throw new Error("无法授权下载，请检查服务地址和密钥");
        target.searchParams.set("ticket", (await response.json()).ticket);
      }
      await chrome.tabs.create({url: target.toString()});
    } catch (err) {
      statusLine.textContent = err.message;
      statusLine.className = "status err";
    }
  });

  function takeGrant() {
    if (!chkAutoCookie.checked) return null;
    chkAutoCookie.checked = false;
    return {url: activeTab.url, server: serverUrl};
  }

  async function checkServer() {
    try {
      const hdrs = apiKey ? { "X-OmniDown-Key": apiKey } : {};
      const r = await fetch(`${serverUrl}/api/v1/health`, { headers: hdrs, redirect: "error" });
      const d = await r.json();
      const lockNote = d.auth_required ? (apiKey ? " · 已填密钥" : " · 需填密钥") : "";
      statusLine.textContent = `引擎已连接 · v${d.version}${lockNote}`;
      statusLine.className = d.auth_required && !apiKey ? "status err" : "status ok";
    } catch (_) {
      statusLine.textContent = "未连接服务端，请检查下方地址";
      statusLine.className = "status err";
    }
  }

  function renderExtractedItem(item, cookieAttached) {
    resultBox.hidden = false;
    const choices = [];
    if (item.media_kind === "gallery" && item.zip_download_url) {
      choices.push({
        label: "打包图集 ZIP",
        shortLabel: "打包下载 ZIP",
        url: buildDownloadUrl(item.zip_download_url),
      });
    }
    (item.variants || []).forEach((v) => {
      choices.push({
        label: v.label,
        shortLabel: `下载 ${v.label}`,
        url: buildDownloadUrl(v.download_url),
      });
    });
    if (item.audio_extract_url && !(item.variants || []).some((v) => v.format === "mp3")) {
      choices.push({
        label: "提取 MP3 音频",
        shortLabel: "提取 MP3",
        url: buildDownloadUrl(item.audio_extract_url),
      });
    }
    if (item.media_kind !== "gallery" && item.zip_download_url) {
      choices.push({
        label: "打包图集 ZIP",
        shortLabel: "打包 ZIP",
        url: buildDownloadUrl(item.zip_download_url),
      });
    }

    const controls = [];
    if (choices.length > 0) {
      controls.push(
        `<a id="ext-primary-dl" class="dl-link primary" href="${esc(choices[0].url)}" target="_blank">${esc(choices[0].shortLabel)}</a>`
      );
    }
    if (choices.length > 1) {
      const opts = choices
        .map((c, idx) => `<option value="${idx}">${esc(c.label)}</option>`)
        .join("");
      controls.push(`<select id="ext-format-select" class="ext-format-select" aria-label="选择规格">${opts}</select>`);
    }
    (item.subtitles || []).slice(0, 2).forEach((sub) => {
      controls.push(
        `<a class="dl-link" href="${esc(buildDownloadUrl(sub.download_url))}" target="_blank">字幕 ${esc(sub.label)}</a>`
      );
    });

    resultBox.innerHTML = `
      <div class="res-title">${esc(item.title)}</div>
      <div class="res-meta">
        ${esc(item.platform_label)} · ${esc(item.author)}${cookieAttached ? " · 本次已携带登录信息" : ""}
      </div>
      <div class="variant-list">${controls.join("")}</div>
    `;

    const sel = document.getElementById("ext-format-select");
    const primaryDl = document.getElementById("ext-primary-dl");
    if (sel && primaryDl) {
      sel.addEventListener("change", () => {
        const picked = choices[Number(sel.value)] || choices[0];
        primaryDl.href = picked.url;
        primaryDl.textContent = picked.shortLabel;
      });
    }
  }

  // Injected function executed inside active tab for UGE live media sniffing
  function sniffMediaInPage() {
    const found = new Set();
    const streams = [];
    const pushUrl = (raw, source) => {
      if (!raw || typeof raw !== "string") return;
      if (raw.startsWith("blob:") || raw.startsWith("data:")) return;
      try {
        const u = new URL(raw, location.href).href;
        if (!u.startsWith("http") || found.has(u)) return;
        found.add(u);
        streams.push({ url: u, source });
      } catch (_) {}
    };

    document.querySelectorAll("video, audio, video source, audio source").forEach((el) => {
      pushUrl(el.currentSrc || el.src, el.tagName.toLowerCase());
    });

    const mediaRe = /\.(mp4|m3u8|m4a|mp3|webm|flv|mov)(\?|$)/i;
    performance.getEntriesByType("resource").forEach((entry) => {
      if (mediaRe.test(entry.name) || entry.initiatorType === "video" || entry.initiatorType === "audio") {
        pushUrl(entry.name, "network");
      }
    });

    return {
      pageUrl: location.href,
      title: document.title || "UGE 嗅探媒体",
      userAgent: navigator.userAgent,
      streams,
    };
  }

  async function init() {
    const prefs = await chrome.storage.local.get({
      serverUrl: DEFAULT_SERVER,
      extTheme: "",
    });
    applyExtTheme(resolveInitialTheme(prefs.extTheme), false);

    serverUrl = String(prefs.serverUrl || DEFAULT_SERVER).replace(/\/+$/, "");
    const session = await chrome.storage.session.get("access");
    apiKey = session.access?.server === serverUrl ? session.access.key : "";
    await chrome.storage.local.remove(["apiKey", "autoCookie", "syncCookieToServer"]);
    inputServer.value = serverUrl;
    if (inputApiKey) inputApiKey.value = apiKey;
    chkAutoCookie.checked = false;

    const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
    activeTab = tabs[0] || null;
    if (activeTab && activeTab.url) {
      tabTitleEl.textContent = activeTab.title || "当前网页";
      tabUrlEl.textContent = activeTab.url;
    } else {
      tabTitleEl.textContent = "未检测到可解析网页";
      btnSend.disabled = true;
      btnSniff.disabled = true;
    }

    await checkServer();
  }

  if (btnExtTheme) {
    btnExtTheme.addEventListener("click", () => {
      applyExtTheme(currentTheme === "dark" ? "light" : "dark", true);
    });
  }

  inputServer.addEventListener("input", () => {
    if (inputApiKey) inputApiKey.value = "";
    chkAutoCookie.checked = false;
  });

  btnSaveServer.addEventListener("click", async () => {
    const v = (inputServer.value || "").trim().replace(/\/+$/, "") || DEFAULT_SERVER;
    const k = inputApiKey ? (inputApiKey.value || "").trim() : "";
    let address;
    try { address = new URL(v); } catch (_) {}
    if (!address || !["http:", "https:"].includes(address.protocol) ||
        address.username || address.password || address.search || address.hash) {
      statusLine.textContent = "请输入有效的 HTTP 或 HTTPS 服务地址";
      return;
    }
    serverUrl = v;
    apiKey = k;
    resultBox.hidden = true;
    await chrome.storage.local.set({serverUrl: v});
    await chrome.storage.session.set({access: {server: v, key: k}});
    await checkServer();
  });

  btnOpenPanel.addEventListener("click", () => {
    chrome.tabs.create({ url: serverUrl });
  });

  btnSend.addEventListener("click", () => {
    if (!activeTab || !activeTab.url) return;
    btnSend.disabled = true;
    if (btnSendLabel) btnSendLabel.textContent = "解析中…";
    resultBox.hidden = true;

    chrome.runtime.sendMessage(
      { type: "OMNIDOWN_EXTRACT_URL", url: activeTab.url, grant: takeGrant() },
      (res) => {
        btnSend.disabled = false;
        if (btnSendLabel) btnSendLabel.textContent = "一键解析当前页";
        if (!res || !res.ok) {
          resultBox.hidden = false;
          resultBox.innerHTML = `<div class="res-error">解析失败：${esc((res && res.error) || "未知错误")}（可点击右侧「UGE 嗅探流」直接抓取播放流）</div>`;
          return;
        }
        const items = (res.data && res.data.items) || [];
        const errors = (res.data && res.data.errors) || [];
        if (items.length > 0) {
          renderExtractedItem(items[0], res.cookieAttached);
        } else if (errors.length > 0) {
          resultBox.hidden = false;
          resultBox.innerHTML = `<div class="res-error">${esc(errors[0].error)}</div>`;
        }
      }
    );
  });

  btnSniff.addEventListener("click", async () => {
    if (!activeTab || !activeTab.id || !activeTab.url) return;
    btnSniff.disabled = true;
    btnSniff.textContent = "嗅探中…";
    resultBox.hidden = true;
    try {
      const injected = await chrome.scripting.executeScript({
        target: { tabId: activeTab.id },
        func: sniffMediaInPage,
      });
      const payload = injected && injected[0] && injected[0].result;
      if (!payload || !payload.streams || payload.streams.length === 0) {
        throw new Error("当前页面尚未捕获到直链 mp4/m3u8 流，请先在页面点击播放视频后再试");
      }
      const grant = takeGrant();
      const ckRes = grant && payload.pageUrl === activeTab.url
        ? await chrome.runtime.sendMessage({type: "OMNIDOWN_CAPTURE_COOKIES", url: activeTab.url, grant})
        : null;
      const hdrs = { "Content-Type": "application/json" };
      if (apiKey) hdrs["X-OmniDown-Key"] = apiKey;
      const resp = await fetch(`${serverUrl}/api/v1/uge/import`, {
        method: "POST", redirect: "error",
        headers: hdrs,
        body: JSON.stringify({
          page_url: payload.pageUrl,
          title: payload.title,
          user_agent: payload.userAgent,
          cookie: ckRes?.cookie || null,
          streams: payload.streams.map((s) => s.url),
        }),
      });
      const media = await resp.json();
      if (!resp.ok) throw new Error(media.detail || `HTTP ${resp.status}`);
      renderExtractedItem(media, Boolean(ckRes?.cookie));
    } catch (err) {
      resultBox.hidden = false;
      resultBox.innerHTML = `<div class="res-error">UGE 嗅探提示：${esc(err.message)}</div>`;
    } finally {
      btnSniff.disabled = false;
      btnSniff.textContent = "UGE 嗅探流";
    }
  });

  init();
})();

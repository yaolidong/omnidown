/* OmniDown Browser Extension Popup Controller (v3.1) */
(() => {
  const DEFAULT_SERVER = "http://localhost:8080";
  const statusLine = document.getElementById("status-line");
  const tabTitleEl = document.getElementById("tab-title");
  const tabUrlEl = document.getElementById("tab-url");
  const chkAutoCookie = document.getElementById("chk-auto-cookie");
  const btnSend = document.getElementById("btn-send");
  const btnSniff = document.getElementById("btn-sniff");
  const btnOpenPanel = document.getElementById("btn-open-panel");
  const resultBox = document.getElementById("result-box");
  const inputServer = document.getElementById("input-server");
  const inputApiKey = document.getElementById("input-api-key");
  const btnSaveServer = document.getElementById("btn-save-server");

  let activeTab = null;
  let serverUrl = DEFAULT_SERVER;
  let apiKey = "";

  function esc(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function buildAuthDownloadUrl(pathOrUrl) {
    const full = pathOrUrl.startsWith("http") ? pathOrUrl : serverUrl + pathOrUrl;
    if (!apiKey) return full;
    try {
      const u = new URL(full);
      u.searchParams.set("api_key", apiKey);
      return u.toString();
    } catch (_) {
      return full;
    }
  }

  async function checkServer() {
    try {
      const hdrs = apiKey ? { "X-OmniDown-Key": apiKey } : {};
      const r = await fetch(`${serverUrl}/api/v1/health`, { headers: hdrs });
      const d = await r.json();
      const lockNote = d.auth_required ? (apiKey ? " · 已填密钥" : " · 需填密钥") : "";
      statusLine.textContent = `已连接 · v${d.version}${lockNote}`;
      statusLine.className = d.auth_required && !apiKey ? "status err" : "status ok";
    } catch (_) {
      statusLine.textContent = "未连接后端，请检查地址";
      statusLine.className = "status err";
    }
  }

  function renderExtractedItem(item, cookieAttached) {
    resultBox.hidden = false;
    const links = [];
    (item.variants || []).forEach((v, idx) => {
      links.push(
        `<a class="dl-link${idx === 0 ? " primary" : ""}" href="${esc(buildAuthDownloadUrl(v.download_url))}" target="_blank">↓ ${esc(v.label)}</a>`
      );
    });
    if (item.audio_extract_url) {
      links.push(
        `<a class="dl-link" href="${esc(buildAuthDownloadUrl(item.audio_extract_url))}" target="_blank">♪ MP3</a>`
      );
    }
    if (item.zip_download_url) {
      links.push(
        `<a class="dl-link primary" href="${esc(buildAuthDownloadUrl(item.zip_download_url))}" target="_blank">打包 ZIP</a>`
      );
    }
    (item.subtitles || []).slice(0, 3).forEach((sub) => {
      links.push(
        `<a class="dl-link" href="${esc(buildAuthDownloadUrl(sub.download_url))}" target="_blank">CC ${esc(sub.label)}</a>`
      );
    });
    resultBox.innerHTML = `
      <div class="res-title">${esc(item.title)}</div>
      <div style="font-size:11px;color:#9aa1ad;margin-bottom:7px;">
        ${esc(item.platform_label)} · ${esc(item.author)}${cookieAttached ? " · 已自动附带登录 Cookie" : ""}
      </div>
      <div class="variant-list">${links.join("")}</div>
    `;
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
      apiKey: "",
      autoCookie: true,
    });
    serverUrl = String(prefs.serverUrl || DEFAULT_SERVER).replace(/\/+$/, "");
    apiKey = String(prefs.apiKey || "").trim();
    inputServer.value = serverUrl;
    if (inputApiKey) inputApiKey.value = apiKey;
    chkAutoCookie.checked = Boolean(prefs.autoCookie);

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

  chkAutoCookie.addEventListener("change", () => {
    chrome.storage.local.set({ autoCookie: chkAutoCookie.checked });
  });

  btnSaveServer.addEventListener("click", async () => {
    const v = (inputServer.value || "").trim().replace(/\/+$/, "") || DEFAULT_SERVER;
    const k = inputApiKey ? (inputApiKey.value || "").trim() : "";
    serverUrl = v;
    apiKey = k;
    await chrome.storage.local.set({ serverUrl: v, apiKey: k });
    await checkServer();
  });

  btnOpenPanel.addEventListener("click", () => {
    chrome.tabs.create({ url: serverUrl });
  });

  btnSend.addEventListener("click", () => {
    if (!activeTab || !activeTab.url) return;
    btnSend.disabled = true;
    btnSend.textContent = "解析中…";
    resultBox.hidden = true;

    chrome.runtime.sendMessage(
      { type: "OMNIDOWN_EXTRACT_URL", url: activeTab.url },
      (res) => {
        btnSend.disabled = false;
        btnSend.textContent = "↓ 一键解析当前页";
        if (!res || !res.ok) {
          resultBox.hidden = false;
          resultBox.innerHTML = `<div style="color:#d94f4f;">解析失败：${esc((res && res.error) || "未知错误")}（可点击右侧「UGE 嗅探流」直接抓取播放流）</div>`;
          return;
        }
        const items = (res.data && res.data.items) || [];
        const errors = (res.data && res.data.errors) || [];
        if (items.length > 0) {
          renderExtractedItem(items[0], res.cookieAttached);
        } else if (errors.length > 0) {
          resultBox.hidden = false;
          resultBox.innerHTML = `<div style="color:#d94f4f;">${esc(errors[0].error)}</div>`;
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
      const ckRes = await new Promise((resolve) =>
        chrome.runtime.sendMessage({ type: "OMNIDOWN_CAPTURE_COOKIES", url: activeTab.url }, resolve)
      );
      const hdrs = { "Content-Type": "application/json" };
      if (apiKey) hdrs["X-OmniDown-Key"] = apiKey;
      const resp = await fetch(`${serverUrl}/api/v1/uge/import`, {
        method: "POST",
        headers: hdrs,
        body: JSON.stringify({
          page_url: payload.pageUrl,
          title: payload.title,
          user_agent: payload.userAgent,
          cookie: chkAutoCookie.checked && ckRes && ckRes.cookie ? ckRes.cookie : null,
          streams: payload.streams.map((s) => s.url),
        }),
      });
      const media = await resp.json();
      if (!resp.ok) throw new Error(media.detail || `HTTP ${resp.status}`);
      renderExtractedItem(media, chkAutoCookie.checked);
    } catch (err) {
      resultBox.hidden = false;
      resultBox.innerHTML = `<div style="color:#d94f4f;">UGE 嗅探提示：${esc(err.message)}</div>`;
    } finally {
      btnSniff.disabled = false;
      btnSniff.textContent = "UGE 嗅探流";
    }
  });

  init();
})();

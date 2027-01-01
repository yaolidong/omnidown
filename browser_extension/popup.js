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
    if (item.danmaku_url) {
      controls.push(
        `<a class="dl-link" href="${esc(buildDownloadUrl(item.danmaku_url))}" target="_blank">弹幕 .ASS</a>`
      );
    }
    controls.push(`<button id="ext-push-queue" type="button" class="secondary-btn">推送至工作台</button>`);
    controls.push(`<button id="ext-save-nas" type="button" class="secondary-btn">离线存到 NAS</button>`);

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
    const pushBtn = document.getElementById("ext-push-queue");
    if (pushBtn) {
      pushBtn.addEventListener("click", () => {
        pushBtn.disabled = true;
        chrome.runtime.sendMessage({ type: "OMNIDOWN_PUSH_TO_QUEUE", item }, (r) => {
          pushBtn.disabled = false;
          statusLine.textContent = r && r.ok
            ? (r.data?.delivered > 0 ? "已推送至打开的工作台队列" : "已发送（当前无打开的工作台标签页）")
            : `推送失败：${(r && r.error) || "未知错误"}`;
          statusLine.className = r && r.ok ? "status ok" : "status err";
        });
      });
    }
    const nasBtn = document.getElementById("ext-save-nas");
    if (nasBtn) {
      nasBtn.addEventListener("click", () => {
        nasBtn.disabled = true;
        const picked = (sel ? choices[Number(sel.value)] : choices[0]) || choices[0];
        let tok = null;
        try {
          tok = picked ? new URL(picked.url).searchParams.get("token") : null;
        } catch (_) {}
        const mode = item.media_kind === "gallery" && !tok ? "gallery" : "direct";
        chrome.runtime.sendMessage(
          { type: "OMNIDOWN_SAVE_TO_NAS", token: tok, task_id: item.task_id, url: tok ? null : item.source_url, mode },
          (r) => {
            nasBtn.disabled = false;
            statusLine.textContent = r && r.ok ? "已加入 NAS 离线下载队列" : `NAS 入队失败：${(r && r.error) || "未知错误"}`;
            statusLine.className = r && r.ok ? "status ok" : "status err";
          }
        );
      });
    }
  }

  // Injected function executed inside active tab for UGE live media sniffing
  function sniffMediaInPage() {
    const found = new Map();
    const blocked = new Set();
    const videoUrls = new Set();
    const resources = performance.getEntriesByType("resource");
    const responseTypes = new Map();
    const resolveUrl = (raw) => {
      if (!raw) return;
      let u;
      try { u = new URL(raw, document.baseURI); } catch (_) { return; }
      u.hash = "";
      return u;
    };
    const mimeOf = type => type.split(";")[0].trim().toLowerCase();
    const hlsMime = /^(application|audio)\/(x-|vnd\.apple\.)?mpegurl$/;
    const videoFormats = new Map([
      ["video/mp4", "MP4"], ["video/webm", "WEBM"], ["video/quicktime", "MOV"], ["video/x-flv", "FLV"],
    ]);
    for (const entry of resources) {
      const mime = mimeOf(entry.contentType || "");
      if (!videoFormats.has(mime) && !hlsMime.test(mime)) continue;
      const url = resolveUrl(entry.name);
      if (url) responseTypes.set(url.href, mime);
    }
    const pushUrl = (raw, source, type = "", status = 0, video = false, playing = false) => {
      if (!raw) return;
      const u = resolveUrl(raw);
      if (video) videoUrls.add(u?.href);
      if (!u || !/^https?:$/.test(u.protocol) || u.username || u.password) return;
      const path = u.pathname.toLowerCase();
      const mime = (video && responseTypes.get(u.href)) || mimeOf(type);
      const videoFormat = video && videoFormats.get(mime);
      const confirmedVideo = playing || videoFormat;
      if (status >= 400 || /^(text\/(html|plain|xml)|application\/(json|xml|dash\+xml)|image\/|video\/(mp2t|iso\.segment))/.test(mime)) {
        blocked.add(u.href);
        found.delete(u.href);
        return;
      }
      if (blocked.has(u.href)) return;
      if (/(^|\.)(ads?|adserver|analytics|tracking|stats|doubleclick|google-analytics|googlesyndication)\./i.test(u.hostname) ||
          /\/(ads?|advertising|tracking|analytics|stats|beacon|pixel|error|login)([./_-]|$)/.test(path) ||
          /\.(ts|m4s|m4v|cmfv|cmfa|mpd|aac|html?|json|xml)(\/|$)/.test(path) ||
          /(?:^|[/_.-])(?:init|seg(?:ment)?s?|chunks?|frag(?:ment)?s?)(?:\d|[_.\/-]|$)/.test(path) ||
          (/(?:^|[/_.-])part(?:\d|[_.\/-]|$)/.test(path) &&
            !(confirmedVideo && /\/part\d+\.mp4$/.test(path) && !/\/part[\d_.-]*\//.test(path))) ||
          /[?&](?:seg(?:ment)?|chunk|frag(?:ment)?|part|range|byterange|sq)=/i.test(u.search)) return;

      const ext = path.match(/\.(mp4|m3u8|m4a|mp3|webm|flv|mov)$/)?.[1];
      if (/\.m3u8\/.*\.(mp4|m4a)$/.test(path) ||
          /[?&](?:format|type|ext|protocol|manifest)=(?:mpd|dash)(?:&|$)/i.test(u.search)) return;
      const hls = ext === "m3u8" || hlsMime.test(mime) ||
        (!ext && (/\/hls\/(?:master|playlist|index|manifest)\/?$/.test(path) ||
          /[?&](?:format|type|ext|protocol|manifest)=(?:m3u8|hls)(?:&|$)/i.test(u.search)));
      if (!ext && !hls && !confirmedVideo) return;
      const previous = found.get(u.href);
      if (!previous || hls) {
        const format = hls ? "HLS" : videoFormat || ext?.toUpperCase() || "视频";
        found.set(u.href, {url: u.href, source: previous?.source || source, format});
      }
    };

    document.querySelectorAll("video, audio, video source, audio source").forEach((el) => {
      const video = el.matches("video, video source");
      const playing = el.matches("video") && !!el.currentSrc && !el.paused && !el.ended && el.readyState >= 2;
      pushUrl(el.currentSrc || el.src, el.tagName.toLowerCase(), el.type || el.getAttribute("type") || "",
        0, video, playing);
    });
    resources.forEach((entry) => {
      pushUrl(entry.name, "网络", entry.contentType || "", entry.responseStatus);
    });
    const streams = Array.from(found.values());

    return {
      pageUrl: location.href,
      title: document.title || "UGE 嗅探媒体",
      userAgent: navigator.userAgent,
      unresolvedVideo: [...videoUrls].some(url => !found.has(url)),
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
      tabUrlEl.textContent = activeTab.url.split(/[?#]/)[0];
      const capSession = await chrome.storage.session.get("capturedStreams");
      const passiveList = capSession?.capturedStreams?.[String(activeTab.id)] || [];
      if (Array.isArray(passiveList) && passiveList.length > 0) {
        btnSniff.textContent = `UGE 嗅探流 (${passiveList.length})`;
      }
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
    invalidate();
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
    invalidate();
    btnSaveServer.disabled = true;
    inputServer.value = v;
    inputApiKey.value = k;
    try {
      await chrome.storage.local.set({serverUrl: v});
      await chrome.storage.session.set({access: {server: v, key: k}});
      serverUrl = v;
      apiKey = k;
      await checkServer();
    } catch (_) {
      statusLine.textContent = "保存失败，请重新确认设置";
    } finally {
      btnSaveServer.disabled = false;
    }
  });

  btnOpenPanel.addEventListener("click", () => {
    chrome.tabs.create({ url: serverUrl });
  });

  btnSend.addEventListener("click", () => {
    if (!activeTab || !activeTab.url) return;
    clearPicker();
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

  const picker = document.getElementById("picker");
  const candidates = document.getElementById("candidates");
  const btnImport = document.getElementById("btn-import");
  const maxStreams = 40;
  let pending = null;
  let busy = false;
  let revision = 0;

  function clearPicker() {
    pending = null;
    picker.hidden = true;
    candidates.replaceChildren();
    btnImport.disabled = true;
  }

  function invalidate() {
    revision++;
    clearPicker();
    chkAutoCookie.checked = false;
    resultBox.hidden = true;
  }

  inputApiKey.addEventListener("input", invalidate);
  chkAutoCookie.addEventListener("change", () => revision++);
  chrome.storage.onChanged?.addListener((changes, area) => {
    if ((area === "local" && changes.serverUrl) || (area === "session" && changes.access)) invalidate();
  });
  chrome.tabs.onUpdated?.addListener((id, change) => {
    if (id === activeTab?.id && (change.url || change.status === "loading")) invalidate();
  });
  chrome.tabs.onActivated?.addListener(({tabId}) => {
    if (tabId !== activeTab?.id) invalidate();
  });

  function updateSelection() {
    const boxes = candidates.querySelectorAll("input");
    const count = candidates.querySelectorAll(":checked").length;
    for (const box of boxes) box.disabled = !box.checked && count >= maxStreams;
    document.getElementById("selection-count").textContent =
      `共 ${boxes.length} 条 · 已选 ${count} / ${maxStreams} 条`;
    btnImport.disabled = !count || count > maxStreams;
  }

  function showPicker(payload) {
    pending = payload;
    payload.streams.forEach(({url, source, format}, index) => {
      const u = new URL(url);
      const row = document.createElement("label");
      const box = document.createElement("input");
      box.type = "checkbox";
      const text = document.createElement("span");
      const info = document.createElement("small");
      info.textContent = [index + 1, source, format].join(" · ");
      text.append(info, u.host + "/" + u.pathname.split("/").pop());
      row.append(box, text);
      candidates.append(row);
    });
    updateSelection();
    picker.hidden = false;
  }

  candidates.addEventListener("change", updateSelection);

  async function verifyContext(version) {
    const [tabs, prefs, session] = await Promise.all([
      chrome.tabs.query({active: true, currentWindow: true}),
      chrome.storage.local.get({serverUrl: DEFAULT_SERVER}),
      chrome.storage.session.get("access"),
    ]);
    const savedServer = String(prefs.serverUrl || DEFAULT_SERVER).replace(/\/+$/, "");
    const savedKey = session.access?.server === savedServer ? session.access.key : "";
    if (revision !== version || tabs[0]?.id !== activeTab.id || tabs[0]?.url !== activeTab.url ||
        savedServer !== serverUrl || savedKey !== apiKey || inputServer.value !== serverUrl ||
        inputApiKey.value !== apiKey) {
      throw new Error("页面、授权或配置已变化，请确认已保存设置并重新打开弹窗");
    }
  }

  async function runSniff(selection) {
    if (busy || !activeTab?.id || !activeTab.url || btnSend.disabled || btnSaveServer.disabled) return;
    busy = true;
    btnSend.disabled = btnSniff.disabled = true;
    btnSniff.textContent = selection ? "导入中…" : "嗅探中…";
    resultBox.hidden = true;
    clearPicker();
    const version = revision;
    const authorized = chkAutoCookie.checked;
    try {
      let payload = selection;
      if (!payload) {
        const [injected] = await chrome.scripting.executeScript({
          target: {tabId: activeTab.id}, func: sniffMediaInPage,
        });
        payload = injected?.result;
        if (payload) {
          const sess = await chrome.storage.session.get("capturedStreams");
          const passive = sess?.capturedStreams?.[String(activeTab.id)] || [];
          if (Array.isArray(passive) && passive.length) {
            const seen = new Set(payload.streams.map((s) => s.url));
            for (const ps of passive) {
              if (ps?.url && !seen.has(ps.url)) {
                seen.add(ps.url);
                payload.streams.push(ps);
              }
            }
          }
        }
      }
      if (!payload || payload.pageUrl !== activeTab.url || !/^https?:\/\//i.test(payload.pageUrl)) {
        throw new Error("页面已变化，请重新打开弹窗");
      }
      await verifyContext(version);
      if (!payload.streams.length) throw new Error("未找到可导入的媒体，请播放后再试");
      if (!selection && (payload.streams.length > 1 || payload.unresolvedVideo)) {
        showPicker(payload);
        return;
      }
      if (payload.streams.length > maxStreams) throw new Error("一次最多导入 40 条");
      if (authorized !== chkAutoCookie.checked) throw new Error("授权已变化，请重新嗅探");
      const grant = takeGrant();
      const ckRes = grant ? await chrome.runtime.sendMessage({
        type: "OMNIDOWN_CAPTURE_COOKIES", url: activeTab.url, grant,
      }) : null;
      await verifyContext(version);
      if (chkAutoCookie.checked || ckRes?.ok === false) throw new Error("授权已变化或无法读取，请重新确认");
      const hdrs = { "Content-Type": "application/json" };
      if (apiKey) hdrs["X-OmniDown-Key"] = apiKey;
      const resp = await fetch(serverUrl + "/api/v1/uge/import", {
        method: "POST", redirect: "error", credentials: "omit",
        headers: hdrs,
        body: JSON.stringify({
          page_url: payload.pageUrl,
          title: payload.title.slice(0, 300),
          user_agent: payload.userAgent,
          cookie: ckRes?.cookie || null,
          streams: payload.streams.map((s) => s.url),
          hls_indices: payload.streams.flatMap((s, index) => s.format === 'HLS' ? [index] : []),
        }),
      });
      if (!resp.ok) throw new Error("导入失败 HTTP " + resp.status);
      const media = await resp.json();
      if (revision === version) renderExtractedItem(media, Boolean(ckRes?.cookie));
    } catch (err) {
      invalidate();
      resultBox.hidden = false;
      resultBox.innerHTML = '<div class="res-error">UGE 嗅探提示：' + esc(err.message) + '</div>';
    } finally {
      busy = false;
      btnSend.disabled = btnSniff.disabled = false;
      btnSniff.textContent = "UGE 嗅探流";
    }
  }

  btnSniff.addEventListener("click", () => runSniff());
  btnImport.addEventListener("click", () => {
    if (!pending || busy) return;
    const boxes = candidates.querySelectorAll("input");
    const streams = pending.streams.filter((_, i) => boxes[i].checked);
    if (streams.length && streams.length <= maxStreams) runSniff({...pending, streams});
  });

  init();
})();

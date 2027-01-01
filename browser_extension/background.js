/* OmniDown Browser Extension Background Service Worker (Manifest V3 · Passive Sniffer + Push + NAS) */

const DEFAULT_SERVER = "http://localhost:8080";
const MAX_CAPTURED_PER_TAB = 60;
const capturedByTab = new Map();
const clearedTabsBeforeHydrate = new Set();
let hydrated = false;

function persistAllCaptures() {
  try {
    const obj = {};
    for (const [id, items] of capturedByTab.entries()) {
      if (items.length > 0) obj[String(id)] = items;
    }
    chrome.storage?.session?.set?.({ capturedStreams: obj });
  } catch (_) {}
}

function updateTabBadge(tabId) {
  const list = capturedByTab.get(tabId) || [];
  try {
    chrome.action?.setBadgeText?.({ tabId, text: list.length > 0 ? String(Math.min(list.length, 99)) : "" });
    if (list.length > 0) {
      chrome.action?.setBadgeBackgroundColor?.({ tabId, color: "#D4A86A" });
    }
  } catch (_) {}
}

const hydratePromise = (async () => {
  try {
    const res = await chrome.storage?.session?.get?.("capturedStreams");
    const stored = res && res.capturedStreams && typeof res.capturedStreams === "object"
      ? res.capturedStreams
      : {};
    let changed = false;
    for (const [rawId, storedList] of Object.entries(stored)) {
      const tabId = Number(rawId);
      if (!Number.isFinite(tabId) || clearedTabsBeforeHydrate.has(tabId) || !Array.isArray(storedList)) {
        continue;
      }
      const existing = capturedByTab.get(tabId) || [];
      const merged = [];
      const seen = new Set();
      for (const item of [...storedList, ...existing]) {
        if (item && item.url && !seen.has(item.url)) {
          seen.add(item.url);
          merged.push(item);
        }
      }
      if (merged.length > MAX_CAPTURED_PER_TAB) {
        merged.splice(0, merged.length - MAX_CAPTURED_PER_TAB);
      }
      if (merged.length > 0) {
        capturedByTab.set(tabId, merged);
        updateTabBadge(tabId);
        changed = true;
      }
    }
    hydrated = true;
    if (changed) persistAllCaptures();
  } catch (_) {
    hydrated = true;
  }
})();

function matchesDomain(host, domains) {
  return domains.some((d) => host === d || host.endsWith(`.${d}`));
}

function detectPlatformFromUrl(rawUrl) {
  try {
    const host = new URL(rawUrl).hostname.toLowerCase();
    if (matchesDomain(host, ["douyin.com", "iesdouyin.com"])) return "douyin";
    if (matchesDomain(host, ["xiaohongshu.com", "xhslink.com", "xhslink.cn", "rednote.com"])) {
      return "xiaohongshu";
    }
    if (matchesDomain(host, ["kuaishou.com", "chenzhongtech.com", "gifshow.com"])) {
      return "kuaishou";
    }
    if (matchesDomain(host, ["weibo.com", "weibo.cn"])) {
      return "weibo";
    }
    if (matchesDomain(host, ["x.com", "twitter.com", "t.co", "vxtwitter.com", "fxtwitter.com"])) {
      return "twitter_x";
    }
    if (matchesDomain(host, ["bilibili.com", "b23.tv"])) {
      return "bilibili";
    }
    if (matchesDomain(host, ["youtube.com", "youtu.be"])) {
      return "youtube";
    }
    if (matchesDomain(host, ["mp.weixin.qq.com", "channels.weixin.qq.com", "finder.video.qq.com", "weixin.qq.com"])) {
      return "weixin";
    }
  } catch (_) {}
  return "universal";
}

async function getPrefs() {
  const res = await chrome.storage.local.get({serverUrl: DEFAULT_SERVER});
  const serverUrl = String(res.serverUrl || DEFAULT_SERVER).replace(/\/+$/, "");
  const session = await chrome.storage.session.get("access");
  const apiKey = session.access?.server === serverUrl ? session.access.key : "";
  return {serverUrl, apiKey};
}

function allowsLogin(grant, targetUrl, serverUrl) {
  return grant && grant.url === targetUrl && grant.server === serverUrl &&
    /^https?:\/\//i.test(targetUrl);
}

function buildHeaders(apiKey, json = true) {
  const headers = {};
  if (json) headers["Content-Type"] = "application/json";
  if (apiKey) headers["X-OmniDown-Key"] = apiKey;
  return headers;
}

async function captureCookiesForUrl(targetUrl) {
  try {
    const list = await chrome.cookies.getAll({ url: targetUrl });
    if (!list || list.length === 0) return "";
    return list.map((c) => `${c.name}=${c.value}`).join("; ");
  } catch (_) {
    return "";
  }
}

function classifyCapturedResponse(details) {
  if (!details || typeof details.tabId !== "number" || details.tabId < 0) return null;
  if (typeof details.statusCode === "number" && (details.statusCode < 200 || details.statusCode >= 400)) {
    return null;
  }
  let u;
  try {
    u = new URL(details.url);
  } catch (_) {
    return null;
  }
  if (!/^https?:$/.test(u.protocol) || u.username || u.password) return null;
  u.hash = "";

  const host = u.hostname.toLowerCase();
  const path = u.pathname.toLowerCase();
  if (
    /(^|\.)(ads?|adserver|analytics|tracking|stats|doubleclick|google-analytics|googlesyndication)\./i.test(host) ||
    /\/(ads?|advertising|tracking|analytics|stats|beacon|pixel|error|login)([./_-]|$)/.test(path) ||
    /\.(ts|m4s|m4v|cmfv|cmfa|mpd|aac|html?|json|xml|css|js|png|jpe?g|webp|gif|svg|woff2?)(\/|$)/.test(path) ||
    /(?:^|[/_.-])(?:init|seg(?:ment)?s?|chunks?|frag(?:ment)?s?)(?:\d|[_.\/-]|$)/.test(path) ||
    /[?&](?:seg(?:ment)?|chunk|frag(?:ment)?|part|range|byterange|sq)=/i.test(u.search)
  ) {
    return null;
  }

  let contentType = "";
  let contentLength = -1;
  for (const h of details.responseHeaders || []) {
    const name = String(h.name || "").toLowerCase();
    if (name === "content-type") contentType = String(h.value || "").split(";")[0].trim().toLowerCase();
    if (name === "content-length") {
      const parsed = Number(h.value);
      if (Number.isFinite(parsed) && parsed >= 0) contentLength = parsed;
    }
  }

  if (/^(text\/(html|plain|xml)|application\/(json|xml|dash\+xml)|image\/|video\/(mp2t|iso\.segment))/.test(contentType)) {
    return null;
  }

  const hlsMime = /^(application|audio)\/(x-|vnd\.apple\.)?mpegurl$/;
  const videoFormats = {
    "video/mp4": "MP4",
    "video/webm": "WEBM",
    "video/quicktime": "MOV",
    "video/x-flv": "FLV",
    "audio/mpeg": "MP3",
    "audio/mp4": "M4A",
  };
  const extMatch = path.match(/\.(mp4|m3u8|m4a|mp3|webm|flv|mov)$/);
  const ext = extMatch ? extMatch[1] : "";
  const isHls =
    ext === "m3u8" ||
    hlsMime.test(contentType) ||
    (!ext &&
      (/\/hls\/(?:master|playlist|index|manifest)\/?$/.test(path) ||
        /[?&](?:format|type|ext|protocol|manifest)=(?:m3u8|hls)(?:&|$)/i.test(u.search)));
  const mimeFmt = videoFormats[contentType] || "";

  if (!isHls && !ext && !mimeFmt) return null;
  if (!isHls && contentLength >= 0 && contentLength < 8192) return null;

  return {
    url: u.href,
    source: "后台嗅探",
    format: isHls ? "HLS" : mimeFmt || ext.toUpperCase() || "视频",
  };
}

function syncTabCaptures(tabId) {
  updateTabBadge(tabId);
  persistAllCaptures();
}

function clearTabCaptures(tabId) {
  if (!hydrated) clearedTabsBeforeHydrate.add(tabId);
  capturedByTab.delete(tabId);
  syncTabCaptures(tabId);
}

chrome.webRequest?.onResponseStarted?.addListener(
  (details) => {
    const stream = classifyCapturedResponse(details);
    if (!stream) return;
    const list = capturedByTab.get(details.tabId) || [];
    if (list.some((it) => it.url === stream.url)) return;
    list.push(stream);
    if (list.length > MAX_CAPTURED_PER_TAB) {
      list.splice(0, list.length - MAX_CAPTURED_PER_TAB);
    }
    capturedByTab.set(details.tabId, list);
    syncTabCaptures(details.tabId);
  },
  { urls: ["http://*/*", "https://*/*"] },
  ["responseHeaders"]
);

chrome.tabs?.onUpdated?.addListener((tabId, changeInfo) => {
  if (!changeInfo) return;
  // Clear captures on full page reload (status === "loading") OR SPA URL navigation (changeInfo.url)
  if (changeInfo.status === "loading" || typeof changeInfo.url === "string") {
    clearTabCaptures(tabId);
  }
});

chrome.tabs?.onRemoved?.addListener((tabId) => {
  if (!hydrated) clearedTabsBeforeHydrate.add(tabId);
  capturedByTab.delete(tabId);
  persistAllCaptures();
});

async function sendUrlToOmniDown(targetUrl, grant) {
  const prefs = await getPrefs();
  const platform = detectPlatformFromUrl(targetUrl);
  const cookiesMap = {};

  if (allowsLogin(grant, targetUrl, prefs.serverUrl)) {
    const cookie = await captureCookiesForUrl(targetUrl);
    if (cookie) cookiesMap[platform] = cookie;
  }

  const resp = await fetch(`${prefs.serverUrl}/api/v1/extract`, {
    method: "POST",
    redirect: "error",
    headers: buildHeaders(prefs.apiKey, true),
    body: JSON.stringify({
      text: targetUrl,
      quality_preset: "best",
      cookies: Object.keys(cookiesMap).length > 0 ? cookiesMap : null,
    }),
  });
  const data = await resp.json();
  if (!resp.ok) {
    throw new Error(data.detail || `HTTP ${resp.status}`);
  }
  return {
    serverUrl: prefs.serverUrl,
    platform,
    cookieAttached: Boolean(cookiesMap[platform]),
    data,
  };
}

async function pushItemToQueue(item) {
  const prefs = await getPrefs();
  const resp = await fetch(`${prefs.serverUrl}/api/v1/queue/push`, {
    method: "POST",
    redirect: "error",
    headers: buildHeaders(prefs.apiKey, true),
    body: JSON.stringify({ item, source: "browser_extension" }),
  });
  const data = await resp.json();
  if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
  return data;
}

async function saveToNas({ token = null, task_id = null, url = null, mode = "direct" }) {
  const prefs = await getPrefs();
  const payload = { mode };
  if (token) payload.token = token;
  if (task_id) payload.task_id = task_id;
  if (url) payload.url = url;
  const resp = await fetch(`${prefs.serverUrl}/api/v1/nas/save`, {
    method: "POST",
    redirect: "error",
    headers: buildHeaders(prefs.apiKey, true),
    body: JSON.stringify(payload),
  });
  const data = await resp.json();
  if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
  return data;
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "omnidown-send-page",
      title: "使用 OmniDown 无水印下载此页面/链接",
      contexts: ["page", "link", "video"],
    });
    chrome.contextMenus.create({
      id: "omnidown-save-nas",
      title: "离线保存此链接到 OmniDown NAS 媒体库",
      contexts: ["page", "link", "video"],
    });
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const target = info.linkUrl || info.srcUrl || info.pageUrl || (tab && tab.url);
  if (!target) return;
  if (info.menuItemId === "omnidown-save-nas") {
    const tabId = tab && typeof tab.id === "number" ? tab.id : undefined;
    try {
      await saveToNas({ url: target, mode: "direct" });
      if (tabId !== undefined) {
        chrome.action?.setBadgeText?.({ tabId, text: "NAS" });
        chrome.action?.setBadgeBackgroundColor?.({ tabId, color: "#2E9E66" });
        setTimeout(() => updateTabBadge(tabId), 3000);
      }
    } catch (_) {
      if (tabId !== undefined) {
        chrome.action?.setBadgeText?.({ tabId, text: "!" });
        chrome.action?.setBadgeBackgroundColor?.({ tabId, color: "#D94A4A" });
        setTimeout(() => updateTabBadge(tabId), 3000);
      }
    }
    return;
  }
  if (info.menuItemId !== "omnidown-send-page") return;
  const prefs = await getPrefs();
  // Context-menu sends never share credentials.
  chrome.tabs.create({
    url: `${prefs.serverUrl}/#url=${encodeURIComponent(target)}`,
  });
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.type === "OMNIDOWN_GET_CAPTURED_STREAMS") {
    hydratePromise
      .then(() => {
        const tabId = Number(msg.tabId);
        const streams = Number.isFinite(tabId) ? (capturedByTab.get(tabId) || []) : [];
        sendResponse({ ok: true, streams });
      })
      .catch((err) => sendResponse({ ok: false, error: err.message, streams: [] }));
    return true;
  }
  if (msg && msg.type === "OMNIDOWN_EXTRACT_URL") {
    sendUrlToOmniDown(msg.url, msg.grant)
      .then((res) => sendResponse({ ok: true, ...res }))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }
  if (msg && msg.type === "OMNIDOWN_CAPTURE_COOKIES") {
    getPrefs()
      .then((prefs) => allowsLogin(msg.grant, msg.url, prefs.serverUrl)
        ? captureCookiesForUrl(msg.url) : "")
      .then((cookie) => sendResponse({ ok: true, cookie, platform: detectPlatformFromUrl(msg.url) }))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }
  if (msg && msg.type === "OMNIDOWN_PUSH_TO_QUEUE") {
    pushItemToQueue(msg.item)
      .then((data) => sendResponse({ ok: true, data }))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }
  if (msg && msg.type === "OMNIDOWN_SAVE_TO_NAS") {
    saveToNas({ token: msg.token, task_id: msg.task_id, url: msg.url, mode: msg.mode || "direct" })
      .then((data) => sendResponse({ ok: true, data }))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }
});

/* OmniDown Browser Extension Background Service Worker (Manifest V3) */

const DEFAULT_SERVER = "http://localhost:8080";

function detectPlatformFromUrl(rawUrl) {
  try {
    const host = new URL(rawUrl).hostname.toLowerCase();
    if (host.endsWith("douyin.com") || host.endsWith("iesdouyin.com")) return "douyin";
    if (
      host.endsWith("xiaohongshu.com") ||
      host.endsWith("xhslink.com") ||
      host.endsWith("xhslink.cn") ||
      host.endsWith("rednote.com")
    ) {
      return "xiaohongshu";
    }
    if (host.endsWith("kuaishou.com") || host.endsWith("chenzhongtech.com")) {
      return "kuaishou";
    }
    if (host.endsWith("weibo.com") || host.endsWith("weibo.cn")) {
      return "weibo";
    }
    if (
      host.endsWith("x.com") ||
      host.endsWith("twitter.com") ||
      host.endsWith("t.co")
    ) {
      return "twitter_x";
    }
  } catch (_) {}
  return "universal";
}

async function getPrefs() {
  const res = await chrome.storage.local.get({
    serverUrl: DEFAULT_SERVER,
    autoCookie: true,
    syncCookieToServer: true,
  });
  return {
    serverUrl: String(res.serverUrl || DEFAULT_SERVER).replace(/\/+$/, ""),
    autoCookie: Boolean(res.autoCookie),
    syncCookieToServer: Boolean(res.syncCookieToServer),
  };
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

async function sendUrlToOmniDown(targetUrl) {
  const prefs = await getPrefs();
  const platform = detectPlatformFromUrl(targetUrl);
  const cookiesMap = {};

  if (prefs.autoCookie) {
    const cookieStr = await captureCookiesForUrl(targetUrl);
    if (cookieStr) {
      cookiesMap[platform] = cookieStr;
      if (prefs.syncCookieToServer) {
        fetch(`${prefs.serverUrl}/api/v1/settings/cookies`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ platform, cookie: cookieStr }),
        }).catch(() => {});
      }
    }
  }

  const resp = await fetch(`${prefs.serverUrl}/api/v1/extract`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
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
  return { serverUrl: prefs.serverUrl, platform, cookieAttached: Boolean(cookiesMap[platform]), data };
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "omnidown-send-page",
    title: "使用 OmniDown 无水印下载此页面/链接",
    contexts: ["page", "link", "video"],
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId !== "omnidown-send-page") return;
  const target = info.linkUrl || info.srcUrl || info.pageUrl || (tab && tab.url);
  if (!target) return;
  const prefs = await getPrefs();
  // Open OmniDown Web UI with shared param + sync cookies in background
  if (prefs.autoCookie) {
    const plat = detectPlatformFromUrl(target);
    const ck = await captureCookiesForUrl(target);
    if (ck) {
      fetch(`${prefs.serverUrl}/api/v1/settings/cookies`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ platform: plat, cookie: ck }),
      }).catch(() => {});
    }
  }
  chrome.tabs.create({
    url: `${prefs.serverUrl}/?url=${encodeURIComponent(target)}`,
  });
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.type === "OMNIDOWN_EXTRACT_URL") {
    sendUrlToOmniDown(msg.url)
      .then((res) => sendResponse({ ok: true, ...res }))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }
  if (msg && msg.type === "OMNIDOWN_CAPTURE_COOKIES") {
    captureCookiesForUrl(msg.url)
      .then((cookie) => sendResponse({ ok: true, cookie, platform: detectPlatformFromUrl(msg.url) }))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }
});

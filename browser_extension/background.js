/* OmniDown Browser Extension Background Service Worker (Manifest V3 · v3.1) */

const DEFAULT_SERVER = "http://localhost:8080";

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
  } catch (_) {}
  return "universal";
}

async function getPrefs() {
  const res = await chrome.storage.local.get({
    serverUrl: DEFAULT_SERVER,
    apiKey: "",
    autoCookie: true,
    syncCookieToServer: true,
  });
  return {
    serverUrl: String(res.serverUrl || DEFAULT_SERVER).replace(/\/+$/, ""),
    apiKey: String(res.apiKey || "").trim(),
    autoCookie: Boolean(res.autoCookie),
    syncCookieToServer: Boolean(res.syncCookieToServer),
  };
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
          headers: buildHeaders(prefs.apiKey, true),
          body: JSON.stringify({ platform, cookie: cookieStr }),
        }).catch(() => {});
      }
    }
  }

  const resp = await fetch(`${prefs.serverUrl}/api/v1/extract`, {
    method: "POST",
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

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "omnidown-send-page",
      title: "使用 OmniDown 无水印下载此页面/链接",
      contexts: ["page", "link", "video"],
    });
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId !== "omnidown-send-page") return;
  const target = info.linkUrl || info.srcUrl || info.pageUrl || (tab && tab.url);
  if (!target) return;
  const prefs = await getPrefs();
  if (prefs.autoCookie) {
    const plat = detectPlatformFromUrl(target);
    const ck = await captureCookiesForUrl(target);
    if (ck) {
      fetch(`${prefs.serverUrl}/api/v1/settings/cookies`, {
        method: "POST",
        headers: buildHeaders(prefs.apiKey, true),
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

"""TDD tests for Chrome extension MV3 passive webRequest sniffing, badge counter, and queue/NAS push."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXT = ROOT / "browser_extension"


def test_manifest_enables_webrequest_permission():
    manifest = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))
    assert "webRequest" in manifest["permissions"]


def test_background_passive_webrequest_sniffing_badge_and_push():
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let onResponse = null;
let onTabUpdated = null;
let onTabRemoved = null;
let onMessage = null;
const badges = [];
const sessionData = { access: { server: 'https://nas.example', key: 'k1' } };
const fetchCalls = [];

const chrome = {
  storage: {
    local: { get: async () => ({ serverUrl: 'https://nas.example' }) },
    session: {
      get: async () => structuredClone(sessionData),
      set: async (patch) => Object.assign(sessionData, patch),
    },
  },
  cookies: { getAll: async () => [] },
  runtime: {
    onInstalled: { addListener: () => {} },
    onMessage: { addListener: (fn) => { onMessage = fn; } },
  },
  contextMenus: { onClicked: { addListener: () => {} } },
  webRequest: {
    onResponseStarted: { addListener: (fn) => { onResponse = fn; } },
  },
  tabs: {
    onUpdated: { addListener: (fn) => { onTabUpdated = fn; } },
    onRemoved: { addListener: (fn) => { onTabRemoved = fn; } },
  },
  action: {
    setBadgeText: (arg) => { badges.push(arg); },
    setBadgeBackgroundColor: () => {},
  },
};

const fetch = async (url, opts) => {
  fetchCalls.push({ url, body: opts?.body ? JSON.parse(opts.body) : null, headers: opts?.headers || {} });
  return { ok: true, status: 200, json: async () => ({ ok: true, id: 'nas001', delivered: 1 }) };
};

const ctx = { chrome, fetch, URL };
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);

assert.ok(onResponse, 'background.js must register chrome.webRequest.onResponseStarted');
assert.ok(onTabUpdated && onTabRemoved, 'background.js must clear per-tab captures on navigation/close');

// 1. Feed mixed valid streams + noise (ts segment, 403 error, ad tracker)
onResponse({
  tabId: 42, statusCode: 200, url: 'https://cdn.example.com/hls/master.m3u8?auth=1',
  responseHeaders: [{ name: 'Content-Type', value: 'application/vnd.apple.mpegurl' }],
});
onResponse({
  tabId: 42, statusCode: 200, url: 'https://cdn.example.com/hls/seg_001.ts',
  responseHeaders: [{ name: 'Content-Type', value: 'video/mp2t' }],
});
onResponse({
  tabId: 42, statusCode: 403, url: 'https://cdn.example.com/denied.mp4',
  responseHeaders: [{ name: 'Content-Type', value: 'video/mp4' }],
});
onResponse({
  tabId: 42, statusCode: 200, url: 'https://ads.doubleclick.net/promo.mp4',
  responseHeaders: [{ name: 'Content-Type', value: 'video/mp4' }],
});
onResponse({
  tabId: 42, statusCode: 200, url: 'https://video.example.com/stream/play?id=99',
  responseHeaders: [{ name: 'Content-Type', value: 'video/mp4' }, { name: 'Content-Length', value: '5242880' }],
});

const captured = sessionData.capturedStreams && sessionData.capturedStreams['42'];
assert.ok(Array.isArray(captured), 'capturedStreams must persist to chrome.storage.session');
assert.equal(captured.length, 2, 'must capture exactly the HLS master and valid MP4 stream');
assert.equal(captured[0].format, 'HLS');
assert.equal(captured[1].format, 'MP4');
assert.equal(badges.at(-1).text, '2');
assert.equal(badges.at(-1).tabId, 42);

// 2. Navigation clears old tab captures & badge
onTabUpdated(42, { status: 'loading', url: 'https://other.example/page' });
assert.equal((sessionData.capturedStreams['42'] || []).length, 0);
assert.equal(badges.at(-1).text, '');

// 3. Push extracted item to Web queue & direct NAS save messages
(async () => {
  const pushRes = await new Promise((resolve) =>
    onMessage({ type: 'OMNIDOWN_PUSH_TO_QUEUE', item: { task_id: 't99', title: 'Demo' } }, {}, resolve)
  );
  assert.equal(pushRes.ok, true);
  assert.equal(fetchCalls[0].url, 'https://nas.example/api/v1/queue/push');
  assert.equal(fetchCalls[0].headers['X-OmniDown-Key'], 'k1');

  const nasRes = await new Promise((resolve) =>
    onMessage({ type: 'OMNIDOWN_SAVE_TO_NAS', url: 'https://x.com/u/status/1', token: null }, {}, resolve)
  );
  assert.equal(nasRes.ok, true);
  assert.equal(fetchCalls[1].url, 'https://nas.example/api/v1/nas/save');
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        ["node", "-e", script, str(EXT / "background.js")],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_background_mv3_cold_restart_hydrates_session_and_handles_reload_spa_and_query():
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let onResponse = null;
let onTabUpdated = null;
let onMessage = null;
const badges = [];
// Simulate pre-existing session storage surviving an MV3 service worker sleep/restart
const sessionData = {
  access: { server: 'https://nas.example', key: 'k1' },
  capturedStreams: {
    '10': [{ url: 'https://other-tab.example/keep.mp4', source: '后台嗅探', format: 'MP4' }],
    '42': [{ url: 'https://video.example/first.mp4', source: '后台嗅探', format: 'MP4' }],
  },
};

const chrome = {
  storage: {
    local: { get: async () => ({ serverUrl: 'https://nas.example' }) },
    session: {
      get: async (keys) => {
        if (typeof keys === 'string') return { [keys]: structuredClone(sessionData[keys]) };
        return structuredClone(sessionData);
      },
      set: async (patch) => Object.assign(sessionData, structuredClone(patch)),
    },
  },
  cookies: { getAll: async () => [] },
  runtime: {
    onInstalled: { addListener: () => {} },
    onMessage: { addListener: (fn) => { onMessage = fn; } },
  },
  contextMenus: { onClicked: { addListener: () => {} } },
  webRequest: { onResponseStarted: { addListener: (fn) => { onResponse = fn; } } },
  tabs: {
    onUpdated: { addListener: (fn) => { onTabUpdated = fn; } },
    onRemoved: { addListener: () => {} },
  },
  action: {
    setBadgeText: (arg) => { badges.push(arg); },
    setBadgeBackgroundColor: () => {},
  },
};

const ctx = { chrome, fetch: async () => ({ ok: true, json: async () => ({}) }), URL, setTimeout, clearTimeout };
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);

(async () => {
  // New stream arrives right after SW cold start
  onResponse({
    tabId: 42, statusCode: 200, url: 'https://video.example/second.m3u8',
    responseHeaders: [{ name: 'Content-Type', value: 'application/vnd.apple.mpegurl' }],
  });
  await new Promise((r) => setTimeout(r, 30));

  // Tab 10 MUST still exist, and Tab 42 MUST retain BOTH first.mp4 and second.m3u8!
  assert.equal(sessionData.capturedStreams['10']?.length, 1, 'SW restart wiped other tab captures');
  assert.equal(sessionData.capturedStreams['42']?.length, 2, 'SW restart wiped prior captures on same tab');

  // Query via OMNIDOWN_GET_CAPTURED_STREAMS message
  const got = await new Promise((resolve) =>
    onMessage({ type: 'OMNIDOWN_GET_CAPTURED_STREAMS', tabId: 42 }, {}, resolve)
  );
  assert.equal(got?.ok, true, 'OMNIDOWN_GET_CAPTURED_STREAMS must be handled');
  assert.equal(got.streams.length, 2);

  // Same-URL reload (status: loading WITHOUT url) must clear tab 42
  onTabUpdated(42, { status: 'loading' });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal((sessionData.capturedStreams['42'] || []).length, 0, 'reload without url must clear captures');

  // SPA navigation (url change WITHOUT status: loading) must clear tab 42
  onResponse({
    tabId: 42, statusCode: 200, url: 'https://video.example/spa1.mp4',
    responseHeaders: [{ name: 'Content-Type', value: 'video/mp4' }, { name: 'Content-Length', value: '99999' }],
  });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(sessionData.capturedStreams['42'].length, 1);
  onTabUpdated(42, { url: 'https://site.example/watch?v=next' });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal((sessionData.capturedStreams['42'] || []).length, 0, 'SPA url change must clear captures');
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        ["node", "-e", script, str(EXT / "background.js")],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"

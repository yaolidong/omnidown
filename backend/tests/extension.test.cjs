const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

function extension() {
  const calls = [];
  const site = 'https://x.com/example/status/42';
  const backend = 'https://service.example';
  let reads = 0;
  const addListener = () => {};
  const chrome = {
    storage: {
      local: {get: async () => ({serverUrl: backend, autoCookie: true, syncCookieToServer: true})},
      session: {get: async () => ({})}
    },
    cookies: {getAll: async () => { reads++; return [{name:'fixture', value:'sample'}]; }},
    runtime: {onInstalled: {addListener}, onMessage: {addListener}},
    contextMenus: {onClicked: {addListener}},
  };
  const fetch = async (url, opts) => {
    calls.push({url, req: JSON.parse(opts.body)});
    return {ok:true, json:async () => ({items:[]})};
  };
  const context = {chrome, fetch, URL};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../browser_extension/background.js'), 'utf8'), context);
  return {calls, site, backend, run: context.sendUrlToOmniDown, reads: () => reads};
}

test('no automatic login or sync after migration from an older installation', async () => {
  const ext = extension();
  await ext.run(ext.site);
  assert.equal(ext.reads(), 0);
  assert.equal(ext.calls.length, 1);
  assert.equal(ext.calls[0].req.cookies, null);
});
test('consent is scoped to the requested URL and the selected service', async () => {
  const ext = extension();
  await ext.run(ext.site, {url: ext.site, server: ext.backend});
  assert.equal(ext.calls[0].req.cookies.twitter_x, 'fixture=sample');
  await ext.run(ext.site, {url: ext.site, server:'https://different.example'});
  assert.equal(ext.calls[1].req.cookies, null);
  assert.equal(ext.reads(), 1);
  assert.equal(ext.calls.length, 2);
});
test('bilibili and youtube URLs receive their own scoped platform keys', async () => {
  const ext = extension();
  const bili = 'https://www.bilibili.com/video/BV1xx411c7mD';
  const yt = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ';
  await ext.run(bili, {url: bili, server: ext.backend});
  await ext.run(yt, {url: yt, server: ext.backend});
  assert.equal(ext.calls[0].req.cookies.bilibili, 'fixture=sample');
  assert.equal(ext.calls[1].req.cookies.youtube, 'fixture=sample');
});

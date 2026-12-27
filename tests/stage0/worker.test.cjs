// Exercise extension policy offline. No grant is injected into a running browser.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const crypto = require("node:crypto");

async function fixture() {
  const origin = "http://127.0.0.1:8080";
  const config = { host: "unused", origin, guards: { A: origin + "/A/guard" } };
  const listeners = {};
  const on = (key) => ({
    addListener(fn) {
      listeners[key] = fn;
    },
  });
  const url = "chrome-extension://test/popup.html";
  const chrome = {
    action: { setBadgeText() {} },
    storage: { local: { get: async () => ({}), set: async () => {} } },
    windows: { onFocusChanged: on("focus"), getAll: async () => [] },
    tabs: {
      query: async () => [
        { id: 1, active: true, windowId: 5, url: config.guards.A },
      ],
      onActivated: on("activated"),
      onRemoved: on("removed"),
      onCreated: on("created"),
      onUpdated: on("updated"),
    },
    debugger: {
      onDetach: on("detach"),
      onEvent: on("event"),
      detach: async () => {},
    },
    runtime: {
      id: "test",
      getURL: () => url,
      onMessage: on("popup"),
      connectNative: () => ({
        onDisconnect: on("disconnect"),
        onMessage: on("command"),
        postMessage() {},
      }),
    },
  };
  let now = 0;
  const ctx = vm.createContext({
    chrome,
    config,
    crypto,
    performance: { now: () => now },
    importScripts() {},
    setTimeout,
  });
  vm.runInContext(fs.readFileSync("dist/worker.js", "utf8"), ctx);
  await new Promise(setImmediate);
  const call = (op, n = 1, extra = {}) =>
    ctx.handle({ op, proof: String(n).padStart(64, "0"), ...extra });
  function decide(id, decision, sender = { id: "test", url }) {
    listeners.popup({ id, decision }, sender, () => {});
  }
  return { chrome, call, decide, listeners, tick: (ms) => (now += ms) };
}
test("only the extension popup can resolve a pending request", async () => {
  const { call, tick, decide } = await fixture();
  await assert.rejects(call("start"), /profile_cooling_down/);
  tick(6000);
  const { id, exit, dispatched } = await call("start");
  assert.equal(exit, 3);
  assert.equal(dispatched, false);
  await assert.rejects(call("open"), /pending/);
  await assert.rejects(call("Allow"), /pending/);
  decide(id, "Allow", { id: "test", url: "http://127.0.0.1:8080" });
  assert.equal((await call("status")).state, "pending");
  decide(id, "Deny");
  decide(id, "Allow");
  await assert.rejects(call("open"), /denied/);
});
test("stop revokes active, waiting and idle clients and prevents late Allow", async () => {
  const { call, tick, decide, listeners } = await fixture();
  tick(6000);
  for (const n of [1, 2]) decide((await call("start", n)).id, "Allow");
  const { id } = await call("start", 3);
  const wait = call("wait", 3, { requestId: id });
  listeners.detach({ tabId: 42 }, "canceled_by_user");
  await assert.rejects(wait, /profile_stopped/);
  decide(id, "Allow");
  for (const n of [1, 2, 3])
    await assert.rejects(call("open", n), /profile_stopped/);
  tick(5999);
  await assert.rejects(call("start", 4), /profile_cooling_down/);
  tick(1);
  assert.equal((await call("start", 4)).exit, 3);
  await assert.rejects(call("open", 1), /profile_stopped/);
});
test("session stop and broker loss have different scopes", async () => {
  const { call, tick, decide, listeners } = await fixture();
  tick(6000);
  const a = await call("start"),
    b = await call("start", 2);
  decide(a.id, "Allow");
  decide(b.id, "Allow");
  await assert.rejects(call("wait", 2, { requestId: a.id }), /unknown_request/);
  await call("stop");
  assert.equal((await call("status", 2)).state, "active");
  listeners.disconnect();
  assert.equal((await call("status")).state, "session_stopped");
  assert.equal((await call("status", 2)).state, "connection_reset");
});

async function attachedFixture() {
  const f = await fixture();
  const { chrome, call, tick, decide } = f;
  tick(6000);
  const grant = await call("start");
  decide(grant.id, "Allow");
  const window = { id: 5, type: "normal" };
  let tab;
  chrome.windows.getLastFocused = chrome.windows.get = async () => window;
  chrome.tabs.create = async ({ url }) =>
    (tab = { id: 9, active: false, status: "complete", windowId: 5, url });
  chrome.tabs.get = async (id) =>
    id === 1 ? (await chrome.tabs.query())[0] : { ...tab };
  chrome.debugger.attach = async () => {};
  chrome.debugger.sendCommand = async () => ({
    frameTree: { frame: { id: "top" } },
  });
  await call("open", 1, { run: "A0123456789abcdef", page: "start" });
  return { ...f, tab, window };
}
test("rejects navigation during the window lookup before a snapshot or close", async () => {
  for (const op of ["snapshot", "close"]) {
    const { chrome, call, listeners, tab, window } = await attachedFixture();
    let sent = 0;
    chrome.windows.get = async () => {
      tab.url = "https://example.org/";
      listeners.updated(9, { url: tab.url });
      return window;
    };
    chrome.debugger.sendCommand = chrome.tabs.remove = async () => {
      sent++;
    };
    await assert.rejects(call(op), /stale_ref/);
    assert.equal(sent, 0);
  }
});
test("checks the exact run and inactive state again before returning a snapshot", async () => {
  for (const change of [
    { active: true },
    { url: "http://127.0.0.1:8080/A9999999999999999/start" },
  ]) {
    const { chrome, call, tab } = await attachedFixture();
    chrome.debugger.sendCommand = async () => {
      Object.assign(tab, change);
      return { nodes: [] };
    };
    await assert.rejects(call("snapshot"), /wrong_target/);
  }
});
test("revocation while a read is in flight drops both the response and queued close", async () => {
  const { chrome, call, listeners } = await attachedFixture();
  let closed = false;
  chrome.tabs.remove = async () => {
    closed = true;
  };
  chrome.debugger.sendCommand = async () => {
    listeners.detach({ tabId: 9 }, "canceled_by_user");
    return { nodes: [] };
  };
  const results = await Promise.allSettled([call("snapshot"), call("close")]);
  for (const result of results)
    assert.match(result.reason.message, /profile_stopped/);
  assert.equal(closed, false);
});
test("detach alone cannot confirm that a tab was closed", async () => {
  const { chrome, call, listeners } = await attachedFixture();
  chrome.tabs.remove = async () =>
    listeners.detach({ tabId: 9 }, "target_closed");
  await assert.rejects(call("close"), /outcome_unknown/);
});
test("reject cleanup when an unrelated tab or copied guard URL is present", async () => {
  const { call, chrome } = await attachedFixture();
  chrome.windows.getAll = async () => [{ id: 5 }];
  const [guard] = await chrome.tabs.query();
  assert.equal((await call("inventory")).safe, true);
  for (const url of [guard.url, "https://example.org/"]) {
    chrome.tabs.query = async () => [guard, { ...guard, id: 2, url }];
    assert.equal((await call("inventory")).safe, false);
  }
});

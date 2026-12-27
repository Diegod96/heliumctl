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
    windows: { getAll: async () => [] },
    tabs: {
      query: async () => [{ url: config.guards.A }],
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
  return { call, decide, listeners, tick: (ms) => (now += ms) };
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

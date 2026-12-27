// Exercise extension policy offline. No grant is injected into a running browser.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const crypto = require("node:crypto");

async function fixture() {
  const origin = "http://127.0.0.1:8080";
  const config = { host: "unused", origin, guards: { A: origin + "/A/guard" } };
  const listeners = {},
    messages = [];
  const on = (key) => ({
    addListener(fn) {
      listeners[key] = fn;
    },
  });
  const url = "chrome-extension://test/popup.html";
  const chrome = {
    action: { setBadgeText() {} },
    storage: { local: { get: async () => ({}), set: async () => {} } },
    windows: {
      onFocusChanged: on("focus"),
      onCreated: on("windowCreated"),
      onRemoved: on("windowRemoved"),
      getAll: async () => [],
    },
    tabs: {
      query: async () => [
        { id: 1, active: true, windowId: 5, url: config.guards.A },
      ],
      onActivated: on("activated"),
      onMoved: on("moved"),
      onDetached: on("detached"),
      onAttached: on("attached"),
      onReplaced: on("replaced"),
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
        postMessage: (m) => messages.push(m),
      }),
    },
  };
  let now = 0;
  const ctx = vm.createContext({
    chrome,
    config,
    crypto,
    performance: { now: () => now },
    Date: { now: () => now },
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
  const tick = (ms) => (now += ms);
  return { chrome, call, decide, listeners, messages, tick };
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

async function attachedFixture(clients = 1) {
  const f = await fixture();
  const { chrome, call, tick, decide } = f;
  tick(6000);
  const window = { id: 5, type: "normal" };
  const tabs = new Map();
  chrome.windows.get = async () => window;
  chrome.tabs.create = async ({ url }) => {
    const id = 9 + tabs.size;
    tabs.set(id, { id, active: false, status: "complete", windowId: 5, url });
    return tabs.get(id);
  };
  chrome.tabs.get = async (id) =>
    id === 1 ? (await chrome.tabs.query())[0] : { ...tabs.get(id) };
  chrome.debugger.attach = async () => {};
  chrome.debugger.sendCommand = async () => ({
    frameTree: { frame: { id: "top" } },
  });
  for (let n = 1; n <= clients; n++) decide((await call("start", n)).id, "Allow");
  for (let n = 1; n <= clients; n++) await call("open", n, page);
  return { ...f, tab: tabs.get(9), window };
}
const page = { run: "A0123456789abcdef", page: "start" };
test("record attach attempts and never reattach after Stop and navigation", async () => {
  const { call, chrome, listeners, messages } = await attachedFixture();
  assert.deepEqual(messages.filter((m) => m.event === "attach").map((m) => m.tabId), [9]);
  let attempts = 0;
  chrome.debugger.attach = async () => { attempts++; };
  listeners.detach({ tabId: 9 }, "canceled_by_user");
  listeners.updated(9, { status: "loading" });
  listeners.updated(9, { status: "complete" });
  await assert.rejects(call("open", 1, page), /profile_stopped/);
  await assert.rejects(call("snapshot"), /profile_stopped/);
  assert.equal(attempts, 0);
  assert.deepEqual(messages.filter((m) => m.event).map((m) => m.event), ["attach", "detach"]);
});
// Answer the commands behind a snapshot and click. Returns the delivered input.
function clickable(chrome, hitTest = () => {}) {
  const sent = [];
  chrome.debugger.sendCommand = async ({ tabId }, method, { type }) => {
    if (method === "Input.dispatchMouseEvent") sent.push([tabId, type]);
    if (method === "DOM.getNodeForLocation") await hitTest(tabId);
    return {
      nodes: [
        { role: { value: "button" }, name: { value: "Go" }, backendDOMNodeId: 3 },
      ],
      model: { content: [0, 0, 2, 0, 2, 2, 0, 2] },
      backendNodeId: 3,
      frameId: "top",
    };
  };
  return sent;
}
function deferred() {
  let resolve;
  return { promise: new Promise((r) => (resolve = r)), resolve };
}
const pause = (ms) => new Promise((r) => setTimeout(r, ms));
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
test("input requires a compositor frame from the same document before measurement", async () => {
  for (const change of ["lost", "navigated", "none"]) {
    const { chrome, call, listeners } = await attachedFixture();
    const sent = clickable(chrome);
    const { ref } = await call("snapshot");
    const send = chrome.debugger.sendCommand;
    const calls = [];
    chrome.debugger.sendCommand = async (target, method, params) => {
      calls.push(method);
      if (method === "Page.captureScreenshot") {
        assert.equal(target.tabId, 9);
        assert.equal(params.clip.width * params.clip.height, 1);
        if (change === "lost") throw new Error("no frame");
        if (change === "navigated") listeners.updated(9, { status: "loading" });
      }
      return send(target, method, params);
    };
    const act = call("click", 1, { ref });
    if (change === "none") {
      await act;
      assert.deepEqual(calls.slice(0, 2), ["Page.captureScreenshot", "DOM.getBoxModel"]);
      assert.equal(sent.length, 2);
    } else {
      await assert.rejects(act, change === "lost" ? /no frame/ : /stale_ref/);
      assert.deepEqual(calls, ["Page.captureScreenshot"]);
      assert.equal(sent.length, 0);
    }
  }
});
test("tab changes stop a click in validation and a queued one", async () => {
  for (const event of ["activated", "moved", "detached", "removed", "replaced"])
    for (const phase of ["window", "tab", "hit"]) {
      const { chrome, call, listeners } = await attachedFixture();
      let armed = false;
      const disturb = (at) => {
        if (!armed || at !== phase) return;
        armed = false;
        if (event === "replaced") listeners.replaced(11, 9);
        else listeners[event](9, {});
      };
      const sent = clickable(chrome, () => disturb("hit"));
      for (const [api, at] of [
        [chrome.windows, "window"],
        [chrome.tabs, "tab"],
      ]) {
        const get = api.get;
        api.get = async (id) => {
          const value = await get(id);
          disturb(at);
          return value;
        };
      }
      const { ref } = await call("snapshot");
      armed = true;
      const clicks = [call("click", 1, { ref }), call("click", 1, { ref })];
      for (const { reason } of await Promise.allSettled(clicks))
        assert.match(String(reason), /stale_ref/, event + " " + phase);
      assert.equal(sent.length, 0);
    }
});
test("a lost input acknowledgment invalidates queued clicks and the old reference", async () => {
  for (const lost of ["mousePressed", "mouseReleased"]) {
    const { chrome, call } = await attachedFixture();
    const sent = clickable(chrome);
    const send = chrome.debugger.sendCommand;
    chrome.debugger.sendCommand = async (target, method, params) => {
      const result = await send(target, method, params);
      if (params.type === lost) throw new Error("lost acknowledgment");
      return result;
    };
    const { ref } = await call("snapshot");
    const click = () => call("click", 1, { ref });
    const [first, queued] = await Promise.allSettled([click(), click()]);
    assert.match(String(first.reason), /outcome_unknown/);
    assert.match(String(queued.reason), /stale_ref/);
    await assert.rejects(click(), /stale_ref/);
    const expected = [[9, "mousePressed"]];
    if (lost === "mouseReleased") expected.push([9, "mouseReleased"]);
    assert.deepEqual(sent, expected);
  }
});
test("a closing tab holds other clients until its removal and absence are confirmed", async () => {
  const { chrome, call, listeners } = await attachedFixture(2);
  const hit = deferred(),
    testing = deferred();
  let hold = true;
  const sent = clickable(chrome, () => {
    testing.resolve();
    return hold && hit.promise;
  });
  const { ref } = await call("snapshot", 2);
  const [guard] = await chrome.tabs.query();
  let open = [guard, { ...guard, id: 9 }];
  chrome.tabs.query = async () => open;
  const click = call("click", 2, { ref });
  await testing.promise;
  chrome.tabs.remove = async () => listeners.detach({ tabId: 9 }, "target_closed");
  const close = call("close");
  await pause(10);
  hold = false;
  hit.resolve();
  await pause(50);
  assert.equal(sent.length, 0);
  listeners.removed(9);
  await pause(50);
  assert.equal(sent.length, 0);
  open = [guard];
  assert.equal((await close).closed, 9);
  assert.equal((await click).exit, 0);
  assert.deepEqual(sent, [
    [10, "mousePressed"],
    [10, "mouseReleased"],
  ]);
});
test("an unconfirmed close stops every client", async () => {
  for (const remove of [
    ({ detach }) => detach({ tabId: 9 }, "target_closed"),
    ({ removed }) => removed(9),
    () => Promise.reject(new Error("remove failed")),
  ]) {
    const { chrome, call, listeners } = await attachedFixture(2);
    const sent = clickable(chrome);
    const { ref } = await call("snapshot", 2);
    chrome.tabs.remove = async () => remove(listeners);
    await assert.rejects(call("close"), /outcome_unknown/);
    await assert.rejects(call("click", 2, { ref }), /profile_stopped/);
    assert.equal(sent.length, 0);
  }
});
test("closing the last tab resets others at once and holds from the detach", async () => {
  const { chrome, call, decide, listeners, messages, tick } =
    await attachedFixture();
  decide((await call("start", 2)).id, "Allow");
  chrome.tabs.remove = async () => {
    listeners.detach({ tabId: 9 }, "target_closed");
    assert.equal((await call("status", 2)).state, "profile_reset");
    tick(10);
    listeners.removed(9);
  };
  assert.equal((await call("close")).closed, 9);
  listeners.command({ op: "start", id: "r", proof: "3".padStart(64, "0") });
  await pause(0);
  const { at } = messages.find((m) => m.event === "detach");
  const failed = messages.at(-1);
  assert.equal(failed.error, "profile_cooling_down");
  assert.equal(failed.at, at + 10);
  assert.equal(failed.until, at + 6000);
  assert.equal(failed.at + failed.delay, failed.until);
});
// Client 1 has tab 9 attached while the attach of client 2's tab 10 is pending.
async function attachingFixture() {
  const f = await attachedFixture();
  f.decide((await f.call("start", 2)).id, "Allow");
  const attach = deferred(),
    started = deferred();
  f.chrome.debugger.attach = () => (started.resolve(), attach.promise);
  const open = f.call("open", 2, page);
  open.catch(() => {});
  await started.promise;
  return { ...f, attach, open };
}
test("an attach that lands after a reset is detached before a new hold", async () => {
  const { chrome, call, listeners, tick, attach, open } =
    await attachingFixture();
  const detach = deferred();
  const detached = [];
  chrome.debugger.detach = ({ tabId }) => (detached.push(tabId), detach.promise);
  listeners.detach({ tabId: 9 }, "canceled_by_user");
  tick(6000);
  await assert.rejects(call("start", 3), /profile_cooling_down/);
  attach.resolve();
  await pause(0);
  assert.deepEqual(detached, [10]);
  tick(6000);
  await assert.rejects(call("start", 3), /profile_cooling_down/);
  detach.resolve();
  await assert.rejects(open, /profile_stopped/);
  await pause(0);
  tick(5999);
  await assert.rejects(call("start", 3), /profile_cooling_down/);
  tick(1);
  assert.equal((await call("start", 3)).exit, 3);
});
test("a native Stop during an attach allows new grants after the hold", async () => {
  for (const order of [
    [9, 10],
    [10, 9],
  ]) {
    const { chrome, call, listeners, tick, attach, open } =
      await attachingFixture();
    chrome.debugger.detach = async () => {
      throw new Error("not attached");
    };
    for (const tabId of order) listeners.detach({ tabId }, "canceled_by_user");
    attach.resolve();
    await assert.rejects(open, /profile_stopped/);
    await pause(0);
    tick(6000);
    assert.equal((await call("start", 3)).exit, 3);
  }
});
test("an attach that lands after its session expires is detached", async () => {
  const { chrome, attach, open, tick } = await attachingFixture();
  const detached = [];
  chrome.debugger.detach = async ({ tabId }) => detached.push(tabId);
  tick(300000);
  attach.resolve();
  await assert.rejects(open, /expired/);
  await pause(0);
  assert.deepEqual(detached, [10]);
});
test("a rejected detach stops the profile until the browser confirms it", async () => {
  const { chrome, call, listeners, tick } = await attachedFixture(2);
  chrome.debugger.detach = async ({ tabId }) => {
    if (tabId === 9) throw new Error("not attached");
  };
  await call("stop");
  await pause(0);
  assert.equal((await call("status", 2)).state, "profile_stopped");
  tick(60000);
  await assert.rejects(call("start", 3), /profile_cooling_down/);
  listeners.detach({ tabId: 9 }, "canceled_by_user");
  tick(6000);
  assert.equal((await call("start", 3)).exit, 3);
});
test("reject cleanup when tabs or windows change during the inventory", async () => {
  for (const [event, info] of [
    ["created"],
    ["removed"],
    ["attached"],
    ["replaced"],
    ["updated", { status: "loading" }],
    ["updated", { url: "https://example.org/" }],
    ["windowCreated"],
  ]) {
    const { chrome, call, listeners } = await attachedFixture();
    chrome.windows.getAll = async () => {
      listeners[event]({ id: 2 }, info);
      return [{ id: 5 }];
    };
    assert.equal((await call("inventory")).safe, false, event);
  }
});

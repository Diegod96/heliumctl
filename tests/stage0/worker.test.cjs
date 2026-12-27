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
  const clock = { rate: 1 };
  const ctx = vm.createContext({
    chrome,
    config,
    crypto,
    performance: { now: () => now },
    Date: { now: () => now },
    importScripts() {},
    setTimeout: (fn, ms) => setTimeout(fn, ms / clock.rate),
    setInterval,
    clearTimeout,
    clearInterval,
  });
  vm.runInContext(fs.readFileSync("dist/worker.js", "utf8"), ctx);
  await new Promise(setImmediate);
  const call = (op, n = 1, extra = {}) =>
    ctx.handle({ op, proof: String(n).padStart(64, "0"), ...extra });
  function decide(id, decision, sender = { id: "test", url }) {
    listeners.popup({ id, decision }, sender, () => {});
  }
  const tick = (ms) => (now += ms);
  return { chrome, call, clock, decide, listeners, messages, tick };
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
    const { chrome, call, clock, listeners } = await attachedFixture(2);
    const sent = clickable(chrome);
    const { ref } = await call("snapshot", 2);
    clock.rate = 20;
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
// Tab 9 ready to click, with its page events and a hook on each input delivery.
async function dialogFixture(clients = 1) {
  const f = await attachedFixture(clients);
  const sent = clickable(f.chrome);
  const methods = [];
  const send = f.chrome.debugger.sendCommand;
  const hook = { input: () => {} };
  f.chrome.debugger.sendCommand = async (target, method, params) => {
    methods.push(method);
    const result = await send(target, method, params);
    if (method === "Input.dispatchMouseEvent") await hook.input(params.type);
    return result;
  };
  const emit = (name, args = {}, tabId = 9) =>
    f.listeners.event({ tabId }, "Page." + name, args);
  const { ref } = await f.call("snapshot");
  f.tick(1);
  const click = () => f.call("click", 1, { ref });
  // Results come from another realm, so compare plain copies.
  const plain = async (work) => JSON.parse(JSON.stringify(await work));
  return { ...f, sent, methods, hook, emit, click, plain };
}
test("a dialog is reported while the input acknowledgment is still blocked", async () => {
  for (const blocked of ["mousePressed", "mouseReleased"])
    for (const type of ["alert", "confirm", "prompt"]) {
      const { call, click, emit, hook, messages, methods, sent } =
        await dialogFixture();
      const ack = deferred();
      hook.input = (input) => {
        if (input !== blocked) return;
        emit("javascriptDialogOpening", { type });
        return ack.promise;
      };
      const first = click();
      const queued = assert.rejects(click(), /dialog_open/);
      await assert.rejects(first, ({ message, events }) => {
        assert.equal(message, "outcome_unknown");
        assert.deepEqual([...events], ["dialog_open"]);
        return true;
      });
      await queued;
      const seen = messages.filter((m) => m.event === "dialog_open");
      assert.deepEqual([seen.length, seen[0].tabId, seen[0].type], [1, 9, type]);
      for (const op of ["snapshot", "capture", "close"])
        await assert.rejects(call(op), /dialog_open/);
      const delivered = sent.length;
      emit("javascriptDialogClosed", { result: true });
      ack.resolve();
      await pause(30);
      await assert.rejects(click(), /stale_ref/);
      assert.equal(sent.length, delivered);
      assert.equal(delivered, blocked === "mousePressed" ? 1 : 2);
      assert.ok(!methods.includes("Page.handleJavaScriptDialog"));
      assert.ok((await call("snapshot")).ref);
    }
});
test("a dialog that closes itself is still reported with an acknowledged click", async () => {
  const { click, emit, hook, plain } = await dialogFixture();
  hook.input = (input) => {
    if (input !== "mouseReleased") return;
    emit("javascriptDialogOpening", { type: "confirm" });
    emit("javascriptDialogClosed", { result: false });
  };
  assert.deepEqual(await plain(click()), {
    event: "dialog_open",
    effect: "confirmed",
    events: ["dialog_open", "dialog_closed"],
  });
});
test("a dialog during a read ends the read without any input", async () => {
  const { chrome, call, emit, sent } = await dialogFixture();
  chrome.debugger.sendCommand = () => {
    emit("javascriptDialogOpening", { type: "alert" });
    return new Promise(() => {});
  };
  await assert.rejects(call("snapshot"), /dialog_open/);
  assert.equal(sent.length, 0);
});
test("a Stop while a dialog blocks the click reports the event but no success", async () => {
  const { click, emit, hook, listeners } = await dialogFixture();
  hook.input = () => {
    emit("javascriptDialogOpening", { type: "alert" });
    listeners.detach({ tabId: 9 }, "canceled_by_user");
    throw new Error("detached");
  };
  await assert.rejects(click(), ({ message, events }) => {
    assert.equal(message, "outcome_unknown");
    assert.deepEqual([...events], ["dialog_open"]);
    return true;
  });
});
test("beforeunload holds a close until a person decides, without a second close", async () => {
  for (const leave of [false, true]) {
    const { chrome, call, emit, listeners, methods } = await dialogFixture();
    let removals = 0;
    const gone = () => {
      listeners.detach({ tabId: 9 }, "target_closed");
      listeners.removed(9);
    };
    chrome.tabs.remove = () => {
      if (++removals === 1) emit("javascriptDialogOpening", { type: "beforeunload" });
      else gone();
      return removals === 1 ? new Promise(() => {}) : Promise.resolve();
    };
    const first = assert.rejects(call("close"), /dialog_open/);
    await pause(0);
    const second = assert.rejects(call("close"), /dialog_open/);
    if (!leave) emit("javascriptDialogClosed", { result: false });
    await Promise.all([first, second]);
    assert.equal(removals, 1);
    assert.equal((await call("status")).state, "active");
    if (leave) emit("javascriptDialogClosed", { result: true });
    if (leave) {
      await assert.rejects(call("close"), /closing/);
      gone();
      await pause(30);
      assert.equal((await call("status")).state, "tab_closed");
      assert.equal(removals, 1);
    } else {
      assert.ok((await call("snapshot")).ref);
      assert.equal((await call("close")).closed, 9);
      assert.equal(removals, 2);
    }
    assert.ok(!methods.includes("Page.handleJavaScriptDialog"));
  }
});
test("a close accepted without a removal stops the profile within its limit", async () => {
  const { chrome, call, clock, emit } = await dialogFixture(2);
  chrome.tabs.remove = () => new Promise(() => {});
  clock.rate = 20; // The five second limit passes in 250 ms.
  const close = assert.rejects(call("close"), /dialog_open/);
  await pause(0);
  emit("javascriptDialogOpening", { type: "beforeunload" });
  await close;
  await pause(300);
  assert.equal((await call("status")).state, "active"); // No limit on the person.
  emit("javascriptDialogClosed", { result: true });
  await assert.rejects(call("snapshot"), /closing/);
  await pause(300);
  for (const n of [1, 2])
    assert.equal((await call("status", n)).state, "profile_stopped");
});
test("a removal that fails after its close was cancelled stops nobody", async () => {
  for (const when of ["cancelled", "closing again"]) {
    const { chrome, call, emit, listeners } = await dialogFixture(2);
    const [guard] = await chrome.tabs.query();
    const failures = [];
    chrome.tabs.remove = () => new Promise((_, reject) => failures.push(reject));
    const cancelled = assert.rejects(call("close"), /dialog_open/);
    await pause(0);
    emit("javascriptDialogOpening", { type: "beforeunload" });
    await cancelled;
    emit("javascriptDialogClosed", { result: false });
    if (when === "cancelled") {
      failures[0](new Error("late"));
      await pause(0);
      assert.equal((await call("status")).state, "active");
    }
    const close = call("close");
    await pause(0);
    failures[0](new Error("late"));
    await pause(30);
    chrome.tabs.query = async () => [guard];
    listeners.detach({ tabId: 9 }, "target_closed");
    listeners.removed(9);
    assert.equal((await close).closed, 9);
    failures[1](new Error("late"));
    await pause(0);
    assert.equal((await call("status", 2)).state, "active");
  }
});
test("a blocked close is reported while another tab's removal is unconfirmed", async () => {
  const { chrome, call, emit, listeners } = await dialogFixture(2);
  const removing = deferred();
  chrome.tabs.remove = async (id) => {
    if (id === 9) return removing.resolve();
    listeners.detach({ tabId: 10 }, "target_closed");
    emit("javascriptDialogOpening", { type: "beforeunload" });
  };
  const blocked = assert.rejects(call("close"), /dialog_open/);
  await removing.promise;
  const other = call("close", 2);
  await blocked;
  listeners.removed(10);
  assert.equal((await other).closed, 10);
  assert.equal((await call("status")).state, "active");
});
test("a close that a dialog did not stop still reports the dialog", async () => {
  const { chrome, call, emit, listeners } = await dialogFixture();
  chrome.tabs.remove = async () => {
    emit("javascriptDialogOpening", { type: "beforeunload" });
    emit("javascriptDialogClosed", { result: true });
    listeners.detach({ tabId: 9 }, "target_closed");
    listeners.removed(9);
  };
  const { closed, events } = await call("close");
  assert.equal(closed, 9);
  assert.deepEqual([...events], ["dialog_open", "dialog_closed"]);
});
test("input and close that never answer end as unknown without a retry", async () => {
  for (const op of ["click", "close"]) {
    const { chrome, call, click, clock, hook, sent } = await dialogFixture();
    let removals = 0;
    chrome.tabs.remove = () => (removals++, new Promise(() => {}));
    clock.rate = 20;
    hook.input = () => pause(265); // Just past the scaled five seconds.
    await assert.rejects(op === "click" ? click() : call("close"), /outcome_unknown/);
    await pause(30);
    assert.equal(sent.length + removals, 1);
    const state = op === "click" ? "active" : "profile_stopped";
    assert.equal((await call("status")).state, state);
  }
});
test("a removal check that never confirms stops every client within its limit", async () => {
  for (const delay of [Infinity, 30]) {
    const { chrome, call, clock, listeners } = await attachedFixture(2);
    const [guard] = await chrome.tabs.query();
    let queries = 0;
    chrome.tabs.query = async () => {
      queries++;
      await (delay === Infinity ? new Promise(() => {}) : pause(delay));
      return [guard, { ...guard, id: 9 }];
    };
    chrome.tabs.remove = async () => {
      listeners.detach({ tabId: 9 }, "target_closed");
      listeners.removed(9);
    };
    clock.rate = 20; // The one second limit passes in 50 ms.
    const close = assert.rejects(call("close"), /outcome_unknown/);
    await pause(5);
    await assert.rejects(call("snapshot", 2), /profile_stopped/);
    await close;
    await pause(100);
    assert.ok(queries <= 2);
  }
});
test("a new tab is reported before the click is acknowledged and never adopted", async () => {
  for (const openerTabId of [undefined, 1]) // 1 is the active guard tab.
    for (const order of ["request first", "tab first", "late tab"]) {
      const { chrome, call, click, emit, hook, listeners, messages } =
        await dialogFixture();
      let attaches = 0;
      chrome.debugger.attach = async () => attaches++;
      const created = () => listeners.created({ id: 50, openerTabId });
      hook.input = (input) => {
        if (input !== "mouseReleased") return;
        if (order === "tab first") created();
        emit("windowOpen", { url: "receipt" });
        if (order === "request first") created();
        if (order === "late tab") return void setTimeout(created, 600);
        assert.equal(messages.at(-1).event, "new_tab_opened");
        assert.equal(messages.at(-1).tabId, 9);
      };
      const { exit, events } = await click();
      assert.equal(exit, 0);
      assert.deepEqual([...events], ["window_open_requested", "new_tab_opened"]);
      const raw = messages.find((m) => m.event === "tab_created");
      assert.deepEqual([raw.tabId, raw.openerTabId], [50, openerTabId]);
      assert.equal(attaches, 0);
      await assert.rejects(call("snapshot", 1, { tab: 50 }), /unowned/);
      const [guard] = await chrome.tabs.query();
      chrome.windows.getAll = async () => [{ id: 5 }];
      chrome.tabs.query = async () => [
        guard,
        { id: 50, windowId: 5, url: guard.url.replace("guard", "receipt") },
      ];
      assert.equal((await call("inventory")).safe, false);
    }
});
test("each request is matched once, and never to a tab others could explain", async () => {
  const { emit, listeners, messages, tick } = await dialogFixture(3);
  const opened = () =>
    messages.filter((m) => m.event === "new_tab_opened").map((m) => m.tabId);
  tick(1000);
  emit("windowOpen", {}, 9);
  tick(20);
  emit("windowOpen", {}, 10);
  tick(150);
  listeners.created({ id: 50 });
  tick(900);
  emit("windowOpen", {}, 11);
  assert.deepEqual(opened(), []);
  tick(5000); // Unanswered requests stay possible explanations until now.
  for (const id of [51, 52]) {
    tick(1500);
    emit("windowOpen", {}, 9);
    listeners.created({ id });
  }
  assert.deepEqual(opened(), [9, 9]);
  emit("windowOpen", {}, 9); // Never answered, so it must not claim a later tab.
  tick(2000);
  emit("windowOpen", {}, 9);
  for (const id of [53, 54]) listeners.created({ id });
  assert.deepEqual(opened(), [9, 9, 9]);
});
test("a new tab is matched to its request after the next click has started", async () => {
  const { call, click, emit, hook, listeners, messages, tick } =
    await dialogFixture();
  hook.input = (input) => {
    if (input === "mouseReleased") emit("windowOpen");
  };
  await click();
  hook.input = (input) => {
    if (input === "mousePressed") listeners.created({ id: 50 });
  };
  tick(620);
  const { ref } = await call("snapshot");
  const { events } = await call("click", 1, { ref });
  assert.deepEqual([...events], []); // It belongs to the click that asked.
  const asked = messages.find((m) => m.event === "window_open_requested");
  const opened = messages.filter((m) => m.event === "new_tab_opened");
  assert.deepEqual(
    opened.map((m) => [m.tabId, m.newTabId, m.requestedAt]),
    [[9, 50, asked.at]],
  );
});
test("a late tab from one click is not credited to the next click's request", async () => {
  const { call, click, emit, hook, listeners, messages, tick } =
    await dialogFixture();
  hook.input = (input) => {
    if (input === "mouseReleased") emit("windowOpen");
  };
  await click();
  tick(1500);
  hook.input = (input) => {
    if (input !== "mouseReleased") return;
    emit("windowOpen");
    listeners.created({ id: 50 });
  };
  const { ref } = await call("snapshot");
  const { events } = await call("click", 1, { ref });
  assert.deepEqual([...events], ["window_open_requested"]);
  tick(4000); // Time passing must not settle it either.
  emit("windowOpen");
  assert.ok(!messages.some((m) => m.event === "new_tab_opened"));
});
test("a delayed event for a tab the worker opened is never a page's new tab", async () => {
  const { chrome, call, click, decide, emit, hook, listeners, tick } =
    await dialogFixture(2);
  // Client 3 is stopped while its tab is being created, so nobody owns that tab.
  decide((await call("start", 3)).id, "Allow");
  const creating = deferred();
  const create = chrome.tabs.create;
  chrome.tabs.create = async (options) => {
    await call("stop", 3);
    creating.resolve();
    return { ...(await create(options)), id: 77 };
  };
  const orphan = assert.rejects(call("open", 3, page), /session_stopped/);
  await creating.promise;
  await orphan;
  tick(5000);
  hook.input = (input) => {
    if (input !== "mouseReleased") return;
    emit("windowOpen");
    for (const id of [9, 10, 77]) listeners.created({ id });
  };
  assert.deepEqual([...(await click()).events], ["window_open_requested"]);
});
test("a new tab is not claimed when it is missing, older or possibly another's", async () => {
  for (const reason of ["missing", "older", "recent", "same tick", "unasked", "other request", "other open"]) {
    const { call, chrome, click, clock, decide, emit, hook, listeners, tick } =
      await dialogFixture(2);
    // An opener is only the active tab, so naming a leased one proves nothing.
    const created = () => listeners.created({ id: 50, openerTabId: 9 });
    if (["older", "recent", "same tick"].includes(reason)) created();
    tick(reason === "recent" ? 150 : reason === "same tick" ? 0 : 1000);
    hook.input = (input) => {
      if (input !== "mouseReleased") return;
      if (reason === "unasked") return created();
      emit("windowOpen");
      if (reason === "other request") emit("windowOpen", {}, 10);
      if (reason === "other open") {
        chrome.tabs.create = () => (created(), new Promise(() => {}));
        void call("open", 3, page);
      }
      if (reason === "other request") created();
    };
    if (reason === "other open") decide((await call("start", 3)).id, "Allow");
    clock.rate = 5;
    const expected = reason === "unasked" ? [] : ["window_open_requested"];
    assert.deepEqual([...(await click()).events], expected, reason);
  }
});

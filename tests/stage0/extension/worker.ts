// Only the synthetic loopback fixture and one newly created tab per session.
declare function importScripts(...files: string[]): void;
declare const config: {
  host: string;
  origin: string;
  guards: Record<string, string>;
};
importScripts("config.js");
type Request0 = {
  op: string;
  requestId?: string;
  proof: string;
  id: string;
  run: string;
  page: string;
  ref: string;
  tab?: number;
};
type Session = {
  id: string;
  code: string;
  state: string;
  expires: number;
  idle: number;
  tab?: number;
  run?: string;
  windowId?: number;
  ref?: string;
  node?: number;
  generation: number;
  detachedAt?: number;
  events: string[];
  creationFloor?: number;
  dialog?: string;
  closing?: { timer?: number }; // The close attempt a person has not cancelled.
  queue: Promise<unknown>;
};
const sessions = new Map<string, Session>();
const attached = new Set<number>();
const attaching = new Map<number, Promise<void>>();
const removed = new Set<number>();
const created = new Map<number, string>();
const focusTrace: string[] = [];
let changes = 0;
// Recent page requests for a tab, each bound to the events of the action that made it.
type Ask = { s: Session; events: string[]; at: number; floor: number; matched?: boolean };
let asks: Ask[] = [];
let creation = 0;
let strays: { id: number; at: number; sequence: number }[] = []; // Recent tabs not matched to a request.
const made = new Set<number>(); // Every tab the worker opened, owned or not.
let creating = 0;
function changed() {
  changes++;
}
function disturbed() {
  changed();
  for (const s of leases.values()) invalidate(s);
}
chrome.tabs.onActivated.addListener(({ tabId }) => {
  focusTrace.push("tab:" + tabId);
  disturbed();
});
chrome.tabs.onMoved.addListener(disturbed);
chrome.tabs.onDetached.addListener(disturbed);
chrome.tabs.onAttached.addListener(changed);
chrome.tabs.onReplaced.addListener((_, oldId) => invalidateTab(oldId));
chrome.windows.onCreated.addListener(changed);
chrome.windows.onRemoved.addListener(changed);
chrome.windows.onFocusChanged.addListener((windowId) => {
  focusTrace.push("window:" + windowId);
});
chrome.tabs.onRemoved.addListener((id) => {
  invalidateTab(id);
  if (created.has(id)) removed.add(id);
});
const leases = new Map<number, Session>();
const sleep = (n: number) =>
  new Promise<void>((resolve) => setTimeout(resolve, n));
let alias = "";
let guardId: number | undefined;
let guardWindow: number | undefined;
let until = performance.now() + 6000;
// Detaches not yet confirmed. One that never is blocks new grants until restart.
const clearing = new Set<number>();
let classifying = 0;
let reference = 0;
let port: chrome.runtime.Port;
function fail(reason: string, events?: string[]): never {
  throw Object.assign(new Error(reason), { events });
}
function retry(at = performance.now()) {
  return Math.max(0, Math.ceil(until - at));
}
function tell(data: object) {
  try {
    port.postMessage(data);
  } catch {
    /* loss revokes all */
  }
}
// Report at once. The response to the command that caused it can be blocked.
function note(s: Session, event: string, detail = {}, events = s.events) {
  events.push(event);
  tell({ event, tabId: s.tab, at: performance.now(), ...detail });
}
function refresh() {
  const n = [...sessions.values()].filter((s) => s.state === "pending").length;
  void chrome.action.setBadgeText({ text: n ? String(n) : "" });
}
function invalidate(s: Session) {
  s.generation++;
  delete s.ref;
  delete s.node;
}
function invalidateTab(id: number) {
  changed();
  const s = owner(id);
  if (s) invalidate(s);
}
function revoke(s: Session, reason: string) {
  if (!["active", "pending"].includes(s.state)) return;
  s.state = reason;
  clearTimeout(s.closing?.timer);
  invalidate(s);
  if (s.tab !== undefined && leases.get(s.tab) === s) {
    const tabId = s.tab;
    const pending = attaching.get(tabId);
    leases.delete(tabId);
    mainFrames.delete(tabId);
    if (attached.delete(tabId) || pending) {
      clearing.add(tabId);
      void Promise.resolve(pending)
        .then(
          () => chrome.debugger.detach({ tabId }),
          () => {}, // A failed attach leaves nothing to detach.
        )
        .then(
          () => {
            s.detachedAt = performance.now();
            cleared(tabId);
          },
          () => {
            if (clearing.has(tabId)) reset("profile_stopped");
          },
        );
      if (!attached.size && !resetting) reset("profile_reset");
    }
  }
  refresh();
}
function cleared(tabId: number) {
  if (clearing.delete(tabId) && !attached.size)
    until = performance.now() + 6000;
}
let resetting = false;
function reset(reason: string, except?: Session) {
  resetting = true;
  until = performance.now() + 6000;
  for (const s of sessions.values()) if (s !== except) revoke(s, reason);
  resetting = false;
}
function expire(s: Session) {
  if (Date.now() >= Math.min(s.expires, s.idle)) revoke(s, "expired");
}
function authorized(s: Session, gen?: number) {
  expire(s);
  if (s.state !== "active") fail(s.state);
  if (gen !== undefined && gen !== s.generation)
    fail(s.dialog ? "dialog_open" : "stale_ref");
  if (s.tab !== undefined && leases.get(s.tab) !== s) fail("unowned");
}
function owner(tabId: number | undefined) {
  return tabId === undefined ? undefined : leases.get(tabId);
}
chrome.debugger.onDetach.addListener(({ tabId }, reason) => {
  const s = owner(tabId);
  tell({ event: "detach", reason, tabId, at: performance.now() });
  if (tabId !== undefined) {
    attached.delete(tabId);
    attaching.delete(tabId); // Its response can arrive after this event.
    cleared(tabId);
  }
  if (reason !== "target_closed" || !s || !s.closing)
    reset("profile_stopped");
  else void classify(tabId!, s);
});
// Stop the profile if a close has no outcome. A dialog suspends this for a person.
function limitClose(closing: { timer?: number }) {
  clearTimeout(closing.timer);
  closing.timer = setTimeout(() => reset("profile_stopped"), 5000);
}
// Hold all dispatch until the closing tab is known to be gone.
async function classify(tabId: number, s: Session) {
  classifying++;
  if (!attached.size) reset("profile_reset", s);
  let late = false;
  const confirm = async () => {
    while (!late) {
      if (
        removed.has(tabId) &&
        !(await chrome.tabs.query({})).some((t) => t.id === tabId)
      )
        return true;
      await sleep(20);
    }
    return false;
  };
  const limit = sleep(1000).then(() => !(late = true));
  const gone = await Promise.race([confirm(), limit]).catch(() => false);
  if (gone) revoke(s, "tab_closed");
  else reset("profile_stopped");
  classifying--;
}
async function settled(s: Session, gen?: number) {
  while (classifying) await sleep(20);
  authorized(s, gen);
}
chrome.debugger.onEvent.addListener(({ tabId }, method, args: any) => {
  const s = owner(tabId);
  if (!s) return;
  if (
    (method === "Page.frameNavigated" && !args.frame.parentId) ||
    (method === "Page.navigatedWithinDocument" &&
      args.frameId === mainFrames.get(tabId!))
  ) {
    invalidate(s);
    s.events.push(method);
  }
  if (method === "Page.javascriptDialogOpening") {
    s.dialog = args.type;
    clearTimeout(s.closing?.timer);
    invalidate(s);
    note(s, "dialog_open", { type: args.type });
  }
  if (method === "Page.javascriptDialogClosed") {
    if (s.dialog === "beforeunload" && !args.result) delete s.closing;
    if (s.closing) limitClose(s.closing);
    delete s.dialog;
    note(s, "dialog_closed", { accepted: args.result });
  }
  if (method === "Page.windowOpen") {
    const at = performance.now();
    asks.push({ s, events: s.events, at, floor: s.creationFloor ?? creation });
    note(s, "window_open_requested", { at });
    claimTab();
  }
});
const mainFrames = new Map<number, string>();
chrome.tabs.onCreated.addListener((tab) => {
  changed();
  const { id, openerTabId } = tab;
  const at = performance.now();
  tell({ event: "tab_created", tabId: id, openerTabId, at });
  strays.push({ id: id!, at, sequence: ++creation });
  claimTab();
});
// Chromium names the active tab as opener, or none, when a background tab opens one.
// Match one request and one new tab within a second of each other. Any other action's
// unmatched request in the five seconds before the tab leaves it unattributed.
function claimTab() {
  if (creating) return; // The new tab may be the worker's own.
  const now = performance.now();
  asks = asks.filter((a) => now - a.at < 6000);
  strays = strays.filter((t) => now - t.at < 1000 && !made.has(t.id));
  for (const ask of asks) {
    const { s, events, at } = ask;
    const [tab, ...more] = strays.filter(
      (t) => t.sequence > ask.floor && Math.abs(t.at - at) < 1000,
    );
    if (
      !tab ||
      more.length ||
      ask.matched ||
      owner(s.tab) !== s ||
      asks.some(
        (o) => !o.matched && o.events !== events && o.at > tab.at - 5000,
      )
    )
      continue;
    ask.matched = true;
    strays = strays.filter((t) => t !== tab);
    note(s, "new_tab_opened", { newTabId: tab.id, requestedAt: at }, events);
  }
}
chrome.tabs.onUpdated.addListener((id, info) => {
  if (info.status !== "loading" && !info.url) return;
  invalidateTab(id);
});
chrome.runtime.onMessage.addListener((m, sender, respond) => {
  if (
    sender.id !== chrome.runtime.id ||
    sender.url !== chrome.runtime.getURL("popup.html") ||
    sender.tab
  )
    return;
  const all = [...sessions.values()];
  for (const s of all) expire(s);
  if (m.list) {
    respond(
      all
        .filter((s) => ["pending", "active"].includes(s.state))
        .map(({ id, code, state, expires }) => ({
          id,
          code,
          state,
          expires,
          alias,
          origin: config.origin,
        })),
    );
    return;
  }
  const s = all.find((x) => x.id === m.id);
  if (
    s?.state === "pending" &&
    m.decision === "Allow" &&
    !retry() &&
    !clearing.size
  ) {
    s.state = "active";
    s.expires = Date.now() + 1800000;
    s.idle = Date.now() + 300000;
    refresh();
  } else if (s && m.decision === "Deny" && s.state === "pending")
    revoke(s, "denied");
  else if (s && m.decision === "Stop") revoke(s, "session_stopped");
  respond(true);
});
async function check(s: Session, gen = s.generation): Promise<void> {
  await settled(s, gen);
  if (s.tab === undefined) fail("unowned");
  if (s.windowId === undefined || !s.run) fail("unowned");
  const w = await chrome.windows.get(s.windowId);
  authorized(s, gen);
  const tab = await chrome.tabs.get(s.tab);
  authorized(s, gen);
  if (classifying) return check(s, gen);
  if (
    tab.active ||
    tab.windowId !== s.windowId ||
    tab.incognito ||
    w.incognito ||
    w.type !== "normal" ||
    tab.pendingUrl ||
    tab.status !== "complete" ||
    !tab.url?.startsWith(config.origin + "/" + s.run + "/")
  )
    fail("wrong_target");
}
// A dialog withholds responses until a person answers it. Never wait for that.
function bounded<T>(s: Session, work: Promise<T>): Promise<T> {
  let timer = 0;
  let poll = 0;
  const stop = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error("timed_out")), 5000);
    poll = setInterval(() => {
      if (s.dialog) reject(new Error("dialog_open"));
    }, 20);
  });
  return Promise.race([work, stop]).finally(() => {
    clearTimeout(timer);
    clearInterval(poll);
  });
}
async function command(
  s: Session,
  method: string,
  params: object = {},
): Promise<any> {
  if (classifying) await settled(s);
  authorized(s);
  if (s.dialog) fail("dialog_open");
  if (s.tab === undefined) fail("unowned");
  const result = await bounded(
    s,
    chrome.debugger.sendCommand({ tabId: s.tab }, method, params),
  );
  authorized(s);
  return result;
}
async function openTestTab(
  s: Session,
  m: Request0,
): Promise<{ tabId: number }> {
  await settled(s);
  if (
    s.tab !== undefined ||
    !new RegExp("^" + alias + "[a-f0-9]{16}$").test(m.run) ||
    !/^[a-z0-9-]+$/.test(m.page) ||
    m.page === "guard"
  )
    fail("invalid_target");
  if (guardWindow === undefined || guardId === undefined) fail("wrong_window");
  const w = await chrome.windows.get(guardWindow);
  const guard = await chrome.tabs.get(guardId);
  if (
    !guard.active ||
    guard.windowId !== guardWindow ||
    guard.pendingUrl ||
    guard.url !== config.guards[alias]
  )
    fail("wrong_window");
  if (w.type !== "normal" || w.incognito) fail("wrong_window");
  authorized(s);
  if (classifying) return openTestTab(s, m);
  creating++;
  const tab = await chrome.tabs
    .create({
      active: false,
      windowId: w.id,
      url: config.origin + "/" + m.run + "/" + m.page,
    })
    .finally(() => creating--);
  made.add(tab.id!);
  claimTab();
  authorized(s);
  const tabId = tab.id!;
  s.tab = tabId;
  s.run = m.run;
  s.windowId = w.id;
  created.set(tabId, config.origin + "/" + m.run + "/");
  leases.set(tabId, s);
  try {
    for (let i = 0; i < 100; i++) {
      if ((await chrome.tabs.get(tabId)).status === "complete") break;
      await sleep(40);
    }
    await check(s);
    tell({ event: "attach", tabId, at: performance.now() });
    const attach = chrome.debugger.attach({ tabId }, "1.3");
    attaching.set(tabId, attach);
    await attach.finally(() => attaching.delete(tabId));
    // If already revoked, revoke() has queued the detach.
    if (leases.get(tabId) === s) attached.add(tabId);
    authorized(s);
    await check(s);
    await command(s, "Page.enable");
    mainFrames.set(
      tabId,
      (await command(s, "Page.getFrameTree")).frameTree.frame.id,
    );
    return { tabId };
  } catch (e) {
    revoke(s, "attach_failed");
    throw e;
  }
}
async function action(s: Session, m: Request0) {
  authorized(s);
  s.idle = Date.now() + 300000;
  if (m.tab !== undefined && m.tab !== s.tab) fail("unowned");
  if (m.op === "open") return openTestTab(s, m);
  if (s.closing) fail("closing"); // Accepted by a person, removal not yet seen.
  const gen = s.generation;
  await check(s, gen);
  authorized(s, gen);
  if (m.op === "snapshot") {
    const { nodes } = await command(s, "Accessibility.getFullAXTree");
    authorized(s, gen);
    await check(s, gen);
    authorized(s, gen);
    const controls = nodes.filter(
      (n: any) => !n.ignored && ["button", "link"].includes(n.role.value),
    );
    const text = nodes
      .filter((n: any) => n.role.value === "StaticText")
      .map((n: any) => n.name.value)
      .join(" ");
    s.node = controls[0]?.backendDOMNodeId;
    s.ref = s.node ? "@e" + ++reference : undefined;
    return { ref: s.ref, name: controls[0]?.name.value, text };
  }
  if (m.op === "capture") {
    const { data } = await command(s, "Page.captureScreenshot", {
      format: "png",
    });
    await check(s);
    authorized(s, gen);
    return { data };
  }
  if (m.op === "close") {
    const id = s.tab!;
    s.events = [];
    delete s.creationFloor;
    const attempt = (s.closing = {});
    limitClose(attempt);
    // Not awaited. Chromium answers only once the tab is destroyed.
    chrome.tabs.remove(id).catch(() => {
      if (s.closing === attempt && owner(id) === s) reset("profile_stopped");
    });
    const held = () => attached.has(id) && s.events.includes("dialog_open");
    while (leases.has(id) && !held()) await sleep(20);
    if (held()) fail("dialog_open", s.events);
    if (s.state !== "tab_closed") fail("outcome_unknown", s.events);
    return { closed: id, events: s.events };
  }
  if (m.op !== "click") fail("unsupported");
  if (!m.ref || m.ref !== s.ref || !s.node) fail("stale_ref");
  // In a never-painted background tab Helium can acknowledge input without
  // delivering it. Force one compositor frame before measuring the target.
  await command(s, "Page.captureScreenshot", {
    clip: { x: 0, y: 0, width: 1, height: 1, scale: 1 },
  });
  authorized(s, gen);
  const { model } = await command(s, "DOM.getBoxModel", {
    backendNodeId: s.node,
  });
  const c = model.content,
    x = Math.round((c[0] + c[4]) / 2),
    y = Math.round((c[1] + c[5]) / 2);
  const started = performance.now();
  let sent = false;
  try {
    for (const type of ["mousePressed", "mouseReleased"]) {
      do {
        await check(s, gen);
        const hit = await command(s, "DOM.getNodeForLocation", { x, y });
        authorized(s, gen);
        if (
          hit.backendNodeId !== s.node ||
          hit.frameId !== mainFrames.get(s.tab!)
        )
          fail("blocked_target");
      } while (classifying);
      if (!sent) {
        // Event order also distinguishes an earlier tab in the same clock tick.
        s.creationFloor = creation;
        s.events = [];
      }
      sent = true;
      const ack = command(s, "Input.dispatchMouseEvent", {
        type,
        x,
        y,
        button: "left",
        clickCount: 1,
      });
      tell({ event: "dispatch", tabId: s.tab, type, at: performance.now() });
      await ack;
    }
    await sleep(500);
    const waiting = () => asks.some((a) => a.events === s.events && !a.matched);
    for (let n = 0; n < 25 && waiting(); n++) await sleep(20);
    authorized(s);
    // Confirmed means the input was acknowledged, never what the page did with it.
    if (s.events.includes("dialog_open"))
      return { event: "dialog_open", effect: "confirmed", events: s.events };
    await check(s);
    return {
      exit: 0,
      navigated: s.events.some((v) => v.startsWith("Page.")),
      events: s.events,
      ms: performance.now() - started,
    };
  } catch (e) {
    if (!sent) throw e;
    invalidate(s);
    fail("outcome_unknown", s.events);
  }
}
async function handle(m: Request0): Promise<any> {
  if (m.op === "inventory") {
    const before = changes;
    const tabs = await chrome.tabs.query({});
    const windows = await chrome.windows.getAll();
    return {
      safe:
        before === changes &&
        windows.length === 1 &&
        tabs.some(
          (t) =>
            t.id === guardId &&
            t.windowId === guardWindow &&
            t.url === config.guards[alias],
        ) &&
        tabs.every((t) => {
          if (t.pendingUrl) return false;
          if (t.windowId !== guardWindow) return false;
          if (t.id === guardId && t.url === config.guards[alias]) return true;
          const expected = created.get(t.id!);
          return (
            !!expected && !removed.has(t.id!) && t.url?.startsWith(expected)
          );
        }),
    };
  }
  // Test only. Restart in the hold after the last detach, with only the guard left.
  if (m.op === "restart") {
    const before = changes;
    const { safe } = await handle({ ...m, op: "inventory" });
    const [tab, ...others] = await chrome.tabs.query({});
    if (
      !safe ||
      before !== changes ||
      others.length ||
      tab?.id !== guardId ||
      !tab.active ||
      tab.incognito ||
      tab.windowId !== guardWindow ||
      tab.url !== config.guards[alias] ||
      tab.pendingUrl ||
      !created.size ||
      !retry() ||
      leases.size ||
      clearing.size ||
      creating
    )
      fail("unsafe_restart");
    chrome.runtime.reload();
    return new Promise(() => {}); // The port closes in place of a reply.
  }
  if (m.op === "baseline") {
    const tabs = await chrome.tabs.query({});
    return {
      focusChanges: focusTrace.length,
      focusTrace,
      tabs: tabs.map(({ id, active, windowId }) => ({ id, active, windowId })),
      windows: (await chrome.windows.getAll()).map(
        ({ id, state, focused }) => ({ id, state, focused }),
      ),
      delay: retry(),
    };
  }
  if (!/^[0-9a-f]{64}$/.test(m.proof)) fail("missing_proof");
  if (m.op === "start") {
    if (retry() || clearing.size) fail("profile_cooling_down");
    if (sessions.has(m.proof)) fail("duplicate");
    const id = crypto.randomUUID(),
      code = id.slice(0, 8);
    sessions.set(m.proof, {
      id,
      code,
      state: "pending",
      expires: Date.now() + 600000,
      idle: Infinity,
      generation: 0,
      events: [],
      queue: Promise.resolve(),
    });
    refresh();
    return {
      id,
      code,
      alias,
      origin: config.origin,
      dispatched: false,
      exit: 3,
    };
  }
  const s = sessions.get(m.proof);
  if (!s) fail("unknown_session");
  expire(s);
  if (m.op === "status") return { state: s.state, delay: retry(), detachedAt: s.detachedAt };
  if (m.op === "wait") {
    if (m.requestId !== s.id) fail("unknown_request");
    for (let i = 0; s.state === "pending" && i < 150; i++) {
      await sleep(100);
      expire(s);
    }
    if (s.state === "pending") return { exit: 3, id: s.id, dispatched: false };
    authorized(s);
    return { exit: 0 };
  }
  if (m.op === "stop") {
    authorized(s);
    revoke(s, "session_stopped");
    return { stopped: true };
  }
  authorized(s);
  if (s.dialog) fail("dialog_open"); // Never queue behind it. Opening one drops the queue.
  const gen = s.generation;
  const next = s.queue.then(() => {
    authorized(s, gen);
    return action(s, m);
  });
  s.queue = next.catch(() => {});
  return next;
}
async function initialize() {
  const { install = crypto.randomUUID() } =
    await chrome.storage.local.get("install");
  await chrome.storage.local.set({ install });
  for (let n = 0; n < 100; n++) {
    const tabs = await chrome.tabs.query({});
    const matches = Object.entries(config.guards).filter(([, url]) =>
      tabs.some((t) => t.url === url),
    );
    if (matches.length === 1) {
      const guard = tabs.find((t) => t.url === matches[0][1]);
      if (!guard?.active || guard.incognito || tabs.length !== 1) return;
      guardId = guard.id;
      guardWindow = guard.windowId;
      alias = matches[0][0];
      break;
    }
    await sleep(100);
  }
  if (!alias) return;
  port = chrome.runtime.connectNative(config.host);
  port.onDisconnect.addListener(() => reset("connection_reset"));
  port.onMessage.addListener((m: Request0) => {
    handle(m).then(
      (result) => tell({ request: m.id, result }),
      (err) => {
        const at = performance.now();
        const { message: error, events } = err;
        tell({ request: m.id, error, events, delay: retry(at), at, until });
      },
    );
  });
  tell({ alias, install, extension: chrome.runtime.id, origin: config.origin });
}
void initialize();

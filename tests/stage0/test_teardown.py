"""Run the trials offline against the compiled worker in a fake browser."""

import json
import socket
import subprocess as sp
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import teardown_trials
from fixture import Site
from run import PROFILES, Client, Environment

PID = 4242
# One profile. The driver owns the clock and presses the popup through stdin.
# "patches" edits the worker, first at every start and then from the restart on.
BROWSER = r"""
const fs = require("fs"), net = require("net"), vm = require("vm");
const crypto = require("crypto");
const { config, socket, pid, fault, patches } = JSON.parse(process.argv[1]);
let now = 5000, starts = 0, nextTab = 2, live, bar = false, confirm, extra;
const storage = {}, pageUrl = "chrome-extension://test/popup.html";
const tabs = [{ id: 1, active: true, windowId: 5, status: "complete",
  url: Object.values(config.guards)[0] }];
function hello(sock) {
  const head = Buffer.alloc(4);
  head.writeInt32LE(fault === "wrong pid" && starts > 1 ? 1 : pid);
  sock.write(head);
}
function boot() {
  const origin = fault === "same clock" ? 0 : now, listeners = {}, attached = new Set();
  let source = fs.readFileSync("dist/worker.js", "utf8");
  for (const [from, [old, text]] of patches.entries()) {
    if (!old || starts < from) continue;
    if (source.split(old).length !== 2) throw new Error("bad patch: " + old);
    source = source.replace(old, () => text);
  }
  starts++;
  const on = (name) => ({ addListener: (fn) => (listeners[name] = fn) });
  const self = (live = { listeners });
  const emit = (name, ...args) => live === self && listeners[name](...args);
  const area = {
    get: async () => ({ ...storage }),
    set: async (value) => Object.assign(storage, value),
  };
  const chrome = {
    action: { setBadgeText() {} },
    storage: { local: area },
    windows: {
      onFocusChanged: on("focus"), onCreated: on("wc"), onRemoved: on("wr"),
      getAll: async () => {
        // Only the restart's own inventory follows the last close.
        if (fault === "guard navigates" && nextTab > 2 && tabs.length === 1)
          tabs[0].pendingUrl = "https://example.org/";
        return [{ id: 5, state: "normal", focused: true }];
      },
      get: async () => ({ id: 5, type: "normal" }),
    },
    tabs: {
      ...Object.fromEntries(["Activated", "Moved", "Detached", "Attached",
        "Replaced", "Removed", "Created", "Updated"]
        .map((n) => ["on" + n, on("tab" + n)])),
      query: async () => tabs.map((t) => ({ ...t })),
      get: async (id) => ({ ...tabs.find((t) => t.id === id) }),
      create: async ({ url }) => {
        const text = await (await fetch(url)).text();
        const tab = { id: nextTab++, active: false, windowId: 5, url, text,
          status: "complete" };
        tabs.push(tab);
        emit("tabCreated", { ...tab });
        return { ...tab };
      },
      remove: async (id) => {
        tabs.splice(tabs.findIndex((t) => t.id === id), 1);
        attached.delete(id);
        emit("detach", { tabId: id }, "target_closed");
        emit("tabRemoved", id);
        if (fault === "extra tab")
          tabs.push({ id: nextTab++, windowId: 5, url: "https://example.org/" });
      },
    },
    debugger: {
      onDetach: on("detach"), onEvent: on("event"),
      attach: async ({ tabId }) => void attached.add(tabId),
      detach: async ({ tabId }) => {
        if (fault === "detach fails") throw new Error("not detached");
        if (fault === "slow detach") await new Promise((done) => {
          const due = now + 5800;
          confirm = () => { if (now >= due) done(); };
        });
        attached.delete(tabId);
        if (fault === "detach event") emit("detach", { tabId }, "canceled_by_user");
        if (fault === "warning stays") bar = true;
      },
      sendCommand: async ({ tabId }) => ({
        frameTree: { frame: { id: "top" } },
        nodes: [
          { role: { value: "link" }, name: { value: "Go" }, backendDOMNodeId: 3 },
          { role: { value: "StaticText" },
            name: { value: tabs.find((t) => t.id === tabId).text } },
        ],
      }),
    },
    runtime: {
      id: "test", getURL: () => pageUrl, onMessage: on("popup"),
      connectNative: () => {
        const sock = net.connect(socket);
        hello(sock);
        self.sock = sock;
        if (fault === "two connections" && starts > 1) hello(net.connect(socket));
        let data = Buffer.alloc(0);
        sock.on("error", () => {});
        sock.on("data", (chunk) => {
          data = Buffer.concat([data, chunk]);
          while (data.length >= 4 && data.length >= 4 + data.readUInt32LE()) {
            const end = 4 + data.readUInt32LE();
            emit("command", JSON.parse(data.subarray(4, end)));
            data = data.subarray(end);
          }
        });
        return {
          onDisconnect: on("disconnect"), onMessage: on("command"),
          postMessage: (m) => {
            if (live !== self) throw new Error("disconnected");
            const body = Buffer.from(JSON.stringify(m)), head = Buffer.alloc(4);
            head.writeUInt32LE(body.length);
            sock.write(Buffer.concat([head, body]));
          },
        };
      },
      reload: () => {
        if (fault === "reload ignored") return;
        live = undefined;
        self.sock.end();
        if (fault === "new install") delete storage.install;
        if (fault !== "disabled") setTimeout(boot, 10);
      },
    },
  };
  vm.runInNewContext(source, {
    chrome, config, crypto, importScripts() {}, setTimeout, setInterval,
    clearTimeout, clearInterval,
    performance: { now: () => now - origin }, Date: { now: () => now },
  });
}
require("readline").createInterface({ input: process.stdin }).on("line", (line) => {
  const { tick = 0, action, code } = JSON.parse(line);
  now += tick;
  if (tick) confirm?.();
  if (fault === "late connection" && starts > 1 && tick > 1000 && !extra)
    hello((extra = net.connect(socket)));
  const press = (m, reply) =>
    live.listeners.popup(m, { id: "test", url: pageUrl }, reply);
  if (action === "Allow")
    press({ list: true }, (all) =>
      press({ id: all.find((s) => s.code === code).id, decision: action }, () => {}));
  console.log(bar ? "1" : "0");
});
boot();
"""
HOLD = "let until = performance.now() + 6000;"
RESET = 'reset("profile_reset");\n        }\n    }\n    refresh();'
UNKNOWN = 'fail("unknown_session");'


class TeardownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = Site()  # Its shutdown is slow, and each trial counts differences.
        cls.site.__enter__()
        cls.addClassCleanup(cls.site.__exit__)

    def setUp(self):
        self.now = 0.0
        self.profiles = {}
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def ask(self, alias, **message):
        process = self.profiles[alias]
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()
        return process.stdout.readline().strip()

    def sleep(self, seconds):
        self.now += seconds
        for alias in self.profiles:
            self.ask(alias, tick=seconds * 1000)

    def ui(self, env, client, action, code="-"):
        self.log.append((client.alias, action))
        return self.ask(client.alias, action=action, code=code)

    def launch(self, fault, patches, developer):
        env = Environment.__new__(Environment)
        env.site = site = self.site
        env.root, env.data = self.root, self.root / "data"
        env.pid, env.eid, env.clients = PID, "test", {}
        env.launch_attempted, env.lock = True, self.root / "lock"
        env.verify = env.verify_root = Mock()
        env.guards = {a: f"{site.origin}/{site.new(a)}/guard" for a in PROFILES}
        env.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(env.listener.close)
        path = self.root / "s"
        env.listener.bind(str(path))
        env.listener.listen(2)
        env.listener.settimeout(1.5)
        self.addCleanup(lambda: [c.sock.close() for c in env.clients.values()])
        for alias, name in PROFILES.items():
            (env.data / name).mkdir(parents=True)
            settings = {"extensions": {"ui": {"developer_mode": developer}}}
            (env.data / name / "Secure Preferences").write_text(json.dumps(settings))
            config = dict(origin=site.origin, guards={alias: env.guards[alias]})
            args = dict(config=config, socket=str(path), pid=PID)
            args.update(fault=fault, patches=patches)
            process = sp.Popen(
                ["node", "-e", BROWSER, json.dumps(args)],
                stdin=sp.PIPE,
                stdout=sp.PIPE,
                text=True,
            )
            self.profiles[alias] = process
            self.addCleanup(self.finish, process)
            sock, _ = env.listener.accept()
            env.clients[alias] = Client(sock, PID, "test", site.origin)
            env.clients[alias].sock.settimeout(1.5)
        return env

    def finish(self, process):
        process.kill()
        process.communicate()

    def attempt(self, trial=teardown_trials.run, fault=None, patches=(), on=True):
        self.log = []
        self.env = self.launch(fault, patches or [["", ""]], on)
        clock = patch.multiple("time", sleep=self.sleep, monotonic=lambda: self.now)
        with clock, patch("trials.ui", self.ui), patch("builtins.print"):
            trial(self.env)

    def cleanup(self):
        """Real cleanup, with the browser's exit and the deletion replaced."""
        with patch("run.os.kill", side_effect=[None, ProcessLookupError]) as kill:
            with patch("run.shutil.rmtree") as remove, patch("builtins.print"):
                try:
                    self.env.cleanup()
                finally:
                    self.stopped = kill.called or remove.called

    def test_both_trials_pass_and_leave_a_verified_inventory(self):
        self.attempt()
        turn = ["Allow", "Allow", "warning", "Allow"]
        self.assertEqual(self.log, [(a, step) for a in "ABAB" for step in turn])
        self.cleanup()  # The orphan tabs are known and the new hosts are connected.
        self.assertTrue(self.stopped)

    def one(self, name):
        trial = getattr(teardown_trials, name)
        return lambda env: trial(env, env.clients["A"])

    def rejects(self, name, cases):
        for label, (reason, options) in cases.items():
            with self.subTest(label):
                self.setUp()
                with self.assertRaisesRegex(Exception, reason):
                    self.attempt(self.one(name), **options)
                self.doCleanups()

    def test_restart_rejects_each_broken_guarantee(self):
        def later(old, new):
            return dict(patches=[["", ""], [old, new]])

        self.rejects(
            "restart",
            {
                "extra tab": ("refused.*unsafe_restart", dict(fault="extra tab")),
                "no reload": ("timed out", dict(fault="reload ignored")),
                "new install": ("wrong replacement", dict(fault="new install")),
                "wrong pid": ("wrong browser PID", dict(fault="wrong pid")),
                "guard navigates": (
                    "refused.*unsafe_restart",
                    dict(fault="guard navigates"),
                ),
                "late connection": (
                    "unexpected connection",
                    dict(fault="late connection"),
                ),
                "two connections": (
                    "unexpected connection",
                    dict(fault="two connections"),
                ),
                "resumed hold": (
                    "old hold was resumed",
                    dict(
                        fault="same clock",
                        **later(HOLD, HOLD.replace("6000", "2000")),
                    ),
                ),
                "short hold": (
                    "invalid cooldown",
                    later(HOLD, HOLD.replace("6000", "3000")),
                ),
                "no hold": (
                    "expected profile_cooling_down, got None",
                    later(HOLD, "let until = 0;"),
                ),
                "old proof": (
                    "expected unknown_session, got None",
                    later(UNKNOWN, "return {};"),
                ),
                "reattached": (
                    "unexpected activity",
                    later(
                        "chrome.runtime.id, origin: config.origin });",
                        "chrome.runtime.id, origin: config.origin });"
                        'tell({ event: "attach", tabId: 2 });',
                    ),
                ),
            },
        )

    def test_detach_rejects_each_broken_guarantee(self):
        self.rejects(
            "detach",
            {
                "idle survives": (
                    "expected profile_reset, got None",
                    dict(patches=[[RESET, RESET.replace("reset(", "void (", 1)]]),
                ),
                "short after confirmation": (
                    "no full hold after confirmed detach",
                    dict(
                        fault="slow detach",
                        patches=[
                            [
                                "s.detachedAt = performance.now();",
                                "s.detachedAt = performance.now() + 1;",
                            ]
                        ],
                    ),
                ),
                "warning": ("warning still present", dict(fault="warning stays")),
                "Stop event": (
                    "unexpected activity",
                    dict(fault="detach event"),
                ),
                "not detached": (
                    "no full hold after confirmed detach",
                    dict(fault="detach fails"),
                ),
            },
        )

    def test_a_late_detach_confirmation_starts_a_full_hold(self):
        ends = []
        for fault in (None, "slow detach"):  # Confirmed 5.8 s after Stop.
            self.setUp()
            self.attempt(self.one("detach"), fault=fault)
            ends.append(self.now)
            self.doCleanups()
        self.assertAlmostEqual(ends[1] - ends[0], 5.8, delta=0.1)

    def test_an_unanswered_request_must_really_be_pending(self):
        active = [
            ['state: "pending",', 'state: sessions.size > 1 ? "active" : "pending",']
        ]
        with self.assertRaisesRegex(RuntimeError, "approval required"):
            self.attempt(self.one("detach"), patches=active)

    def test_failed_replacement_blocks_cleanup(self):
        for fault, reason in (
            ("disabled", "timed out"),
            ("reload ignored", "timed out"),
            ("new install", "wrong replacement"),
        ):
            with self.subTest(fault):
                self.setUp()
                with self.assertRaisesRegex(Exception, reason):
                    self.attempt(self.one("restart"), fault=fault)
                with self.assertRaisesRegex(RuntimeError, "unknown test inventory"):
                    self.cleanup()
                self.assertFalse(self.stopped)
                self.doCleanups()

    def test_developer_mode_off_stops_before_the_reload_and_cleans_up(self):
        with self.assertRaisesRegex(RuntimeError, "needs developer mode"):
            self.attempt(self.one("restart"), on=False)
        self.cleanup()
        self.assertTrue(self.stopped)

    def test_worker_refuses_a_restart_outside_the_last_detach_hold(self):
        def early(env):
            for alias in PROFILES:
                env.clients[alias].call("restart", error="unsafe_restart")

        def attached(env):
            client = env.clients["A"]
            teardown_trials.grants(env, client)
            client.call("restart", error="unsafe_restart")

        def orphan(env):
            client = env.clients["A"]
            active, *_ = teardown_trials.grants(env, client)
            client.call("stop", active)
            client.call("restart", error="unsafe_restart")

        def expired(env):
            client = env.clients["A"]
            active, *_ = teardown_trials.grants(env, client)
            client.call("close", active)
            self.sleep(6)
            client.call("restart", error="unsafe_restart")

        for trial in (early, attached, orphan, expired):
            with self.subTest(trial.__name__):
                self.setUp()
                self.attempt(trial)
                self.doCleanups()


if __name__ == "__main__":
    unittest.main()

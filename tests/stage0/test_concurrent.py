"""Run the live trial against the built worker, with a fake browser around it."""

import json
import shutil
import socket
import subprocess as sp
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import trials
from fixture import Site
from run import Client

# Pages come from the real fixture. Fake time runs 100 times faster, except for the
# half second a click waits after its input. The other click must start in that time.
BROWSER = r"""
const [source, config] = JSON.parse(process.argv[1]);
const on = (key) => ({ addListener: (fn) => (on[key] = fn) });
let last = 1, input = Buffer.alloc(0);
let tabs = [{ id: 1, active: true, windowId: 5, url: config.guards.A }];
const get = async (id) => ({ ...tabs.find((t) => t.id === id) });
async function load(tab, url) {
  const html = await (await fetch(url)).text();
  Object.assign(tab, { url, html, status: "complete" });
}
function reply(data) {
  const body = Buffer.from(JSON.stringify(data)), size = Buffer.alloc(4);
  size.writeUInt32LE(body.length);
  process.stdout.write(Buffer.concat([size, body]));
}
async function sendCommand({ tabId }, method, { type }) {
  const tab = tabs.find((t) => t.id === tabId);
  if (type === "mouseReleased") {
    await load(tab, tab.url.replace("start", "receipt"));
    on.event({ tabId }, "Page.frameNavigated", { frame: {} });
  }
  const node = (role, name) => ({
    role: { value: role }, name: { value: name }, backendDOMNodeId: 3,
  });
  const link = tab.html.includes("Continue") ? [node("link", "Continue")] : [];
  return {
    nodes: [node("StaticText", tab.html), ...link],
    model: { content: [0, 0, 2, 0, 2, 2, 0, 2] },
    frameTree: { frame: { id: "main" + tabId } }, frameId: "main" + tabId, backendNodeId: 3, data: "",
  };
}
const url = "popup.html", sender = { id: "test", url };
const now = () => performance.now() * 100;
const chrome = {
  action: { setBadgeText() {} },
  storage: { local: { get: async () => ({}), set: async () => {} } },
  windows: {
    onFocusChanged: on(), onCreated: on(), onRemoved: on(),
    get: async (id) => ({ id, type: "normal" }), getAll: async () => [{ id: 5 }],
  },
  tabs: {
    onActivated: on(), onMoved: on(), onDetached: on(), onAttached: on(),
    onReplaced: on(), onCreated: on("created"), onUpdated: on(), onRemoved: on("removed"),
    get, query: async () => structuredClone(tabs),
    async create({ url, active, windowId }) {
      const tab = { id: ++last, active, windowId };
      tabs.push(tab);
      on.created({ ...tab });
      await load(tab, url);
      return { ...tab };
    },
    async remove(tabId) {
      tabs = tabs.filter((t) => t.id !== tabId);
      on.removed(tabId);
      on.detach({ tabId }, "target_closed");
    },
  },
  debugger: {
    onDetach: on("detach"), onEvent: on("event"),
    attach: async () => {}, detach: async () => {}, sendCommand,
  },
  runtime: {
    id: "test", getURL: () => url, onMessage: on("popup"),
    connectNative: () => ({
      onDisconnect: on(), onMessage: on("command"), postMessage: reply,
    }),
  },
};
process.stdin.on("data", (chunk) => {
  input = Buffer.concat([input, chunk]);
  while (input.length > 3 && input.length >= 4 + input.readUInt32LE()) {
    const end = 4 + input.readUInt32LE(), m = JSON.parse(input.subarray(4, end));
    input = input.subarray(end);
    // Stands in for the click in the extension popup.
    if (m.op !== "Allow") on.command(m);
    else on.popup({ list: true }, sender, (all) => {
      const { id } = all.find((s) => s.code === m.code);
      on.popup({ id, decision: "Allow" }, sender, () => reply({ request: m.id, result: true }));
    });
  }
});
const pid = Buffer.alloc(4);
pid.writeInt32LE(process.pid);
process.stdout.write(pid);
require("node:vm").runInNewContext(source, {
  chrome, config, crypto, importScripts() {}, performance: { now },
  clearTimeout, setInterval, clearInterval,
  setTimeout: (fn, ms) => setTimeout(fn, ms === 500 ? ms : ms / 100),
});
"""


class ConcurrentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.site = Site().__enter__()
        self.addCleanup(self.site.__exit__)
        self.overlaps, self.served, self.proofs = [], {}, {}
        self.worker = (Path(__file__).parent / "dist/worker.js").read_text()

    def ui(self, env, client, action, code="-"):
        if action == "Allow":
            client.call("Allow", code=code)
        return "focus"

    def record(self, client):
        send, result, waiting = client.send, client.result, {}

        def sending(op, *args, **kwargs):
            if op == "click":
                files = [f for f in self.root.rglob("*") if f.is_file()]
                self.proofs = {f.read_text(): f.stat().st_mode & 0o777 for f in files}
            ticket = send(op, *args, **kwargs)
            self.overlaps += [(other, ticket) for other in waiting]
            waiting[ticket] = op
            return ticket

        def receiving(ticket, error=None):
            op, reply = waiting.pop(ticket), result(ticket, error)
            if not error:
                self.served[ticket] = op
            return reply

        client.send, client.result = sending, receiving

    def trial(self, bystander=lambda op: {"delay": 0}):
        site, sleep = self.site, time.sleep
        guards = {"A": f"{site.origin}/{site.new('A')}/guard"}
        config = {"origin": site.origin, "guards": guards, "host": "unused"}
        script = json.dumps([self.worker, config])
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        with theirs:
            node = sp.Popen(
                ["node", "-e", BROWSER, script], stdin=theirs, stdout=theirs
            )
        try:
            client = Client(ours, node.pid, "test", site.origin)
            self.record(client)
            clients = {"A": client, "B": Mock(call=bystander)}
            env = Mock(site=site, root=self.root, clients=clients)
            with patch.object(trials, "ui", self.ui), patch.object(
                trials, "time"
            ) as clock:
                clock.sleep = lambda seconds: sleep(max(seconds / 100, 0.001))
                trials.concurrent(env, client)
        finally:
            node.kill()
            node.wait()

    @patch("builtins.print", Mock())  # No live trial ran.
    def test_two_proof_files_overlap_without_cross_effects(self):
        self.trial()
        self.assertEqual(list(self.proofs.values()), [0o600, 0o600])
        self.assertEqual(list(self.root.iterdir()), [])
        served = {(self.served.get(a), self.served.get(b)) for a, b in self.overlaps}
        for pair in ("open snapshot", "click click", "close snapshot"):
            self.assertIn(tuple(pair.split()), served)

    def test_broken_isolation_fails_the_trial(self):
        source = self.worker
        owned = "m.tab !== undefined && m.tab !== s.tab"
        for old, new, reason in (
            (owned, owned + " && s.tab", "expected unowned, got None"),
            (owned, owned + " && !s.tab", "expected unowned, got None"),
            (
                owned,
                owned + ' && (m.op !== "click" || m.ref !== s.ref)',
                "expected unowned, got None",
            ),
            (
                "at, until }",
                "at, until: leases.get(m.tab)?.ref ?? until }",
                "unsupported operand",
            ),
            (
                "queue: Promise.resolve()",
                "get queue() { return (this.constructor.q ??= Promise.resolve()); },"
                "set queue(q) { this.constructor.q = q; }",
                "clicks did not overlap",
            ),
            ("delay: retry(at)", "delay: retry(at), text: 1", "carried data"),
            (
                "{ tabId: s.tab }, method",
                "{ tabId: /^Input/.test(method) ? 5 - s.tab : s.tab }, method",
                "wrong click target",
            ),
            (
                "m.ref !== s.ref",
                "m.tab && m.ref !== s.ref",
                "expected stale_ref, got None",
            ),
            (
                "m.ref !== s.ref",
                "!m.tab && m.ref !== s.ref",
                "expected stale_ref, got None",
            ),
            (
                'chrome.tabs.remove(id).catch(() => reset("profile_stopped"))',
                'revoke(s, "tab_closed")',
                "bystander changed",
            ),
            ("{ tabId: s.tab }, method", "{ tabId: 2 }, method", "cross-read"),
            (
                "sessions.get(m.proof)",
                "[...sessions.values()].pop()",
                "got invalid_target",
            ),
            ("if (!attached.size)", "if (true)", "got profile_reset"),
        ):
            with self.subTest(new), self.assertRaisesRegex(
                (RuntimeError, TypeError), reason
            ):
                self.assertEqual(source.count(old), 1)
                self.worker = source.replace(old, new)
                self.trial()

    def test_change_in_the_other_profile_fails_the_trial(self):
        with self.assertRaisesRegex(RuntimeError, "bystander changed"):
            self.trial(bystander=lambda op: {"delay": 0, "tabs": object()})

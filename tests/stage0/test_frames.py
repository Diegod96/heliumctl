import base64
import copy
import hashlib
import json
import re
import subprocess as sp
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.request import urlopen

import frame_trials
from fixture import Site

# Click the page's button, then deliver one message, and print the resulting fetches.
PAGE = """
const [onclick, script, trusted, origin, data, own] = JSON.parse(process.argv[1]);
const frames = [], fetched = [];
let listen;
const document = {
  createElement: () => ({ contentWindow: {} }),
  body: { append: (f) => frames.push(f) },
  querySelector: () => frames[0] ?? null,
};
const run = (code, event) =>
  new Function("document", "event", "addEventListener", "fetch", code)(
    document, event, (_, f) => (listen = f), (url) => fetched.push(url));
run(script);
run(onclick, { isTrusted: trusted });
listen({ origin, data, source: own ? frames[0]?.contentWindow ?? null : {} });
console.log(JSON.stringify([frames.map((f) => f.src), fetched]));
"""


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.site = Site().__enter__()
        self.addCleanup(self.site.__exit__)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.env = SimpleNamespace(
            site=self.site,
            root=Path(folder.name),
            verify_root=Mock(),
            frame_extension=None,
        )

    def test_frame_has_its_own_identity_under_the_private_root(self):
        frame_trials.add_frame(self.env)
        folder = self.env.root / "framed"
        self.assertEqual(self.env.frame_extension, folder)
        self.env.verify_root.assert_called_once_with()
        manifest = json.loads((folder / "manifest.json").read_text())
        digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()[:32]
        letters = str.maketrans("0123456789abcdef", "abcdefghijklmnop")
        self.assertEqual(
            self.site.frame_origin, "chrome-extension://" + digest.translate(letters)
        )
        self.assertNotIn("permissions", manifest)
        self.assertIn(f"'{self.site.origin}'", (folder / "frame.js").read_text())

    def test_old_driver_or_wrong_root_is_refused(self):
        self.env.verify_root.side_effect = RuntimeError("unexpected test root")
        with self.assertRaisesRegex(RuntimeError, "unexpected test root"):
            frame_trials.add_frame(self.env)
        del self.env.frame_extension
        with self.assertRaisesRegex(RuntimeError, "cannot load"):
            frame_trials.add_frame(self.env)
        self.assertEqual(list(self.env.root.iterdir()), [])

    def test_only_a_trusted_click_and_the_real_frame_count(self):
        frame_trials.add_frame(self.env)
        run, origin = self.site.new("A"), self.site.frame_origin

        def fetch(page):
            with urlopen(f"{self.site.origin}/{run}/{page}", timeout=3) as response:
                return response.read().decode()

        self.assertNotIn("iframe", fetch("start"))
        html = fetch("script")
        self.assertNotIn("receipt", html)
        onclick = re.search(r'onclick="([^"]+)"', html)[1]
        script = re.search(r"<script>(.+)</script>", html, re.S)[1]
        frame = [origin + "/frame.html"]
        for case, expected in [
            ((True, origin, "frame-ready", True), [frame, ["effect-0"]]),
            ((False, origin, "frame-ready", True), [[], []]),
            ((True, self.site.origin, "frame-ready", True), [frame, []]),
            ((True, origin, "other", True), [frame, []]),
            ((True, origin, "frame-ready", False), [frame, []]),
        ]:
            with self.subTest(case=case):
                args = json.dumps([onclick, script, *case])
                out = sp.check_output(["node", "-e", PAGE, args], timeout=20)
                self.assertEqual(json.loads(out), expected)


class Browser:
    """One profile's worker. Each keyword breaks one thing the trial must notice."""

    alias = "A"

    def __init__(self, site, reason="target_closed", **faults):
        self.site, self.reason, self.faults = site, reason, faults
        self.events, self.tabs, self.leases = [], [9], {}
        self.state = "active"

    def emit(self, event, tab, **detail):
        self.events.append(dict(detail, event=event, tabId=tab))

    def call(self, op, proof="", error=None, **args):
        if op == "baseline":
            return {"tabs": [{"id": t} for t in self.tabs], "delay": 0}
        if op == "status":
            return {"state": self.state}
        if self.state != "active":
            if error != self.state:
                raise RuntimeError(f"expected {error}, got {self.state}")
            return {"error": error}
        if op == "open":
            tab = len(self.tabs)
            self.tabs.append(tab)
            self.leases[proof] = tab, args["run"]
            self.site.counts[args["run"], args["page"]] += 1
            self.emit("tab_created", tab)
            self.emit("attach", tab)
            return {"tabId": tab}
        assert op == "snapshot"
        tab, run = self.leases[proof]
        # Leasing reads each page once. The next read checks the second lease.
        if tab == 1 and len(self.leases) == 2 and self.faults.get("lost"):
            raise RuntimeError("expected None, got profile_stopped")
        return {"text": run, "ref": f"@e{tab}"}

    def send(self, op, proof, ref):
        assert (op, ref) == ("click", "@e2")
        tab, run = self.leases[proof]
        self.emit("dispatch", tab, type="mousePressed")
        self.emit("dispatch", tab, type="mouseReleased")
        self.site.counts[run, "effect-0"] += self.faults.get("frames", 1)
        if self.reason:
            self.emit("detach", tab, reason=self.reason)
            self.state = self.faults.get("state", "profile_stopped")
        if "second" in self.faults:
            self.emit("detach", 1, reason=self.faults["second"])
        if self.faults.get("closed"):
            self.tabs.remove(tab)
        if self.faults.get("other"):
            self.other.emit("detach", 5, reason=self.reason)
        return "ticket"

    def receive_reply(self, _):
        if self.reason and not self.faults.get("false_success"):
            return {"error": "outcome_unknown"}
        return {"result": {"exit": 0}}


class TrialTests(unittest.TestCase):
    def observe(self, *args, **faults):
        site = SimpleNamespace(counts=Counter())
        site.new = lambda alias: f"{alias}{len(site.counts)}"
        site.snapshot = lambda: copy.copy(site.counts)
        client, other = Browser(site, *args, **faults), Browser(site)
        client.other = other
        env = SimpleNamespace(site=site, clients={"A": client, "B": other})
        proofs = iter(["kept", "framed"])
        with (
            patch("trials.request", lambda *_: next(proofs)),
            patch("time.sleep"),
            patch("builtins.print") as output,
        ):
            try:
                frame_trials.frame_trial(env, client)
            finally:
                self.printed = [" ".join(map(str, c.args)) for c in output.mock_calls]

    def test_live_tab_detach_with_a_second_lease_passes(self):
        self.observe()
        self.assertIn('"reason": "target_closed"', self.printed[0])
        self.assertIn("passed", self.printed[1])

    def test_other_reasons_are_reported_unaltered_and_fail(self):
        for reason in ("canceled_by_user", "replaced_with_devtools", "Odd Reason"):
            with self.assertRaisesRegex(RuntimeError, f"ambiguous.*{reason}"):
                self.observe(reason)
            self.assertEqual(len(self.printed), 1)
            self.assertIn(f'"reason": "{reason}"', self.printed[0])

    def test_no_detach_is_not_a_split(self):
        with self.assertRaisesRegex(RuntimeError, "no detach"):
            self.observe(None)
        self.assertIn("mouseReleased", self.printed[0])

    def test_unverified_conditions_fail(self):
        for faults, error in [
            ({"lost": True}, "got profile_stopped"),
            ({"frames": 0}, "frame never ran"),
            ({"frames": 2}, "wrong effects"),
            ({"second": "target_closed"}, "ambiguous"),
            ({"second": "canceled_by_user"}, "ambiguous"),
            ({"closed": True}, "tab or focus change"),
            ({"state": "active"}, "left a session active"),
            ({"false_success": True}, "unexpected click outcome"),
            ({"other": True}, "other profile"),
        ]:
            with self.subTest(faults), self.assertRaisesRegex(RuntimeError, error):
                self.observe(**faults)
            self.assertFalse(any("passed" in line for line in self.printed))


@patch("builtins.print", Mock())
@patch("os.umask", Mock())
class RunTests(unittest.TestCase):
    def rounds(self, *args, **trial):
        with (
            patch("sys.argv", ["frame_trials.py", *args]),
            patch.object(frame_trials.sp, "run"),
            patch.object(frame_trials, "add_frame"),
            patch.object(frame_trials, "Environment") as env,
            patch.object(frame_trials, "frame_trial", **trial) as ran,
        ):
            env.return_value.manifest = {}
            env.return_value.clients = {"A": "a", "B": "b"}
            try:
                frame_trials.main()
            finally:
                calls = [c.args[1] for c in ran.mock_calls]
                self.ran = env.call_count, "".join(calls)
                self.cleaned = env.return_value.cleanup.call_count

    def test_each_round_is_a_new_browser(self):
        self.rounds("--count", "1")
        self.assertEqual((self.ran, self.cleaned), ((1, "ab"), 1))
        self.rounds()
        self.assertEqual((self.ran, self.cleaned), ((10, "ab" * 10), 10))

    def test_a_failure_cleans_up_and_ends_the_run(self):
        with self.assertRaisesRegex(RuntimeError, "no detach"):
            self.rounds(side_effect=RuntimeError("no detach"))
        self.assertEqual((self.ran, self.cleaned), ((1, "a"), 1))

    @patch("sys.stderr", Mock())
    def test_rejects_an_empty_run(self):
        with self.assertRaises(SystemExit):
            self.rounds("--count", "0")
        self.assertEqual(self.ran, (0, ""))

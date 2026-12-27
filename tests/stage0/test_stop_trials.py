import secrets
import unittest
from unittest.mock import Mock, patch

import run
import stop_trials
from fixture import Site

# What the worker sends when Stop lands. A queue step answers every waiting click.
STOPS = {
    None: "press detach unknown queue",
    "between clicks": "detach stopped queue",
    "after both events": "press release detach unknown queue",
    "pending command": "detached detach queue",
    "lost acknowledgment": "press unknown stale-queue detach",
    "unconfirmed release lost": "press lost-release detach unknown queue",
    "no callback": "finish",
    "early detach": "press unknown queue",
    "late detach": "press unknown queue detach",
    "wrong reason": "press closed unknown queue",
    "wrong event": "press error unknown queue",
    "late dispatch": "press detach release unknown queue",
    "false success": "press release detach ok queue",
    "hidden effect": "press detach stopped queue",
    "stale": "detach stale queue",
    "early refusal": "stale detach queue",
    "attach at Stop": "press detach unknown queue attach",
    "queue outlived Stop": "detached press release detach queue",
    "leaked click": "press detach unknown ok queue",
}


class Profile(run.Client):
    """Scripted worker replies behind the real response matching. No browser runs."""

    def __init__(self, alias, site, fault, log):
        self.alias, self.site, self.fault, self.log = alias, site, fault, log
        self.sock = self  # run.receive is patched to read the inbox.
        self.events, self.responses, self.inbox = [], {}, []
        self.sessions, self.queue, self.tabs = {}, [], [1]
        self.stopping = []
        self.late = None

    def reply(self, ticket, error=None, **result):
        self.inbox.append(
            {"request": ticket, "error": error}
            if error
            else {"request": ticket, "result": result}
        )

    def load(self, run, page):
        with self.site.lock:
            self.site.counts[run, page] += 1

    def dispatch(self, tab, *types, lost=False):
        types = types or ("mousePressed", "mouseReleased")
        for kind in types:
            self.inbox.append({"event": "dispatch", "tabId": tab, "type": kind})
        for s in self.sessions.values():
            if s.get("tab") == tab and s["page"] == "controls":
                if "mouseReleased" in types and not lost:
                    self.load(s["run"], "effect-0")

    def attach(self, tab):
        self.inbox.append({"event": "attach", "tabId": tab})

    def detach(self, tab, reason="canceled_by_user", event="detach"):
        self.inbox.append({"event": event, "tabId": tab, "reason": reason})

    def send(self, op, proof="", **args):
        ticket = secrets.token_hex(8)
        if self.late:
            self.load(self.late, "controls")
            self.late = None
        if op == "start":
            code = secrets.token_hex(4)
            self.sessions[proof] = dict(
                state="pending", code=code, n=len(self.sessions)
            )
        s = self.sessions.get(proof)
        self.log.append((self.alias, op, s and s["n"]))
        # A refusal proves nothing if the request was malformed.
        if op == "click":
            assert args["ref"] in [x.get("ref") for x in self.sessions.values()]
        elif op == "open":
            assert args["run"] in self.site.runs and args["run"][0] == self.alias
            assert args["page"] in ("start", "controls")
        if op == "baseline":
            self.reply(ticket, delay=0, tabs=list(self.tabs))
        elif op == "start":
            scope = dict(alias=self.alias, origin=self.site.origin)
            self.reply(ticket, id=code, code=code, exit=3, dispatched=False, **scope)
        elif op == "status":
            if self.fault == "early detach":
                self.detach(2)
            self.reply(ticket, state=s["state"])
            while self.stopping:  # The popup's message lands after this reply.
                self.stopping.pop()["state"] = "session_stopped"
        elif s["state"] != "active":
            self.reply(ticket, s["state"])
        elif op == "wait":
            self.reply(ticket, exit=0)
        elif op == "open":
            self.tabs.append(len(self.tabs) + 1)
            s.update(tab=self.tabs[-1], run=args["run"], page=args["page"])
            self.load(s["run"], s["page"])
            self.inbox.append({"event": "tab_created", "tabId": s["tab"]})
            if self.fault != "no attach":
                self.attach(1 if self.fault == "wrong attach" else s["tab"])
            if self.fault == "idle ended early" and self.alias == "A":
                self.sessions[list(self.sessions)[1]]["state"] = "profile_stopped"
            self.reply(ticket, tabId=s["tab"])
        elif "tab" not in s:
            self.reply(ticket, "unowned")
        elif op == "snapshot":
            text = s["run"] + (" Receipt" if s["page"] == "receipt" else "")
            s["ref"] = f"@{self.alias}{s['n']}"
            self.reply(ticket, ref=s["ref"], text=text)
        elif op == "close":
            if self.fault == "dispatch during control":
                self.peer.dispatch(2, "mousePressed")
            if self.fault == "dispatch during close" and self.alias == "A":
                self.dispatch(3, "mousePressed")
            self.detach(s["tab"], "target_closed")
            self.reply(ticket, closed=s["tab"])
        elif args["ref"] != s["ref"]:
            self.reply(ticket, "stale_ref")
        elif s["page"] == "controls" and self.queue:
            self.queue.append(ticket)
        else:
            if s["page"] == "controls":
                self.queue.append(ticket)  # Later clicks wait for Stop.
            else:
                s["page"] = "receipt"
                self.load(s["run"], "receipt")
            wrong = self.fault == "wrong tab" and self.alias == "A"
            lost = self.fault == "first click lost"
            self.dispatch(1 if wrong else s["tab"], lost=lost)
            failed = self.fault == "first click" and "outcome_unknown"
            uncertain = self.fault == "first click uncertain" and self.alias == "A"
            result = dict(exit=2, effect="unknown") if uncertain else dict(exit=0)
            self.reply(ticket, failed, navigated=s["page"] == "receipt", **result)
        return ticket

    def native_stop(self):
        _, finished, *waiting = self.queue
        self.dispatch(2, lost=self.fault == "later click lost")
        extra = {"click delivered twice": "effect-0", "wrong button": "effect-1"}
        if self.fault in extra:
            s = next(s for s in self.sessions.values() if "tab" in s)
            self.load(s["run"], extra[self.fault])
        uncertain = self.fault == "later click uncertain"
        result = dict(exit=2, effect="unknown") if uncertain else dict(exit=0)
        self.reply(finished, **result)
        errors = {
            "ok": None,
            "stopped": "profile_stopped",
            "unknown": "outcome_unknown",
            "stale": "stale_ref",
            "detached": stop_trials.DETACHED,
        }
        for step in STOPS.get(self.fault, STOPS[None]).split():
            if step in errors:
                self.reply(waiting.pop(0), errors[step], exit=0)
            elif step.endswith("queue"):
                error = "stale_ref" if step == "stale-queue" else "profile_stopped"
                for ticket in waiting:
                    self.reply(ticket, error)
            elif step == "finish":
                for ticket in waiting:
                    self.dispatch(2)
                    self.reply(ticket, exit=0)
                return
            elif step == "attach":
                self.attach(2)
            elif step == "detach":
                self.detach(2)
            elif step == "closed":
                self.detach(2, "target_closed")
            elif step == "error":
                self.detach(2, event="error")
            else:
                kind = "mousePressed" if step == "press" else "mouseReleased"
                self.dispatch(2, kind, lost=step == "lost-release")
        for s in self.sessions.values():
            if "tab" in s or self.fault != "idle":
                s["state"] = "profile_stopped"
        if self.fault == "profile":
            for s in self.peer.sessions.values():
                s["state"] = "profile_stopped"


def ui(env, client, action, code="-"):
    chosen = [s for s in client.sessions.values() if s["code"] == code]
    client.log.append((client.alias, action, chosen[0]["n"] if chosen else None))
    if action == "native-stop":
        client.native_stop()
        if client.fault == "unsupported":
            raise RuntimeError("no Stop control")
    elif action == "reload":
        if client.fault == "late reload":
            client.late = code
        else:
            client.load(code, "controls")
        if client.fault == "attach on reload":
            client.attach(2)
        if client.fault == "tab":
            client.tabs.append(99)
    elif action == "Allow":
        chosen[0]["state"] = "active"
    elif client.fault != "ignored":
        everyone = client.sessions.values()
        client.stopping.extend(everyone if client.fault == "sibling" else chosen)
        if client.fault == "attach after Stop":
            client.attach(3)


def approval(alias, n):
    return [(alias, op, n) for op in ("start", "Allow", "wait")]


def steps(alias, n, *ops):
    return [(alias, op, n) for op in ops]


@patch("builtins.print", Mock())  # No live trial ran.
@patch("stop_trials.time.sleep", Mock())
@patch("run.receive", lambda profile: profile.inbox.pop(0))
@patch("trials.ui", ui)
class StopTests(unittest.TestCase):
    def attempt(self, trial, fault=None):
        site, log = Site(), []
        for server in site.servers:
            server.server_close()  # Only the counters are used.
        clients = {a: Profile(a, site, fault, log) for a in "AB"}
        clients["A"].peer, clients["B"].peer = clients["B"], clients["A"]
        trial(Mock(site=site, clients=clients), clients["A"])
        return log

    def rejects(self, trial, faults):
        for fault, reason in faults.items():
            with self.subTest(fault), self.assertRaisesRegex(RuntimeError, reason):
                self.attempt(trial, fault)

    def test_native_stop_order_without_retries(self):
        for fault in (
            None,
            "between clicks",
            "after both events",
            "pending command",
            "lost acknowledgment",
            "unconfirmed release lost",
        ):
            with self.subTest(fault):
                self.assertEqual(
                    self.attempt(stop_trials.active_stop, fault),
                    steps("B", None, "baseline")
                    + approval("B", 0)
                    + steps("B", 0, "open", "snapshot")
                    + steps("A", None, "baseline")
                    + approval("A", 0)
                    + steps("A", None, "baseline")
                    + approval("A", 1)
                    + steps("A", 0, "open", "snapshot")
                    + steps("A", None, "baseline")
                    + steps("A", 0, "click") * stop_trials.CLICKS
                    + steps("A", 1, "status")
                    + steps("A", None, "native-stop")
                    + steps("A", 0, "status")
                    + steps("A", None, "reload")
                    + steps("A", 0, "click", "open")
                    + steps("A", 1, "click", "open")
                    + steps("B", 0, "click", "snapshot", "close")
                    + steps("A", None, "baseline"),
                )

    def test_native_stop_rejects_each_broken_guarantee(self):
        self.rejects(
            stop_trials.active_stop,
            {
                "first click": "expected None, got outcome_unknown",
                "first click uncertain": "expected None, got .*'exit': 2",
                "first click lost": "never reached the page",
                "later click lost": "received 1 clicks, 2 confirmed",
                "click delivered twice": "received 3 clicks, 2 confirmed",
                "wrong button": "wrong effects",
                "later click uncertain": "got .*'exit': 2",
                "idle ended early": "idle session ended",
                "early detach": "wrong events before Stop",
                "wrong tab": "wrong events before Stop",
                "unsupported": "no Stop control",
                "no callback": "unconfirmed native Stop",
                "late detach": "expected stale_ref, got profile_stopped",
                "wrong reason": "target_closed",
                "wrong event": "after .'error'",
                "late dispatch": "or wrong events",
                "false success": "expected outcome_unknown, got None",
                "hidden effect": "expected outcome_unknown, got profile_stopped",
                "stale": "expected profile_stopped, got stale_ref",
                "early refusal": "expected Detached.*got stale_ref",
                "queue outlived Stop": "or wrong events",
                "leaked click": "expected profile_stopped, got None",
                "late reload": "unconfirmed manual navigation",
                "idle": "expected profile_stopped, got unowned",
                "profile": "expected None, got profile_stopped",
                "tab": "unexpected tab change",
                "dispatch during control": "dispatch or attach after Stop",
                "attach on reload": "dispatch or attach after Stop",
                "attach at Stop": "or wrong events",
                "no attach": "unconfirmed attach",
                "wrong attach": "unconfirmed attach",
            },
        )

    def test_session_stop_order_without_retries(self):
        # A0 is kept, A1 has a tab, A2 has none. The popup's message lands late.
        stopped = ("Stop", "status", "status", "click", "open")
        self.assertEqual(
            self.attempt(stop_trials.session_stop),
            steps("B", None, "baseline")
            + approval("B", 0)
            + steps("B", 0, "open", "snapshot")
            + steps("A", None, "baseline")
            + approval("A", 0)
            + steps("A", 0, "open", "snapshot")
            + approval("A", 1)
            + approval("A", 2)
            + steps("A", 1, "open", "snapshot")
            + steps("A", None, "baseline")
            + steps("A", 2, *stopped)
            + steps("A", 1, *stopped)
            + steps("A", None, "baseline")
            + steps("B", 0, "click", "snapshot", "close")
            + steps("A", 0, "click", "snapshot", "close"),
        )

    def test_session_stop_rejects_wrong_scope(self):
        self.rejects(
            stop_trials.session_stop,
            {
                "sibling": "expected None, got session_stopped",
                "ignored": "unconfirmed session Stop",
                "dispatch during close": "wrong events",
                "attach after Stop": "wrong events",
                "no attach": "unconfirmed attach",
            },
        )

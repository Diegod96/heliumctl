import secrets
import unittest
from unittest.mock import Mock, patch

import run
import stop_trials
from fixture import Site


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

    def dispatch(self, tab, *types):
        for kind in types or ("mousePressed", "mouseReleased"):
            self.inbox.append({"event": "dispatch", "tabId": tab, "type": kind})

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
        if op == "baseline":
            self.reply(ticket, delay=0, tabs=list(self.tabs))
        elif op == "start":
            scope = dict(alias=self.alias, origin=self.site.origin)
            self.reply(ticket, id=code, code=code, exit=3, dispatched=False, **scope)
        elif op == "status":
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
            self.reply(ticket, tabId=s["tab"])
        elif "tab" not in s:
            self.reply(ticket, "unowned")
        elif op == "snapshot":
            text = s["run"] + (" Receipt" if s["page"] == "receipt" else "")
            self.reply(ticket, ref="@e1", text=text)
        elif op == "close":
            if self.fault == "dispatch during control":
                self.peer.dispatch(2, "mousePressed")
            self.reply(ticket, closed=s["tab"])
        elif s["page"] == "controls" and self.queue:
            self.queue.append(ticket)
        else:
            if s["page"] == "controls":
                self.queue.append(ticket)  # Later clicks wait for Stop.
            else:
                s["page"] = "receipt"
                self.load(s["run"], "receipt")
            wrong = self.fault == "wrong tab" and self.alias == "A"
            self.dispatch(1 if wrong else s["tab"])
            self.reply(ticket, exit=0, navigated=s["page"] == "receipt")
        return ticket

    def native_stop(self):
        _, finished, current, *rest = self.queue
        self.dispatch(2)
        self.reply(finished, exit=0)
        result = {"hidden effect": "profile_stopped", "stale": "stale_ref"}
        if self.fault not in ("stale", "between clicks"):
            self.dispatch(2, "mousePressed")
        if self.fault != "no callback":
            reason = "target_closed" if self.fault == "reason" else "canceled_by_user"
            self.inbox.append({"event": "detach", "tabId": 2, "reason": reason})
        if self.fault == "late dispatch":
            self.dispatch(2, "mouseReleased")
        if self.fault == "between clicks":
            self.reply(current, "profile_stopped")
        else:
            self.reply(current, result.get(self.fault, "outcome_unknown"))
        for n, ticket in enumerate(rest):
            leaked = self.fault == "queue" and n == 0
            self.reply(ticket, None if leaked else "profile_stopped")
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
    elif action == "reload":
        if client.fault == "late reload":
            client.late = code
        else:
            client.load(code, "controls")
        if client.fault == "tab":
            client.tabs.append(99)
    elif action == "Allow":
        chosen[0]["state"] = "active"
    elif client.fault != "ignored":
        everyone = client.sessions.values()
        client.stopping.extend(everyone if client.fault == "sibling" else chosen)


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
        for fault in (None, "between clicks"):
            log = self.attempt(stop_trials.active_stop, fault)
            self.assertEqual(log.count(("A", "native-stop", None)), 1)
            stop = log.index(("A", "native-stop", None))
            self.assertEqual(
                log[stop - stop_trials.CLICKS - 1 :],
                [("A", "click", 0)] * stop_trials.CLICKS
                + [
                    ("A", "baseline", None),
                    ("A", "native-stop", None),
                    ("A", "reload", None),
                    ("A", "click", 0),
                    ("A", "open", 0),
                    ("A", "click", 1),
                    ("A", "open", 1),
                    ("B", "click", 0),
                    ("B", "snapshot", 0),
                    ("B", "close", 0),
                    ("A", "baseline", None),
                ],
            )

    def test_native_stop_rejects_each_broken_guarantee(self):
        self.rejects(
            stop_trials.active_stop,
            {
                "no callback": "unconfirmed native Stop",
                "reason": "unconfirmed native Stop",
                "late dispatch": "wrong dispatch",
                "dispatch during control": "wrong dispatch",
                "wrong tab": "wrong dispatch",
                "hidden effect": "wrong results",
                "stale": "wrong results",
                "queue": "wrong results",
                "idle": "expected profile_stopped, got unowned",
                "tab": "unexpected tab change",
                "late reload": "unconfirmed manual navigation",
                "profile": "expected None, got profile_stopped",
            },
        )

    def test_session_stop_order_without_retries(self):
        log = self.attempt(stop_trials.session_stop)
        self.assertEqual(
            log[log.index(("A", "Stop", 2)) :],
            [
                step
                for n in (2, 1)  # Idle first, then leased. Session 0 is kept.
                for step in [("A", "Stop", n)]
                + [("A", "status", n)] * 2
                + [("A", "click", n), ("A", "open", n)]
            ]
            + [("A", "baseline", None)]
            + [(a, op, 0) for a in "BA" for op in ("click", "snapshot", "close")],
        )

    def test_session_stop_rejects_wrong_scope(self):
        self.rejects(
            stop_trials.session_stop,
            {
                "sibling": "expected None, got session_stopped",
                "ignored": "unconfirmed session Stop",
            },
        )

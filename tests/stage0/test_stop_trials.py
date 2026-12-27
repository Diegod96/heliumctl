import secrets
import unittest
from unittest.mock import Mock, patch

import run
import stop_trials
from fixture import Site


class Profile(run.Client):
    """Scripted worker replies behind the real response matching. No browser runs."""

    def __init__(self, alias, site, fault):
        self.alias, self.site, self.fault = alias, site, fault
        self.sock = self  # run.receive is patched to read the inbox.
        self.events, self.responses, self.inbox = [], {}, []
        self.sessions, self.queue, self.tabs = {}, [], [1]

    def reply(self, ticket, error=None, **result):
        self.inbox.append(
            {"request": ticket, "error": error}
            if error
            else {"request": ticket, "result": result}
        )

    def emit(self, event, **data):
        self.inbox.append(dict(data, event=event))

    def load(self, run, page):
        with self.site.lock:
            self.site.counts[run, page] += 1

    def dispatch(self, s, *types):
        for kind in types or ("mousePressed", "mouseReleased"):
            self.emit("dispatch", tabId=s["tab"], type=kind)

    def send(self, op, proof="", **args):
        ticket = secrets.token_hex(8)
        s = self.sessions.get(proof)
        if op == "baseline":
            self.reply(ticket, delay=0, tabs=list(self.tabs))
        elif op == "start":
            code = secrets.token_hex(4)
            self.sessions[proof] = {"state": "pending", "code": code}
            scope = dict(alias=self.alias, origin=self.site.origin)
            self.reply(ticket, id=code, code=code, exit=3, dispatched=False, **scope)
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
            self.reply(ticket, closed=s["tab"])
        elif s["page"] == "controls" and self.queue:
            self.queue.append(ticket)
        else:
            if s["page"] == "controls":
                self.queue.append(None)  # Later clicks wait for Stop.
            else:
                s["page"] = "receipt"
                self.load(s["run"], "receipt")
            self.dispatch(s)
            self.reply(ticket, exit=0, navigated=s["page"] == "receipt")
        return ticket

    def native_stop(self):
        s = next(s for s in self.sessions.values() if "tab" in s)
        _, finished, current, *rest = self.queue
        self.dispatch(s)
        self.reply(finished, exit=0)
        self.dispatch(s, "mousePressed")
        if self.fault != "no callback":
            reason = "target_closed" if self.fault == "reason" else "canceled_by_user"
            self.emit("detach", tabId=s["tab"], reason=reason)
        if self.fault == "late dispatch":
            self.dispatch(s, "mouseReleased")
        hidden = self.fault == "hidden effect"
        self.reply(current, "profile_stopped" if hidden else "outcome_unknown")
        for n, ticket in enumerate(rest):
            leaked = self.fault == "queue" and n == 0
            self.reply(ticket, None if leaked else "profile_stopped")
        for other in self.sessions.values():
            if "tab" in other or self.fault != "idle":
                other["state"] = "profile_stopped"


def ui(env, client, action, code="-"):
    if action == "native-stop":
        client.native_stop()
        if client.fault == "profile":
            for s in stop_trials.other_profile(env, client).sessions.values():
                s["state"] = "profile_stopped"
    elif action == "reload":
        if client.fault != "reload":
            client.load(code, "controls")
        if client.fault == "tab":
            client.tabs.append(99)
    else:
        for s in client.sessions.values():
            if action == "Allow" and s["code"] == code:
                s["state"] = "active"
            elif action == "Stop" and (
                client.fault == "sibling"
                or (s["code"] == code and client.fault != "ignored")
            ):
                s["state"] = "session_stopped"


@patch("builtins.print", Mock())  # No live trial ran.
@patch("stop_trials.time.sleep", Mock())
@patch("run.receive", lambda profile: profile.inbox.pop(0))
@patch("trials.ui", ui)
class StopTests(unittest.TestCase):
    def rejects(self, trial, faults):
        with Site() as site:

            def attempt(fault):
                clients = {a: Profile(a, site, fault) for a in "AB"}
                trial(Mock(site=site, clients=clients), clients["A"])

            attempt(None)
            for fault, reason in faults.items():
                with self.subTest(fault), self.assertRaisesRegex(RuntimeError, reason):
                    attempt(fault)

    def test_native_stop_rejects_each_broken_guarantee(self):
        self.rejects(
            stop_trials.active_stop,
            {
                "no callback": "unconfirmed native Stop",
                "reason": "unconfirmed native Stop",
                "late dispatch": "dispatch after Stop",
                "hidden effect": "misreported input",
                "queue": "queued input survived",
                "idle": "expected profile_stopped, got unowned",
                "tab": "unexpected tab change",
                "reload": "unconfirmed manual navigation",
                "profile": "expected None, got profile_stopped",
            },
        )

    def test_session_stop_rejects_wrong_scope(self):
        self.rejects(
            stop_trials.session_stop,
            {
                "sibling": "expected None, got session_stopped",
                "ignored": "expected session_stopped, got unowned",
            },
        )

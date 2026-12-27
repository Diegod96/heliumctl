import unittest
from collections import Counter
from copy import deepcopy
from unittest.mock import Mock, patch

import trials


@patch("builtins.print", Mock())
class UnexpectedTests(unittest.TestCase):
    def observe(
        self,
        page,
        *,
        child=3,
        extra=(),
        error="outcome_unknown",
        late=(),
        focus=0,
        stranger=False,
        other_event=None,
        cleanup_event=None,
    ):
        client = Mock(alias="A", events=[])
        other = Mock(alias="B", events=[])
        env = Mock(clients={"A": client, "B": other})
        env.site.new.return_value = "run"
        effects = Counter({("run", page): 1})
        after = {
            "A": {
                "focusChanges": 0,
                "focusTrace": [],
                "tabs": [
                    {"id": 1, "active": True, "windowId": 5},
                    {"id": 2, "active": False, "windowId": 5},
                ],
                "windows": [{"id": 5, "state": "normal", "focused": True}],
            }
        }
        before = deepcopy(after)
        final = deepcopy(after)
        after["A"]["focusChanges"] += focus
        if stranger:
            after["A"]["tabs"].append({"id": 90})
        actions = [{"tabId": 2}, {"text": "run", "ref": "@e1"}]
        if page == "popup":
            effects["run", "child"] = 1
            after["A"]["tabs"].append({"id": 3, "active": True, "windowId": 6})
            after["A"]["windows"][0]["focused"] = False
            after["A"]["windows"].append({"id": 6, "state": "normal", "focused": True})
            after["A"]["focusTrace"] = ["tab:3", "window:6"]
            after["A"]["focusChanges"] += 2
            final["A"]["focusTrace"] = ["tab:3", "window:6", "window:5"]
            final["A"]["focusChanges"] = 3
            actions.extend([{}, {"safe": True}, {"safe": True}])
        else:
            actions.append({})

        def call(op, *args, **kwargs):
            if op in ("inventory", "snapshot") and client.events:
                client.events.extend(late)
            return actions.pop(0)

        client.call.side_effect = call
        env.site.snapshot.side_effect = [Counter(), effects]

        def reply(ticket):
            if other_event:
                other.events.append(other_event)
            client.events.extend(
                {"event": "dispatch", "tabId": 2, "type": t}
                for t in ("mousePressed", "mouseReleased")
            )
            client.events.extend(extra)
            if page == "popup":
                client.events.extend(
                    [
                        {"event": "window_open_requested", "tabId": 2, "at": 100},
                        {"event": "tab_created", "tabId": 3},
                        {
                            "event": "new_tab_opened",
                            "tabId": 2,
                            "newTabId": child,
                            "requestedAt": 100,
                        },
                    ]
                )
                return {"result": {"exit": 0, "events": ["new_tab_opened"]}}
            client.events.append({"event": "dialog_open", "type": page, "tabId": 2})
            return {"error": error, "events": ["dialog_open"]}

        client.receive_reply.side_effect = reply
        with (
            patch.object(trials, "request", return_value="proof"),
            patch.object(trials, "baseline", side_effect=[before, after, final]),
        ):
            seen = trials.unexpected(env, client, page)
            if cleanup_event:
                client.events.append(cleanup_event)
            trials.check_observers(seen)
        client.send.assert_called_once_with("click", "proof", ref="@e1")

    def test_popup_requires_unowned_matching_child(self):
        self.observe("popup")
        with self.assertRaisesRegex(RuntimeError, "misattributed"):
            self.observe("popup", child=4)
        with self.assertRaisesRegex(RuntimeError, "attachment"):
            self.observe("popup", extra=[{"event": "attach", "tabId": 3}])

    def test_dialog_must_remain_unanswered_and_preserve_uncertainty(self):
        self.observe("alert")
        with self.assertRaisesRegex(RuntimeError, "dialog resolved"):
            self.observe("alert", extra=[{"event": "dialog_closed"}])
        with self.assertRaisesRegex(RuntimeError, "missing dialog context"):
            self.observe("alert", error="stale_ref")

    def test_rejects_late_dispatch_or_dialog_resolution(self):
        with self.assertRaisesRegex(RuntimeError, "input sequence"):
            self.observe(
                "popup",
                late=[{"event": "dispatch", "tabId": 3, "type": "mousePressed"}],
            )
        with self.assertRaisesRegex(RuntimeError, "dialog resolved"):
            self.observe("alert", late=[{"event": "dialog_closed"}])

    def test_rejects_unexplained_focus_or_tab_changes(self):
        with self.assertRaisesRegex(RuntimeError, "unexplained"):
            self.observe("alert", focus=99)
        with self.assertRaisesRegex(RuntimeError, "unexplained"):
            self.observe("popup", focus=1)
        with self.assertRaisesRegex(RuntimeError, "unexplained"):
            self.observe("alert", stranger=True)

    def test_cannot_mix_tab_and_dialog_events(self):
        with self.assertRaisesRegex(RuntimeError, "unexpected UI"):
            self.observe("alert", extra=[{"event": "tab_created", "tabId": 3}])
        with self.assertRaisesRegex(RuntimeError, "unexpected UI"):
            self.observe(
                "popup", late=[{"event": "dialog_open", "tabId": 2, "type": "alert"}]
            )
        with self.assertRaisesRegex(RuntimeError, "dialog resolved"):
            self.observe("popup", late=[{"event": "dialog_closed", "accepted": True}])

    def test_other_profile_and_cleanup_are_observed(self):
        with self.assertRaisesRegex(RuntimeError, "profile B"):
            self.observe("alert", other_event={"event": "tab_created", "tabId": 91})
        with self.assertRaisesRegex(RuntimeError, "profile A"):
            self.observe(
                "alert", cleanup_event={"event": "dialog_closed", "accepted": True}
            )

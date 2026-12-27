import unittest
from collections import Counter
from unittest.mock import Mock, patch

import trials


@patch("builtins.print", Mock())
class UnexpectedTests(unittest.TestCase):
    def observe(self, page, *, child=3, extra=(), error="outcome_unknown"):
        client = Mock(alias="A", events=[])
        env = Mock()
        env.site.new.return_value = "run"
        effects = Counter({("run", page): 1})
        before = {"A": {"focusChanges": 0, "tabs": [{"id": 1}]}}
        after = {"A": {"focusChanges": 0, "tabs": [{"id": 1}, {"id": 2}]}}
        actions = [{"tabId": 2}, {"text": "run", "ref": "@e1"}]
        if page == "popup":
            effects["run", "child"] = 1
            after["A"]["tabs"].append({"id": 3})
            actions.extend([{"safe": True}, {"safe": True}])
        else:
            actions.append({})
        client.call.side_effect = actions
        env.site.snapshot.side_effect = [Counter(), effects]

        def reply(ticket):
            client.events.extend(
                {"event": "dispatch", "tabId": 2, "type": t}
                for t in ("mousePressed", "mouseReleased")
            )
            client.events.extend(extra)
            if page == "popup":
                client.events.extend(
                    [
                        {"event": "window_open_requested", "tabId": 2},
                        {"event": "tab_created", "tabId": 3},
                        {"event": "new_tab_opened", "tabId": 2, "newTabId": child},
                    ]
                )
                return {"result": {"exit": 0, "events": ["new_tab_opened"]}}
            client.events.append({"event": "dialog_open", "type": page, "tabId": 2})
            return {"error": error, "events": ["dialog_open"]}

        client.receive_reply.side_effect = reply
        with (
            patch.object(trials, "request", return_value="proof"),
            patch.object(trials, "baseline", side_effect=[before, after]),
        ):
            trials.unexpected(env, client, page)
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

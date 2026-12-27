import math
import unittest
from unittest.mock import Mock, patch

import trials


class Worker:
    """Timing replies on a fake clock in ms. It has no approval operation."""

    def __init__(self, hold):
        self.hold = hold
        self.now = self.until = 100.1
        self.events = []

    def sleep(self, seconds):
        self.now += seconds * 1000

    def call(self, op, proof="", error=None, **_):
        if op == "close":
            self.now += 2000  # The tab is slow to close, then detaches.
            self.until = self.now + self.hold
            self.events.append(
                {
                    "event": "detach",
                    "reason": "target_closed",
                    "tabId": 7,
                    "at": self.now,
                }
            )
        if error == "profile_cooling_down" and self.now >= self.until:
            raise RuntimeError("hold ended early")
        delay = max(0, math.ceil(self.until - self.now))
        return {
            "tabId": 7,
            "id": "",
            "code": "1234abcd",
            "state": "pending",
            "delay": delay,
            "at": self.now,
            "until": self.until,
        }


class CooldownTests(unittest.TestCase):
    @patch("builtins.print", Mock())
    def test_late_allow_is_staged_before_close_and_pressed_only_after_detach(self):
        worker = Worker(6000)
        client = Mock(alias="A", events=worker.events, responses=(), call=worker.call)
        actions = []

        def popup(env, target, action, code):
            self.assertIs(target, client)
            actions.append((action, code, len(worker.events)))

        with (
            patch.object(trials, "request"),
            patch.object(trials, "time") as clock,
            patch.object(trials, "ui", popup),
        ):
            clock.sleep = worker.sleep
            trials.last_detach(Mock(), client, late_allow=True)
        self.assertEqual(
            actions, [("stage-allow", "1234abcd", 0), ("late-allow", "1234abcd", 1)]
        )

    def reset(self, hold):
        worker = Worker(hold)
        client = Mock(alias="A", events=worker.events, responses=(), call=worker.call)
        with patch.object(trials, "request"), patch.object(trials, "time") as clock:
            clock.sleep = worker.sleep
            clock.monotonic = lambda: worker.now / 1000
            trials.last_detach(Mock(), client)

    @patch("builtins.print", Mock())  # No live trial ran.
    def test_slow_close_cannot_hide_a_short_hold(self):
        self.reset(6000)
        for short in (5999, 5999.9):
            with self.assertRaisesRegex(RuntimeError, "invalid cooldown"):
                self.reset(short)

    def test_reject_inconsistent_retry_immediately_after_stop(self):
        worker = Worker(6000)

        def call(op, *args, **kwargs):
            reply = worker.call(op, *args, **kwargs)
            if (
                kwargs.get("error") == "profile_cooling_down"
                and worker.now == worker.until - 2000
            ):
                reply["delay"] = 5000
            return reply

        client = Mock(alias="A", events=worker.events, responses=(), call=call)
        with (
            patch.object(trials, "request"),
            patch.object(trials, "time") as clock,
            patch.object(trials, "ui", side_effect=lambda *_: worker.sleep(0.5)),
        ):
            clock.sleep = worker.sleep
            with self.assertRaisesRegex(RuntimeError, "invalid cooldown"):
                trials.last_detach(Mock(), client, 4)

    @patch("builtins.print", Mock())
    def test_lingering_warning_must_clear_before_fresh_consent(self):
        for target, warning, duration in [
            (1, "0", 0.5),
            (4, "0", 0.5),
            (1, "1", 0.5),
            (4, "0", 1.0),
        ]:
            worker = Worker(6000)
            client = Mock(
                alias="A", events=worker.events, responses=(), call=worker.call
            )

            def ui(
                env,
                client,
                operation,
                worker=worker,
                duration=duration,
                warning=warning,
            ):
                if operation == "native-stop":
                    worker.sleep(duration)
                else:
                    self.assertEqual(operation, "warning")
                    return warning

            with (
                patch.object(trials, "request") as request,
                patch.object(trials, "time") as clock,
                patch.object(trials, "ui", ui),
            ):
                clock.sleep = worker.sleep
                if warning == "0" and duration == 0.5:
                    trials.last_detach(Mock(), client, target)
                    self.assertEqual(request.call_count, 3)
                else:
                    with self.assertRaisesRegex(
                        RuntimeError, "warning still present|outside target interval"
                    ):
                        trials.last_detach(Mock(), client, target)
                    self.assertEqual(request.call_count, 2)

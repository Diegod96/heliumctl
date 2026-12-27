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
            "state": "pending",
            "delay": delay,
            "at": self.now,
            "until": self.until,
        }


class CooldownTests(unittest.TestCase):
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

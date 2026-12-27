import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fixture import Site


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.site = Site().__enter__()
        self.addCleanup(self.site.__exit__)
        self.a, self.b = self.site.new("A"), self.site.new("B")

    def fetch(self, run, path, data=None, **headers):
        req = Request(f"{self.site.origin}/{run}/{path}", data=data, headers=headers)
        with urlopen(req, timeout=3) as response:
            return response.status, response.read().decode()

    def test_records_duplicate_posts_and_independent_effects(self):
        for _ in range(2):
            _, text = self.fetch(self.a, "submit", b"")
            self.assertIn("Receipt", text)
            self.assertIn(self.site.runs[self.a], text)
        self.fetch(self.b, "start")
        self.assertEqual(
            self.site.snapshot(),
            {(self.a, "submit"): 2, (self.a, "receipt"): 2, (self.b, "start"): 1},
        )

    def test_control_effects_are_counted_independently(self):
        _, html = self.fetch(self.a, "controls")
        self.assertIn("event.isTrusted", html)
        self.assertIn("fetch('effect-0')", html)
        for n in [0, 0, 1]:
            self.assertEqual(self.fetch(self.a, f"effect-{n}")[0], 204)
        self.assertEqual(self.site.snapshot()[self.a, "effect-0"], 2)
        self.assertEqual(self.site.snapshot()[self.a, "effect-1"], 1)

    def test_navigation(self):
        self.assertEqual(self.fetch(self.a, "empty"), (204, ""))
        self.assertIn(self.site.other, self.fetch(self.a, "redirect")[1])
        with urlopen(f"{self.site.other}/{self.a}/hop", timeout=3) as response:
            self.assertEqual(response.url, f"{self.site.origin}/{self.a}/receipt")
        self.assertIn(self.site.origin, self.fetch(self.a, "back")[1])
        with urlopen(
            f"{self.site.origin}/{self.a}/download-file", timeout=3
        ) as response:
            self.assertIn("attachment", response.headers["Content-Disposition"])

    def test_unknown_runs_wrong_hosts_and_wrong_verbs(self):
        for run, path, headers in [
            (self.a, "start", {"Host": "example.org"}),
            (self.a, "submit", {}),
            ("unknown", "receipt", {}),
        ]:
            with self.assertRaises(HTTPError):
                self.fetch(run, path, **headers)
        self.assertFalse(self.site.snapshot())

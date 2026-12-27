import unittest
from unittest.mock import Mock, patch

from run import Environment


class CleanupTests(unittest.TestCase):
    @patch("run.os.kill")
    @patch("run.shutil.rmtree")
    def test_uncertain_inventory_preserves_instance_and_files(self, remove, kill):
        env = Environment.__new__(Environment)
        env.pid, env.root, env.verify = 42, "test root", Mock()
        a, b = Mock(), Mock()
        a.result.return_value = {"safe": True}
        b.result.return_value = {"safe": False}
        for env.clients in ({"A": a}, {"A": a, "B": b}):
            with self.assertRaisesRegex(RuntimeError, "unknown test inventory"):
                env.cleanup()
        kill.assert_not_called()
        remove.assert_not_called()

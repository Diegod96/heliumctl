import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from run import Environment


class CleanupTests(unittest.TestCase):
    def test_frame_extension_must_be_scoped_to_private_root(self):
        with tempfile.TemporaryDirectory() as directory:
            env = Environment.__new__(Environment)
            env.root = Path(directory)
            env.ext = env.root / "extension"
            env.frame_extension = None
            self.assertEqual(env.extension_flag(), f"--load-extension={env.ext}")
            env.frame_extension = env.root.parent
            with self.assertRaisesRegex(RuntimeError, "unexpected frame"):
                env.extension_flag()
            env.frame_extension = env.root / "framed"
            env.frame_extension.symlink_to(env.root.parent)
            with self.assertRaisesRegex(RuntimeError, "unexpected frame"):
                env.extension_flag()
            env.frame_extension.unlink()
            env.frame_extension.mkdir()
            self.assertEqual(
                env.extension_flag(),
                f"--load-extension={env.ext},{env.frame_extension}",
            )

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

    @patch("run.os.kill")
    @patch("run.shutil.rmtree")
    def test_unconfirmed_launch_or_replaced_root_prevents_cleanup(self, remove, kill):
        env = Environment.__new__(Environment)
        env.launch_attempted, env.pid, env.root = True, None, Mock()
        with self.assertRaisesRegex(RuntimeError, "unconfirmed launch"):
            env.cleanup()
        env.pid = 42
        env.root.parent = Path("/private/tmp")
        env.root.name = "hctl-test"
        env.root.is_symlink.return_value = False
        env.original = Mock(st_dev=1, st_ino=2, st_uid=os.getuid(), st_mode=0o700)
        env.root.lstat.return_value = Mock(
            st_dev=1, st_ino=3, st_uid=os.getuid(), st_mode=0o700
        )
        with self.assertRaisesRegex(RuntimeError, "unexpected test root"):
            env.cleanup()
        kill.assert_not_called()
        remove.assert_not_called()

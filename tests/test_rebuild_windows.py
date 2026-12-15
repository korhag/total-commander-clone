"""The update helper never promotes an unverified or partially replaced bundle."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import rebuild_windows as rebuild


class RebuildTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        project = Path(tmp.name)
        self.destination = project / "dist/Waypane"
        self.staged = project / "stage/Waypane"
        self.backup = self.destination.with_name("Waypane.rollback")
        for folder, text in [(self.destination, "original"), (self.staged, "updated")]:
            folder.mkdir(parents=True)
            (folder / "Waypane.exe").write_text(text, encoding="utf8")

    def test_preflight_and_post_install_failures_keep_working_build(self):
        for failures in ([RuntimeError("invalid stage")], [None, RuntimeError("failed startup")]):
            with patch.object(rebuild, "verify", side_effect=failures), self.assertRaises(RuntimeError):
                rebuild.install_verified(self.staged, self.destination, "1.0.0")
            self.assertEqual((self.destination / "Waypane.exe").read_text(), "original")
            self.assertTrue(self.staged.is_dir())

    def test_locked_swap_restores_original(self):
        rename = Path.rename

        def replace(source, target):
            if source == self.staged:
                raise PermissionError("locked")
            return rename(source, target)

        with patch.object(rebuild, "verify"), patch.object(Path, "rename", replace), self.assertRaises(PermissionError):
            rebuild.install_verified(self.staged, self.destination, "1.0.0")
        self.assertEqual((self.destination / "Waypane.exe").read_text(), "original")

    def test_success_verifies_both_paths_before_restart_and_retains_previous(self):
        with patch.object(rebuild, "verify") as verify, patch.object(rebuild.subprocess, "Popen") as launch:
            rebuild.install_verified(self.staged, self.destination, "1.0.0", restart=True)
            self.assertEqual([call.args[0] for call in verify.call_args_list], [self.staged, self.destination])
            launch.assert_called_once()
        self.assertEqual((self.destination / "Waypane.exe").read_text(), "updated")
        self.assertEqual((self.backup / "Waypane.exe").read_text(), "original")

    def test_no_fetch_when_dirty(self):
        with patch.object(rebuild, "getWorkingTreeDirty", return_value=True), \
             patch.object(rebuild.subprocess, "check_output", return_value="main") as git, \
             self.assertRaises(RuntimeError):
            rebuild.git_update(self.staged, "1.0.0")
        self.assertEqual(git.call_count, 1)
        self.assertEqual(git.call_args.args[0][1], "branch")

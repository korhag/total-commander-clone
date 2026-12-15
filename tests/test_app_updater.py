"""
The update check reads this fork, and a missing shell script
does not start a process.
"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import app_updater as updater
from app_updater import (
    PUBLIC_REPO_NAME,
    PUBLIC_REPO_OWNER,
    fetchPublicAppVersionViaHttps,
    launchUpdateAndRebuild,
)


# ------------------------------------------------------------
# Class: TestAppUpdater
# Purpose: The version URL is the fork, and Linux does not
#          quit into a script that is not there.
# ------------------------------------------------------------
class TestAppUpdater(unittest.TestCase):

    def test_version_url_is_the_fork(self):
        seen = []

        def fake_urlopen(request, timeout=0):
            seen.append(request.full_url)
            raise OSError("offline")

        with mock.patch("app_updater.urllib.request.urlopen", fake_urlopen):
            fetchPublicAppVersionViaHttps("main")
        self.assertEqual(PUBLIC_REPO_OWNER, "korhag")
        self.assertEqual(PUBLIC_REPO_NAME, "waypane")
        self.assertIn(
            "https://raw.githubusercontent.com/korhag/"
            "waypane/main/app_version.py",
            seen,
        )

    def test_three_version_comparison(self):
        for running, source, remote, status in (
            ("0.27.0", "0.29.0", "0.27.0", "rebuild_available"),
            ("0.27.0", "0.29.0", "0.29.0", "rebuild_available"),
            ("0.27.0", "0.29.0", None, "rebuild_available"),
            ("0.27.0", "0.27.0", None, "fetch_failed"),
            ("0.27.0", "0.27.0", "0.27.0", "up_to_date"),
            ("0.27.0", "0.26.0", "0.25.0", "local_ahead"),
            ("0.27.0", "0.27.0", "0.26.0", "local_ahead"),
            ("0.27.0", "0.29.0", "0.30.0", "update_available"),
            ("0.27.0", None, "0.30.0", "update_available"),
            ("0.27.0", "0.9.0", "0.27.0", "up_to_date"),
        ):
            with self.subTest(running=running, source=source, remote=remote):
                self.assertEqual(updater.versionStatus(running, source, remote)[0], status)

    def test_read_only_check_including_uncommitted_source_and_network_failure(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "app_version.py"
            source.write_text('# APP_VERSION = "9.9.9"\nAPP_VERSION = "0.29.0"\nraise RuntimeError', encoding="utf8")
            (Path(root) / ".git").mkdir()
            (Path(root) / "scripts").mkdir()
            (Path(root) / "scripts/rebuild_windows.py").touch()
            (Path(root) / "Waypane.spec").touch()
            with mock.patch.object(updater, "resolveUpdateRepoRoot", return_value=root), \
                 mock.patch.object(updater, "fetchPublicAppVersionViaHttps", return_value=(None, "offline")), \
                 mock.patch.object(updater, "_runGit", side_effect=AssertionError("unexpected Git call")):
                result = updater.checkRemoteAppVersion("0.27.0")
            self.assertEqual(result["source_version"], "0.29.0")
            self.assertEqual(result["remote_error"], "offline")
            self.assertTrue(result["checked_at"])
            self.assertEqual(result["can_rebuild"], os.name == "nt")
            self.assertFalse(result["can_update"])
            self.assertFalse(result["can_publish"])

    def test_dirty_checkout_blocks_download_and_skip_applies_only_to_remote(self):
        with mock.patch.object(updater, "readSourceVersion", return_value="0.27.0"), \
             mock.patch.object(updater, "fetchPublicAppVersionViaHttps", return_value=("0.29.0", "main")), \
             mock.patch.object(updater, "_gitAvailable", return_value=True), \
             mock.patch.object(updater, "getWorkingTreeDirty", return_value=True):
            result = updater.checkRemoteAppVersion("0.27.0")
            self.assertEqual(result["status"], "update_available")
            self.assertFalse(result["can_update"])
            self.assertTrue(result["blocked"])
            self.assertEqual(updater.checkRemoteAppVersion("0.27.0", skip_version="0.29.0")["status"], "skipped")
            with mock.patch.object(updater, "readSourceVersion", return_value="0.29.0"):
                self.assertEqual(updater.checkRemoteAppVersion("0.27.0", skip_version="0.29.0")["status"],
                                 "rebuild_available")

    @unittest.skipUnless(os.name == "nt", "Windows build launcher")
    def test_local_launcher_never_fetches_or_downgrades(self):
        root = str(Path(__file__).resolve().parents[1])
        with mock.patch.object(updater, "readSourceVersion", return_value="0.29.0"), \
             mock.patch.object(updater, "_runGit", side_effect=AssertionError("unexpected Git call")), \
             mock.patch.object(updater.subprocess, "Popen") as popen:
            for expected in ("0.25.0", "0.27.0", "0.31.0"):
                ok, _ = launchUpdateAndRebuild(root, mode="local", running="0.27.0", expected_version=expected)
                self.assertFalse(ok)
            popen.assert_not_called()
            ok, _ = launchUpdateAndRebuild(root, mode="local", running="0.27.0", expected_version="0.29.0")
            self.assertTrue(ok)
            command = popen.call_args.args[0]
            self.assertIn("local", command)
            self.assertIn("--restart", command)
            self.assertNotIn("remote", command)

    def test_missing_shell_script_does_not_start_a_process(self):
        if os.name == "nt":
            self.skipTest("Windows starts the batch file")
        with tempfile.TemporaryDirectory() as root:
            scripts = os.path.join(root, "scripts")
            os.makedirs(scripts)
            with open(os.path.join(scripts, "update-and-rebuild.bat"), "w", encoding="utf-8"):
                pass
            with mock.patch("app_updater.subprocess.Popen") as popen:
                ok, message = launchUpdateAndRebuild(root)
            popen.assert_not_called()
            self.assertFalse(ok)
            self.assertIn("git pull", message.lower())

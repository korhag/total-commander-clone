"""Manual checks, startup preferences and the confirmation boundary for rebuilding."""
from unittest import TestCase, mock

from PyQt5.QtWidgets import QApplication, QMessageBox, QPushButton

from file_manager_app import FileManagerApp
from update_dialog import UpdateDialog

_APP = QApplication.instance() or QApplication([])


class UpdateDialogTests(TestCase):
    def setUp(self):
        self.result = dict(status="rebuild_available", local="0.27.0", source_version="0.29.0",
                           remote="0.27.0", can_rebuild=True, repo_root="project",
                           repository="korhag/waypane", branch="main", checked_at="today",
                           message="Newer source is ready on this computer.")

    def test_newer_source_has_own_action_and_no_publish_or_download(self):
        dialog = UpdateDialog(self.result)
        self.addCleanup(dialog.deleteLater)
        versions = [label.text() for label in dialog.versions.values()]
        self.assertEqual(versions, ["v0.27.0", "v0.29.0", "v0.27.0"])
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        self.assertEqual(set(buttons), {"Rebuild local", "Check again", "Close"})
        buttons["Rebuild local"].click()
        self.assertEqual(dialog.action, "local")

    def test_offline_check_keeps_local_rebuild(self):
        dialog = UpdateDialog(dict(self.result, remote="", remote_error="offline"))
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.versions["remote"].text(), "Unavailable")
        self.assertTrue(any(b.text() == "Rebuild local" for b in dialog.findChildren(QPushButton)))

    def test_no_launch_if_prompt_editor_or_transfer_cancelled(self):
        for reply, edited, stopped in [(QMessageBox.No, True, True), (QMessageBox.Yes, False, True),
                                       (QMessageBox.Yes, True, False)]:
            window = mock.Mock()
            window._finishEditing.return_value = edited
            window._stopTransfersForClose.return_value = stopped
            with mock.patch.object(QMessageBox, "question", return_value=reply), \
                 mock.patch("file_manager_app.launchUpdateAndRebuild") as launch:
                FileManagerApp._beginUpdateAndRebuild(window, self.result, "local")
                launch.assert_not_called()
                window.close.assert_not_called()

    def test_launch_failure_keeps_app_open(self):
        window = mock.Mock()
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             mock.patch.object(QMessageBox, "warning") as warning, \
             mock.patch("file_manager_app.launchUpdateAndRebuild", return_value=(False, "missing Python")):
            FileManagerApp._beginUpdateAndRebuild(window, self.result, "local")
        warning.assert_called_once()
        window.close.assert_not_called()

    def test_skipped_and_failed_startup_checks_stay_quiet(self):
        window = mock.Mock(_closing=False, _update_check_manual=False, _update_check_publish_intent=False)
        with mock.patch("file_manager_app.UpdateDialog") as dialog:
            for status in ("skipped", "fetch_failed", "local_ahead", "up_to_date"):
                FileManagerApp._onUpdateCheckResult(window, dict(self.result, status=status))
            dialog.assert_not_called()

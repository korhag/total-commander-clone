"""Copy/move outcomes, unattended recovery, and large size regressions."""
import os
import tempfile
import time
import unittest
from unittest import mock

from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from file_operation_queue import FileOperationQueue, STATUS_CANCELLED, STATUS_PARTIAL
from folder_stats import FolderSizeWorker, folderTreeStats
from file_properties_dialog import FilePropertiesDialog
from file_manager_app import FileManagerApp
from settings_manager import SettingsManager
from resilient_transfer import ResilientTransferWorker, path_signature
from size_format import formatFileSize
from transfers_bar import TransfersBar, TransferIssuesDialog


APP = QApplication.instance() or QApplication([])


def write(path, content=b'data'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as stream:
        stream.write(content)


def read(path):
    with open(path, 'rb') as stream:
        return stream.read()


def wait_for(predicate, timeout=10000):
    deadline = time.monotonic() + timeout / 1000
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(10)
    if not predicate():
        raise AssertionError('Timed out waiting for transfer')


class TransferWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = self.temp.name
        self.source = os.path.join(self.root, 'source')
        self.target = os.path.join(self.root, 'target')
        os.makedirs(self.source)
        os.makedirs(self.target)

    def worker(self, operation='copy', source=None, **kwargs):
        return ResilientTransferWorker(operation, [source or self.source], self.target, **kwargs)

    def test_nested_failure_and_conflict_do_not_stop_other_files(self):
        good = os.path.join(self.source, 'nested', 'good')
        bad = os.path.join(self.source, 'nested', 'bad')
        conflict = os.path.join(self.source, 'clash')
        write(good, b'good')
        write(bad, b'bad')
        write(conflict, b'new')
        dest = os.path.join(self.target, 'source')
        write(os.path.join(dest, 'clash'), b'old')
        write(os.path.join(dest, 'existing'), b'keep')
        worker = self.worker()
        real_open = open

        def sometimes_locked(path, *args, **kwargs):
            if os.fspath(path) == bad:
                raise PermissionError('file is in use')
            return real_open(path, *args, **kwargs)

        with mock.patch('builtins.open', side_effect=sometimes_locked):
            worker.run()
        self.assertEqual(read(os.path.join(dest, 'nested', 'good')), b'good')
        self.assertEqual(read(os.path.join(dest, 'clash')), b'old')
        self.assertEqual(read(os.path.join(dest, 'existing')), b'keep')
        self.assertFalse(os.path.exists(os.path.join(dest, 'nested', 'bad')))
        self.assertEqual({issue['kind'] for issue in worker.issues}, {'error', 'conflict'})
        self.assertEqual(worker.result['bytes'], 4)

    def test_move_leaves_only_failed_and_conflicting_files(self):
        write(os.path.join(self.source, 'good'), b'good')
        write(os.path.join(self.source, 'bad'), b'bad')
        write(os.path.join(self.source, 'conflict'), b'new')
        dest = os.path.join(self.target, 'source')
        write(os.path.join(dest, 'conflict'), b'old')
        worker = self.worker('move')
        real_open = open

        def sometimes_locked(path, *args, **kwargs):
            if os.fspath(path) == os.path.join(self.source, 'bad'):
                raise PermissionError('locked')
            return real_open(path, *args, **kwargs)

        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch('builtins.open', side_effect=sometimes_locked):
            worker.run()
        self.assertEqual(read(os.path.join(dest, 'good')), b'good')
        self.assertFalse(os.path.exists(os.path.join(self.source, 'good')))
        self.assertEqual(read(os.path.join(self.source, 'bad')), b'bad')
        self.assertEqual(read(os.path.join(self.source, 'conflict')), b'new')
        self.assertEqual(read(os.path.join(dest, 'conflict')), b'old')

    def test_move_cleanup_error_keeps_complete_copy_and_original(self):
        source = os.path.join(self.source, 'one')
        write(source, b'keep')
        worker = self.worker('move', source)
        real_unlink = os.unlink

        def locked(path, *args, **kwargs):
            if os.fspath(path) == source:
                raise PermissionError('in use')
            return real_unlink(path, *args, **kwargs)

        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch('resilient_transfer.os.unlink', side_effect=locked):
            worker.run()
        self.assertEqual(read(source), b'keep')
        self.assertEqual(read(os.path.join(self.target, 'one')), b'keep')
        self.assertEqual(worker.issues[0]['kind'], 'cleanup')

    def test_cancel_keeps_finished_files_and_removes_temporary_files(self):
        for name in ('a', 'b', 'c'):
            write(os.path.join(self.source, name))
        worker = self.worker()
        real_copy = worker._copy_file

        def stop_after_first(*args):
            real_copy(*args)
            worker.cancel()

        with mock.patch.object(worker, '_copy_file', side_effect=stop_after_first):
            worker.run()
        output = os.listdir(os.path.join(self.target, 'source'))
        self.assertEqual(len(output), 1)
        self.assertNotIn('.waypane-', output[0])
        self.assertTrue(worker.result['cancelled'])
        self.assertEqual(len(os.listdir(self.source)), 3)

    def test_cancel_during_file_removes_partial_output(self):
        source = os.path.join(self.source, 'large')
        write(source, b'x' * (3 * 1024 * 1024))
        worker = self.worker(source=source)
        def cancel_after_progress(*_args):
            if worker.current_bytes:
                worker.cancel()
        worker.progressChanged.connect(cancel_after_progress, Qt.DirectConnection)
        worker.last_update = -1
        with mock.patch('resilient_transfer.time.monotonic', side_effect=range(1000)):
            worker.run()
        self.assertTrue(worker.result['cancelled'])
        self.assertFalse(os.path.exists(os.path.join(self.target, 'large')))
        self.assertEqual(os.listdir(self.target), [])
        self.assertEqual(os.path.getsize(source), 3 * 1024 * 1024)

    def test_failed_replace_preserves_previous_destination(self):
        source = os.path.join(self.source, 'one')
        destination = os.path.join(self.target, 'one')
        write(source, b'new')
        write(destination, b'old')
        worker = self.worker(source=source, pairs=[(source, destination)], choice='replace',
                             expected={destination: path_signature(destination)})
        with mock.patch('resilient_transfer.os.replace', side_effect=OSError('disk full')):
            worker.run()
        self.assertEqual(read(destination), b'old')
        self.assertEqual(read(source), b'new')
        self.assertEqual(worker.issues[0]['kind'], 'error')
        self.assertFalse(any(name.startswith('.waypane-') for name in os.listdir(self.target)))

    def test_replace_refuses_changed_destination(self):
        source = os.path.join(self.source, 'one')
        destination = os.path.join(self.target, 'one')
        write(source, b'new')
        write(destination, b'old')
        expected = path_signature(destination)
        write(destination, b'changed by another app')
        worker = self.worker(source=source, pairs=[(source, destination)], choice='replace',
                             expected={destination: expected})
        worker.run()
        self.assertEqual(read(destination), b'changed by another app')
        self.assertEqual(worker.issues[0]['kind'], 'conflict')

    def test_source_change_during_copy_does_not_delete_original(self):
        source = os.path.join(self.source, 'one')
        write(source, b'original')
        worker = self.worker('move', source)
        real_copystat = __import__('shutil').copystat

        def modify_after_copy(src, dest):
            real_copystat(src, dest)
            write(src, b'changed')

        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch('resilient_transfer.shutil.copystat', side_effect=modify_after_copy):
            worker.run()
        self.assertEqual(read(source), b'changed')
        self.assertEqual(read(os.path.join(self.target, 'one')), b'original')
        self.assertEqual(worker.issues[0]['kind'], 'cleanup')

    def test_same_volume_folder_rename_skips_scanning(self):
        write(os.path.join(self.source, 'nested', 'one'))
        worker = self.worker('move')
        with mock.patch('resilient_transfer.os.scandir', side_effect=AssertionError('unnecessary scan')):
            worker.run()
        self.assertFalse(os.path.exists(self.source))
        self.assertEqual(worker.result['folders'], 1)

    def test_folder_inside_itself_is_rejected(self):
        write(os.path.join(self.source, 'one'))
        worker = ResilientTransferWorker('copy', [self.source], self.source)
        worker.run()
        self.assertIn('into itself', worker.issues[0]['error'])
        self.assertFalse(os.path.exists(os.path.join(self.source, 'source')))

    def test_move_does_not_overwrite_a_destination_that_appears_during_rename(self):
        source = os.path.join(self.source, 'file')
        destination = os.path.join(self.target, 'file')
        write(source, b'source')
        worker = self.worker('move', source)
        def race(_src, dest):
            write(dest, b'other app')
            raise FileExistsError('destination appeared')
        with mock.patch('resilient_transfer._rename_no_replace', side_effect=race):
            worker.run()
        self.assertEqual(read(destination), b'other app')
        self.assertEqual(read(source), b'source')
        self.assertEqual(worker.issues[0]['kind'], 'conflict')


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = self.temp.name
        self.src = os.path.join(self.root, 'src')
        self.dst = os.path.join(self.root, 'dst')
        os.makedirs(self.src)
        os.makedirs(self.dst)
        self.queue = FileOperationQueue()

    def test_conflict_does_not_block_next_job_and_can_be_resolved(self):
        conflict = os.path.join(self.src, 'clash')
        other = os.path.join(self.src, 'other')
        write(conflict, b'incoming')
        write(other, b'other')
        write(os.path.join(self.dst, 'clash'), b'existing')
        self.queue.enqueueCopy([conflict], self.dst)
        self.queue.enqueueCopy([other], self.dst)
        wait_for(lambda: not self.queue.hasActiveWork())
        first, second = self.queue.tasks()
        self.assertEqual(read(os.path.join(self.dst, 'other')), b'other')
        self.assertEqual(first.issues[0]['kind'], 'conflict')
        self.assertEqual(second.status, 'completed')
        bar = TransfersBar()
        bar.updateFromQueue(self.queue)
        self.assertFalse(bar.isHidden())
        self.assertIn('Review', bar._details_btn.text())
        dialog = TransferIssuesDialog(self.queue, first)
        dialog._table.selectAll()
        dialog._act('keep_both')
        wait_for(lambda: not self.queue.hasActiveWork())
        self.assertEqual(read(os.path.join(self.dst, 'clash')), b'existing')
        self.assertEqual(read(os.path.join(self.dst, 'clash (1)')), b'incoming')
        self.assertEqual(self.queue.issueCount(), 0)
        self.assertIn('Review finished', first.message)
        dialog.close()

    def test_partial_status_and_retry_failed_only(self):
        good = os.path.join(self.src, 'good')
        bad = os.path.join(self.src, 'bad')
        write(good, b'good')
        self.queue.enqueueCopy([good, bad], self.dst)
        wait_for(lambda: not self.queue.hasActiveWork())
        task = self.queue.tasks()[0]
        self.assertEqual(task.status, STATUS_PARTIAL)
        self.assertEqual(task.issues[0]['source'], bad)
        write(bad, b'now available')
        self.queue.reviewIssues(task.id, task.issues[:], 'retry')
        wait_for(lambda: not self.queue.hasActiveWork())
        self.assertEqual(read(os.path.join(self.dst, 'bad')), b'now available')
        self.assertEqual(self.queue.issueCount(), 0)
        self.assertEqual(read(os.path.join(self.dst, 'good')), b'good')

    def test_resolving_last_conflict_removes_empty_original_folders(self):
        source = os.path.join(self.src, 'folder')
        conflict = os.path.join(source, 'nested', 'clash')
        existing = os.path.join(self.dst, 'folder', 'nested', 'clash')
        write(conflict, b'incoming')
        write(os.path.join(source, 'good'), b'good')
        write(existing, b'existing')
        self.queue.enqueueMove([source], self.dst)
        wait_for(lambda: not self.queue.hasActiveWork())
        task = self.queue.tasks()[0]
        self.assertTrue(os.path.exists(conflict))
        self.queue.reviewIssues(task.id, task.issues[:], 'keep_both')
        wait_for(lambda: not self.queue.hasActiveWork())
        self.assertFalse(os.path.exists(source))
        self.assertEqual(read(existing), b'existing')
        self.assertEqual(read(os.path.join(self.dst, 'folder', 'nested', 'clash (1)')), b'incoming')

    def test_changed_destination_stays_untouched_during_review(self):
        source = os.path.join(self.src, 'clash')
        dest = os.path.join(self.dst, 'clash')
        write(source, b'incoming')
        write(dest, b'existing')
        self.queue.enqueueCopy([source], self.dst)
        wait_for(lambda: not self.queue.hasActiveWork())
        task = self.queue.tasks()[0]
        write(dest, b'someone changed this destination')
        self.queue.reviewIssues(task.id, task.issues[:], 'replace')
        wait_for(lambda: not self.queue.hasActiveWork())
        self.assertEqual(read(dest), b'someone changed this destination')
        self.assertEqual(self.queue.issueCount(), 1)
        self.assertEqual(self.queue.tasks()[-1].issues[0]['kind'], 'conflict')

    def test_retry_cancelled_in_queue_restores_review_issue(self):
        source = os.path.join(self.src, 'missing')
        self.queue.enqueueCopy([source], self.dst)
        wait_for(lambda: not self.queue.hasActiveWork())
        origin = self.queue.tasks()[0]
        # Keep the queue occupied so the retry remains pending.
        self.queue._worker = object()
        retry_id = self.queue.reviewIssues(origin.id, origin.issues[:], 'retry')
        self.queue.cancelTask(retry_id)
        self.queue._worker = None
        self.assertEqual(self.queue.tasks()[-1].status, STATUS_CANCELLED)
        self.assertEqual(len(origin.issues), 1)
        self.assertFalse(origin.issues[0].get('retrying', False))

    def test_successful_move_does_not_clear_new_clipboard_content(self):
        original = os.path.join(self.src, 'original')
        newer = os.path.join(self.src, 'newer')
        owner = mock.Mock()
        owner._clipboard_mode = 'copy'
        owner._clipboard_paths = [newer]
        clipboard = mock.Mock()
        clipboard.mimeData.return_value.hasUrls.return_value = False
        with mock.patch('file_manager_app.QApplication.clipboard', return_value=clipboard):
            FileManagerApp._clearClipboardIfUnchanged(owner, [original])
        self.assertEqual(owner._clipboard_paths, [newer])
        self.assertEqual(owner._clipboard_mode, 'copy')
        clipboard.clear.assert_not_called()

    def test_main_window_keeps_queue_running_without_warning_dialog(self):
        first = os.path.join(self.src, 'clash')
        second = os.path.join(self.src, 'next')
        write(first, b'new')
        write(second, b'next')
        write(os.path.join(self.dst, 'clash'), b'old')
        settings = SettingsManager(self.root, enable_backup=False)
        settings.setSetting('cache_recursive_scans', False)
        window = FileManagerApp(settings)
        self.addCleanup(window.close)
        with mock.patch('file_manager_app.QMessageBox.warning') as warning:
            window._transfer_queue.enqueueCopy([first], self.dst)
            window._transfer_queue.enqueueCopy([second], self.dst)
            wait_for(lambda: not window._transfer_queue.hasActiveWork())
            warning.assert_not_called()
        self.assertEqual(read(os.path.join(self.dst, 'next')), b'next')
        self.assertEqual(window._transfer_queue.issueCount(), 1)
        self.assertFalse(window._transfers_bar.isHidden())


class SizeTests(unittest.TestCase):
    def test_queued_worker_signal_preserves_large_totals(self):
        for size in (2**31, 3245367741, 2**32, 2**40 + 95):
            seen = []
            worker = FolderSizeWorker('ignored')
            worker.finishedOk.connect(lambda total, *_: seen.append(total))
            with mock.patch('folder_stats.folderTreeStats', return_value=(size, 3, 4)):
                worker.start()
                wait_for(lambda: bool(seen))
                worker.wait()
            self.assertEqual(seen, [size])
        self.assertEqual(formatFileSize(3245367741), '3.0 GB')
        self.assertEqual(formatFileSize(15360), '15.0 KB')

    def test_unreadable_folder_is_not_reported_as_a_complete_total(self):
        def walk(_path, onerror=None):
            yield 'root', [], ['file']
            onerror(PermissionError('unreadable'))
        with mock.patch('folder_stats.os.walk', side_effect=walk), \
             mock.patch('folder_stats.os.path.getsize', return_value=10):
            self.assertIsNone(folderTreeStats('root'))

    def test_properties_displays_human_and_exact_large_size(self):
        with tempfile.TemporaryDirectory() as root:
            entry = dict(name=os.path.basename(root), full_path=root, is_dir=True, type='Folder')
            with mock.patch('folder_stats.folderTreeStats', return_value=(3245367741, 103529, 11330)):
                dialog = FilePropertiesDialog(entry)
                wait_for(lambda: 'GB' in dialog._size_label.text())
                self.assertIn('3.0 GB', dialog._size_label.text())
                self.assertIn('3,245,367,741 bytes', dialog._size_label.text())
                self.assertIn('103,529 files', dialog._size_label.text())
                dialog.reject()


if __name__ == '__main__':
    unittest.main()

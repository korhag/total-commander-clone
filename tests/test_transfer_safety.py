"""Regression coverage for archive and Trash safety."""
import builtins
import os
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from archive_operations import ArchiveCompressWorker
from archive_backend import find7zExecutable
from file_operation_queue import FileOperationQueue
from resilient_transfer import destination_fingerprint
from transfer_ledger import TransferLedger, digest


APP = QApplication.instance() or QApplication([])


def wait_for(predicate):
    end = time.monotonic() + 10
    while not predicate() and time.monotonic() < end:
        QTest.qWait(10)
    if not predicate():
        raise AssertionError('Timed out waiting for queued work')


class ArchiveSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = self.temp.name
        self.source = os.path.join(self.root, 'source.txt')
        self.target = os.path.join(self.root, 'archive.zip')
        with open(self.source, 'wb') as file:
            file.write(b'source')
        with open(self.target, 'wb') as file:
            file.write(b'old archive')
        self.expected = destination_fingerprint(self.target)

    def worker(self):
        return ArchiveCompressWorker([self.source], self.target, 'zip', 'normal',
                                     base_dir=self.root, replace_existing=True,
                                     expected_destination=self.expected)

    def bytes_at(self, path):
        with open(path, 'rb') as file:
            return file.read()

    def test_failed_build_keeps_existing_archive(self):
        worker = self.worker()
        def fail(_names):
            with open(worker._destination, 'wb') as file:
                file.write(b'partial')
            raise OSError('disk full')
        with mock.patch.object(worker, '_compressDirect', side_effect=fail):
            worker.run()
        self.assertEqual(self.bytes_at(self.target), b'old archive')
        self.assertIn('disk full', worker.result['issues'][0]['error'])
        self.assertFalse(any(name.startswith('.waypane-archive-') for name in os.listdir(self.root)))

    def test_cancelled_build_keeps_existing_archive(self):
        worker = self.worker()
        def cancel(_names):
            with open(worker._destination, 'wb') as file:
                file.write(b'partial')
            worker.cancel()
        with mock.patch.object(worker, '_compressDirect', side_effect=cancel):
            worker.run()
        self.assertTrue(worker.result['cancelled'])
        self.assertEqual(self.bytes_at(self.target), b'old archive')

    def test_archive_cannot_be_staged_inside_source_folder(self):
        folder = os.path.join(self.root, 'folder')
        os.mkdir(folder)
        with open(os.path.join(folder, 'file'), 'wb') as file:
            file.write(b'data')
        target = os.path.join(folder, 'archive.zip')
        worker = ArchiveCompressWorker([folder], target, 'zip', 'normal', base_dir=self.root)
        with mock.patch.object(worker, '_compressDirect') as compress:
            worker.run()
        compress.assert_not_called()
        self.assertFalse(os.path.exists(target))
        self.assertIn('outside the folder', worker.result['issues'][0]['error'])

    def test_destination_changed_during_build_is_not_replaced(self):
        worker = self.worker()
        def change(_names):
            with open(worker._destination, 'wb') as file:
                file.write(b'new archive')
            with open(self.target, 'wb') as file:
                file.write(b'changed by another program')
        with mock.patch.object(worker, '_compressDirect', side_effect=change):
            worker.run()
        self.assertEqual(self.bytes_at(self.target), b'changed by another program')
        self.assertEqual(worker.result['issues'][0]['kind'], 'conflict')

    @unittest.skipUnless(os.name == 'nt', 'Safe replacement uses Windows handle semantics')
    def test_successful_build_replaces_existing_archive(self):
        worker = self.worker()
        def build(_names):
            with open(worker._destination, 'wb') as file:
                file.write(b'new archive')
        with mock.patch.object(worker, '_compressDirect', side_effect=build):
            worker.run()
        self.assertEqual(self.bytes_at(self.target), b'new archive')
        self.assertEqual(worker.result['issues'], [])
        self.assertFalse(any(name.startswith('.waypane-') for name in os.listdir(self.root)))

    def test_conflicting_archive_can_be_retried_as_keep_both(self):
        queue = FileOperationQueue()
        def build(worker, _names):
            with open(worker._destination, 'wb') as file:
                file.write(b'new archive')
        with mock.patch.object(ArchiveCompressWorker, '_compressDirect', autospec=True, side_effect=build):
            queue.enqueueCompress([self.source], self.target, 'zip', 'normal', base_dir=self.root)
            wait_for(lambda: not queue.hasActiveWork())
            task = queue.tasks()[0]
            self.assertEqual(task.issues[0]['kind'], 'conflict')
            queue.reviewIssues(task.id, task.issues[:], 'keep_both')
            wait_for(lambda: not queue.hasActiveWork())
        self.assertEqual(queue.issueCount(), 0)
        self.assertEqual(self.bytes_at(self.target), b'old archive')
        self.assertEqual(self.bytes_at(os.path.join(self.root, 'archive (1).zip')), b'new archive')

    @unittest.skipUnless(os.name == 'nt', 'Safe replacement uses Windows handle semantics')
    def test_conflicting_archive_can_be_retried_as_replace(self):
        queue = FileOperationQueue()
        def build(worker, _names):
            with open(worker._destination, 'wb') as file:
                file.write(b'new archive')
        with mock.patch.object(ArchiveCompressWorker, '_compressDirect', autospec=True, side_effect=build):
            queue.enqueueCompress([self.source], self.target, 'zip', 'normal', base_dir=self.root)
            wait_for(lambda: not queue.hasActiveWork())
            task = queue.tasks()[0]
            queue.reviewIssues(task.id, task.issues[:], 'replace')
            wait_for(lambda: not queue.hasActiveWork())
        self.assertEqual(queue.issueCount(), 0)
        self.assertEqual(self.bytes_at(self.target), b'new archive')

    @unittest.skipUnless(os.name == 'nt' and find7zExecutable(), 'Windows and 7-Zip required')
    def test_real_7zip_replacement_is_readable(self):
        worker = self.worker()
        worker.run()
        self.assertEqual(worker.result['issues'], [])
        with zipfile.ZipFile(self.target) as archive:
            self.assertEqual(archive.read('source.txt'), b'source')


class TrashSafetyTests(unittest.TestCase):
    def test_missing_trash_dependency_keeps_files_and_retry_can_complete(self):
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, 'item')
            with open(source, 'wb') as file:
                file.write(b'keep')
            queue = FileOperationQueue()
            real_import = builtins.__import__
            def missing(name, *args, **kwargs):
                if name == 'send2trash':
                    raise ImportError('missing')
                return real_import(name, *args, **kwargs)
            with mock.patch('builtins.__import__', side_effect=missing):
                queue.enqueueDelete([source])
                wait_for(lambda: not queue.hasActiveWork())
            task = queue.tasks()[0]
            self.assertTrue(os.path.exists(source))
            self.assertIn('original was kept', task.issues[0]['error'])
            trash = os.path.join(root, 'fake-trash')
            with mock.patch('send2trash.send2trash', side_effect=lambda path: os.rename(path, trash)):
                queue.reviewIssues(task.id, task.issues[:], 'retry')
                wait_for(lambda: not queue.hasActiveWork())
            self.assertFalse(os.path.exists(source))
            self.assertTrue(os.path.exists(trash))
            self.assertEqual(queue.issueCount(), 0)


class RetryLedgerTests(unittest.TestCase):
    def test_large_ledger_spills_hashed_entries_and_cleans_up(self):
        ledger = TransferLedger()
        self.addCleanup(ledger.close)
        ledger.LIMIT = 2
        values = (digest('destination'), digest('source fingerprint'), digest('output fingerprint'))
        for index in range(4):
            ledger[f'secret-path-{index}'] = values
        self.assertIsNotNone(ledger._path)
        self.assertEqual(ledger.get('secret-path-0'), values)
        self.assertEqual(ledger.get('secret-path-3'), values)
        with open(ledger._path, 'rb') as file:
            self.assertNotIn(b'secret-path', file.read())
        path = ledger._path
        ledger.close()
        self.assertFalse(os.path.exists(path))

    def test_live_ledger_is_removed_on_normal_process_exit(self):
        code = (
            'from transfer_ledger import TransferLedger, digest; '
            'ledger=TransferLedger(); ledger.LIMIT=0; '
            "ledger['path']=(digest(1),digest(2),digest(3)); "
            'print(ledger._path)'
        )
        result = subprocess.run([sys.executable, '-B', '-c', code], check=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        path = result.stdout.strip()
        self.assertTrue(path)
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(path + '-journal'))

    def test_ledger_storage_failure_does_not_stop_other_files(self):
        from resilient_transfer import ResilientTransferWorker
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, 'source')
            target = os.path.join(root, 'target')
            os.makedirs(source)
            os.makedirs(target)
            for name in ('one', 'two'):
                with open(os.path.join(source, name), 'wb') as file:
                    file.write(name.encode())
            ledger = TransferLedger()
            ledger.LIMIT = 0
            worker = ResilientTransferWorker('copy', [source], target, ledger=ledger)
            with mock.patch('transfer_ledger.sqlite3.connect', side_effect=OSError('disk full')):
                worker.run()
            self.assertEqual(worker.files_done, 2)
            self.assertEqual(len(worker.issues), 1)
            self.assertIn('retry history', worker.issues[0]['error'])
            self.assertEqual(sorted(os.listdir(os.path.join(target, 'source'))), ['one', 'two'])
            ledger.close()


class StreamCapabilityTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows stream enumeration')
    def test_enumeration_failure_only_means_no_streams_when_volume_confirms_it(self):
        import windows_file_safety as safety
        with mock.patch.object(safety._kernel, 'FindFirstStreamW', return_value=safety._INVALID_HANDLE), \
             mock.patch.object(safety.ctypes, 'get_last_error', return_value=87):
            with mock.patch.object(safety, '_volume_has_streams', return_value=False):
                self.assertEqual(safety.stream_names('test'), [])
            with mock.patch.object(safety, '_volume_has_streams', return_value=True):
                with self.assertRaises(OSError):
                    safety.stream_names('test')
            with mock.patch.object(safety, '_volume_has_streams', side_effect=OSError('unknown volume')):
                with self.assertRaises(OSError):
                    safety.stream_names('test')


if __name__ == '__main__':
    unittest.main()

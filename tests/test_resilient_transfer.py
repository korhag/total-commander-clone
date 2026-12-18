"""Copy/move outcomes, unattended recovery, and large size regressions."""
import ctypes
from datetime import datetime
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog, QFileDialog

from file_operation_queue import FileOperationQueue, STATUS_CANCELLED, STATUS_PARTIAL
from folder_stats import FolderSizeWorker, folderTreeStats
from file_properties_dialog import FilePropertiesDialog
from file_manager_app import FileManagerApp
from settings_manager import SettingsManager
from resilient_transfer import ResilientTransferWorker, destination_fingerprint, _is_link
from windows_file_safety import LockedFile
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

    def test_copy_windows_executable_names_into_empty_folder(self):
        for index, ext in enumerate(('exe', 'EXE', 'cmd', 'bat', 'com')):
            write(os.path.join(self.source, f'plain{index}.{ext}'), ext.encode())
        worker = self.worker()
        worker.run()
        self.assertEqual(worker.issues, [])
        self.assertEqual(worker.result['copied'], 5)
        for name in os.listdir(self.source):
            self.assertEqual(read(os.path.join(self.target, 'source', name)), read(os.path.join(self.source, name)))

    @unittest.skipUnless(os.name == 'nt', 'Windows replacement and recovery handles')
    def test_executable_move_overwrite_removes_only_verified_original(self):
        source = os.path.join(self.source, 'app.exe')
        dest = os.path.join(self.target, 'app.exe')
        write(source, b'incoming')
        write(dest, b'old')
        worker = self.worker('move', source, choice='replace', expected={dest: destination_fingerprint(dest)})
        worker.run()
        self.assertEqual(worker.issues, [])
        self.assertEqual(worker.result['moved'], 1)
        self.assertEqual(worker.result['retained'], 0)
        self.assertEqual(read(dest), b'incoming')
        self.assertEqual(os.listdir(self.source), [])
        self.assertEqual(os.listdir(self.target), ['app.exe'])

    @unittest.skipUnless(os.name == 'nt', 'Windows replacement and recovery handles')
    def test_bad_replacement_rolls_back_and_keeps_source(self):
        for failure in ('truncate', 'missing', 'equal size', 'cancel'):
            with self.subTest(failure=failure):
                source = os.path.join(self.source, failure + '.exe')
                dest = os.path.join(self.target, failure + '.exe')
                write(source, b'incoming')
                write(dest, b'old')
                worker = self.worker('move', source, choice='replace', expected={dest: destination_fingerprint(dest)})
                commit = worker._commit_new

                def corrupt(temporary, target):
                    result = commit(temporary, target)
                    if failure == 'truncate':
                        write(target, b'in')
                    elif failure == 'missing':
                        os.rename(target, target + '.gone')
                    elif failure == 'equal size':
                        before = os.stat(target)
                        write(target, b'bad data')
                        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
                    else:
                        worker.cancel()
                    return result

                with mock.patch.object(worker, '_commit_new', side_effect=corrupt):
                    worker.run()
                self.assertEqual(read(source), b'incoming')
                self.assertEqual(read(dest), b'old')
                self.assertEqual(worker.result['files'], 0)
                self.assertEqual(worker.result['retained'], 1)
                self.assertEqual(worker.result['bytes'], 0)
                self.assertEqual(worker.cancelled, failure == 'cancel')
                if failure != 'cancel':
                    self.assertEqual(worker.issues[0]['kind'], 'error')
                    self.assertIn('could not be verified', worker.issues[0]['error'])
                if failure == 'equal size':
                    self.assertIn('do not match the source', worker.issues[0]['error'])
                if failure == 'cancel':
                    self.assertFalse(worker.issues)
                    self.assertFalse(any(name.startswith('.waypane-backup-cancel') for name in os.listdir(self.target)))

    def test_new_output_is_checked_before_counting_success(self):
        for event in ('missing', 'truncated', 'swapped'):
            with self.subTest(event=event):
                source = os.path.join(self.source, event)
                write(source, b'12345')
                worker = self.worker('copy', source)
                commit = worker._commit_new
                def change_output(temporary, target):
                    result = commit(temporary, target)
                    if event == 'truncated':
                        write(target, b'12')
                    else:
                        os.rename(target, target + '.gone')
                        if event == 'swapped':
                            write(target, b'12345')
                            original = os.stat(source)
                            os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
                    return result
                with mock.patch.object(worker, '_commit_new', side_effect=change_output):
                    worker.run()
                self.assertEqual(worker.result['files'], 0)
                self.assertEqual(worker.result['failed'], 1)
                self.assertEqual(worker.result['bytes'], 0)
                self.assertEqual(read(source), b'12345')
                self.assertIsNone(worker.ledger.get(os.path.normcase(source)))
                target = os.path.join(self.target, event)
                if event == 'swapped':
                    self.assertEqual(read(target), b'12345')
                elif os.name == 'nt':
                    self.assertFalse(os.path.exists(target))

    def test_short_write_does_not_publish_a_partial_file(self):
        source = os.path.join(self.source, 'partial')
        write(source, b'contents')
        worker = self.worker(source=source)
        write_stream = worker._write_stream
        def short_write(path, reader, out, size):
            with mock.patch.object(out, 'write', return_value=1):
                return write_stream(path, reader, out, size)
        with mock.patch.object(worker, '_write_stream', side_effect=short_write):
            worker.run()
        self.assertEqual(worker.result['failed'], 1)
        self.assertIn('only part', worker.issues[0]['error'])
        self.assertEqual(os.listdir(self.target), [])

    @unittest.skipUnless(os.name == 'nt', 'Windows alternate streams')
    def test_changed_stream_on_move_is_detected_even_with_same_size_and_time(self):
        source = os.path.join(self.source, 'stream.exe')
        write(source, b'contents')
        write(source + ':extra', b'new')
        worker = self.worker('move', source)
        commit = worker._commit_new
        def changed_stream(temporary, target):
            result = commit(temporary, target)
            before = os.stat(target)
            write(target + ':extra', b'bad')
            os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
            return result
        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch.object(worker, '_commit_new', side_effect=changed_stream):
            worker.run()
        self.assertEqual(read(source + ':extra'), b'new')
        self.assertEqual(worker.result['files'], 0)
        self.assertIn('could not be verified', worker.issues[0]['error'])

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

        def lock_source(path, **kwargs):
            if path == bad:
                raise PermissionError('file is in use')
            return LockedFile(path, **kwargs)

        with mock.patch('builtins.open', side_effect=sometimes_locked), \
             mock.patch('resilient_transfer.LockedFile', side_effect=lock_source):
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

        def lock_source(path, **kwargs):
            if path == os.path.join(self.source, 'bad'):
                raise PermissionError('locked')
            return LockedFile(path, **kwargs)

        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch('builtins.open', side_effect=sometimes_locked), \
             mock.patch('resilient_transfer.LockedFile', side_effect=lock_source):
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
             mock.patch('resilient_transfer.os.unlink', side_effect=locked), \
             mock.patch('windows_file_safety.LockedFile.delete', side_effect=PermissionError('in use')):
            worker.run()
        self.assertEqual(read(source), b'keep')
        self.assertEqual(read(os.path.join(self.target, 'one')), b'keep')
        self.assertEqual(worker.issues[0]['kind'], 'cleanup')

    @unittest.skipUnless(os.name == 'nt', 'Windows recovery links')
    def test_recovery_link_inside_moved_folder_is_not_copied_again(self):
        source = os.path.join(self.source, 'one')
        write(source, b'keep')
        worker = self.worker('move')
        real_delete = LockedFile.delete
        def locked_original(lock, *args, **kwargs):
            if lock.path == source:
                raise PermissionError('original is locked')
            return real_delete(lock, *args, **kwargs)
        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch.object(LockedFile, 'delete', locked_original):
            worker.run()
        self.assertEqual([issue['kind'] for issue in worker.issues], ['cleanup'])
        self.assertEqual(os.listdir(os.path.join(self.target, 'source')), ['one'])
        self.assertTrue(any(name.startswith('.waypane-backup-') for name in os.listdir(self.source)))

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
                             expected={destination: destination_fingerprint(destination)})
        with mock.patch.object(worker, '_commit_new', side_effect=OSError('disk full')):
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
        expected = destination_fingerprint(destination)
        write(destination, b'changed by another app')
        worker = self.worker(source=source, pairs=[(source, destination)], choice='replace',
                             expected={destination: expected})
        worker.run()
        self.assertEqual(read(destination), b'changed by another app')
        self.assertEqual(worker.issues[0]['kind'], 'conflict')

    @unittest.skipUnless(os.name == 'nt', 'Windows change-time regression')
    def test_replace_detects_changed_content_even_with_original_mtime(self):
        source = os.path.join(self.source, 'one')
        dest = os.path.join(self.target, 'one')
        write(source, b'new')
        write(dest, b'old')
        old_stat = os.stat(dest)
        expected = destination_fingerprint(dest)
        time.sleep(.02)
        write(dest, b'xyz')
        os.utime(dest, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        worker = self.worker(source=source, pairs=[(source, dest)], choice='replace', expected={dest: expected})
        worker.run()
        self.assertEqual(read(dest), b'xyz')
        self.assertEqual(worker.issues[0]['kind'], 'conflict')

    def test_source_change_during_copy_does_not_delete_original(self):
        source = os.path.join(self.source, 'one')
        write(source, b'original')
        worker = self.worker('move', source)
        real_copystat = __import__('shutil').copystat

        attempted = []
        def modify_after_copy(src, dest):
            real_copystat(src, dest)
            try:
                write(src, b'changed')
                attempted.append('changed')
            except PermissionError:
                attempted.append('blocked')

        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch('resilient_transfer.shutil.copystat', side_effect=modify_after_copy):
            worker.run()
        self.assertEqual(read(os.path.join(self.target, 'one')), b'original')
        if os.name == 'nt':
            self.assertEqual(attempted, ['blocked'])
            self.assertFalse(os.path.exists(source))
        else:
            self.assertEqual(read(source), b'changed')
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

    @unittest.skipUnless(os.name == 'nt', 'NTFS alternate streams require Windows')
    def test_cross_volume_move_preserves_alternate_data_streams(self):
        source = os.path.join(self.source, 'one')
        write(source, b'main')
        try:
            with open(source + ':extra', 'wb') as stream:
                stream.write(b'additional data')
        except OSError as exc:
            self.skipTest(f'The test filesystem does not support alternate streams: {exc}')
        worker = self.worker('move', source)
        with mock.patch('resilient_transfer._rename_no_replace', return_value=False):
            worker.run()
        self.assertFalse(worker.issues, worker.issues)
        self.assertFalse(os.path.exists(source))
        with open(os.path.join(self.target, 'one') + ':extra', 'rb') as stream:
            self.assertEqual(stream.read(), b'additional data')

    @unittest.skipUnless(os.name == 'nt', 'NTFS alternate streams require Windows')
    def test_move_keeps_source_when_alternate_stream_cannot_be_written(self):
        source = os.path.join(self.source, 'one')
        write(source, b'main')
        try:
            with open(source + ':extra', 'wb') as stream:
                stream.write(b'additional data')
        except OSError as exc:
            self.skipTest(f'The test filesystem does not support alternate streams: {exc}')
        worker = self.worker('move', source)
        real_open = open
        def unsupported(path, *args, **kwargs):
            if os.fspath(path).startswith(self.target) and os.fspath(path).endswith(':extra'):
                raise OSError('destination does not support streams')
            return real_open(path, *args, **kwargs)
        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch('builtins.open', side_effect=unsupported):
            worker.run()
        self.assertTrue(os.path.exists(source))
        self.assertFalse(os.path.exists(os.path.join(self.target, 'one')))
        self.assertIn('additional file data', worker.issues[0]['error'])

    def test_move_keeps_original_when_committed_destination_cannot_be_verified(self):
        source = os.path.join(self.source, 'one')
        write(source, b'contents')
        worker = self.worker('move', source)
        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch('resilient_transfer.destination_fingerprint', side_effect=OSError('verification unavailable')):
            worker.run()
        self.assertEqual(read(source), b'contents')
        self.assertEqual(read(os.path.join(self.target, 'one')), b'contents')
        self.assertEqual(worker.issues[0]['kind'], 'error')
        self.assertEqual(worker.result['files'], 0)
        self.assertIn('could not be verified', worker.issues[0]['error'])

    @unittest.skipUnless(os.name == 'nt', 'Windows recovery links')
    def test_move_keeps_original_if_source_volume_cannot_make_recovery_link(self):
        source = os.path.join(self.source, 'one')
        write(source, b'contents')
        worker = self.worker('move', source)
        real_link = os.link
        def link_or_fail(src, dest, *args, **kwargs):
            if src == source:
                raise OSError('source volume does not support hard links')
            return real_link(src, dest, *args, **kwargs)
        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch('resilient_transfer.os.link', side_effect=link_or_fail):
            worker.run()
        self.assertEqual(read(source), b'contents')
        self.assertEqual(read(os.path.join(self.target, 'one')), b'contents')
        self.assertEqual(worker.issues[0]['kind'], 'cleanup')
        self.assertIn('could not be removed safely', worker.issues[0]['error'])

    @unittest.skipUnless(os.name == 'nt', 'Windows sharing protections')
    def test_writer_is_blocked_until_cross_volume_move_finishes(self):
        source = os.path.join(self.source, 'one')
        write(source, b'original')
        worker = self.worker('move', source)
        real_commit = worker._commit_new
        attempts = []
        def try_to_change_during_commit(temporary, dest):
            try:
                with open(source, 'wb') as stream:
                    stream.write(b'newer contents')
                attempts.append('changed')
            except PermissionError:
                attempts.append('blocked')
            return real_commit(temporary, dest)
        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch.object(worker, '_commit_new', side_effect=try_to_change_during_commit):
            worker.run()
        self.assertEqual(attempts, ['blocked'])
        self.assertEqual(read(os.path.join(self.target, 'one')), b'original')
        self.assertFalse(os.path.exists(source))

    @unittest.skipUnless(os.name == 'nt', 'Windows sharing protections')
    def test_new_alternate_stream_before_source_removal_keeps_original(self):
        import msvcrt
        from windows_file_safety import _kernel, _INVALID_HANDLE
        source = os.path.join(self.source, 'one')
        write(source, b'original')
        worker = self.worker('move', source)
        real_delete = LockedFile.delete
        def create_stream_then_delete(lock, *args, **kwargs):
            if lock.path == source:
                handle = _kernel.CreateFileW(source + ':new', 0x40000000, 7, None, 2, 0, None)
                if handle == _INVALID_HANDLE:
                    raise ctypes.WinError(ctypes.get_last_error())
                descriptor = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
                with os.fdopen(descriptor, 'wb') as stream:
                    stream.write(b'new stream')
            return real_delete(lock, *args, **kwargs)
        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch.object(LockedFile, 'delete', create_stream_then_delete):
            worker.run()
        self.assertTrue(os.path.exists(source))
        with open(source + ':new', 'rb') as stream:
            self.assertEqual(stream.read(), b'new stream')
        self.assertEqual(worker.issues[0]['kind'], 'cleanup')

    @unittest.skipUnless(os.name == 'nt', 'Windows sharing protections')
    def test_new_stream_at_final_delete_is_kept_in_recovery_copy(self):
        import msvcrt
        from windows_file_safety import _kernel, _INVALID_HANDLE
        source = os.path.join(self.source, 'one')
        write(source, b'original')
        worker = self.worker('move', source)
        real_set = _kernel.SetFileInformationByHandle
        injected = []
        def change_at_last_moment(handle, info_class, data, size):
            if info_class == 4 and not injected:
                injected.append(True)
                stream_handle = _kernel.CreateFileW(source + ':late', 0x40000000, 7, None, 2, 0, None)
                if stream_handle == _INVALID_HANDLE:
                    raise ctypes.WinError(ctypes.get_last_error())
                descriptor = msvcrt.open_osfhandle(stream_handle, os.O_WRONLY | os.O_BINARY)
                with os.fdopen(descriptor, 'wb') as stream:
                    stream.write(b'late stream')
            return real_set(handle, info_class, data, size)
        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch.object(_kernel, 'SetFileInformationByHandle', side_effect=change_at_last_moment):
            worker.run()
        self.assertTrue(injected)
        self.assertFalse(os.path.exists(source))
        self.assertEqual(read(os.path.join(self.target, 'one')), b'original')
        recovery = worker.issues[0]['destination']
        self.assertTrue(os.path.exists(recovery))
        with open(recovery + ':late', 'rb') as stream:
            self.assertEqual(stream.read(), b'late stream')

    @unittest.skipUnless(os.name == 'nt', 'Windows sharing protections')
    def test_changed_destination_after_move_keeps_source_recovery_copy(self):
        source = os.path.join(self.source, 'one')
        dest = os.path.join(self.target, 'one')
        write(source, b'original')
        worker = self.worker('move', source)
        finish = worker._finish_source_backup
        def change_destination(src, backup, output, original, committed):
            write(output, b'changed by another application')
            finish(src, backup, output, original, committed)
        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch.object(worker, '_finish_source_backup', side_effect=change_destination):
            worker.run()
        self.assertEqual(read(dest), b'changed by another application')
        self.assertEqual(worker.issues[0]['kind'], 'cleanup')
        self.assertEqual(read(worker.issues[0]['destination']), b'original')

    @unittest.skipUnless(os.name == 'nt', 'NTFS alternate streams require Windows')
    def test_destination_stream_change_requires_new_conflict_review(self):
        source = os.path.join(self.source, 'one')
        dest = os.path.join(self.target, 'one')
        write(source, b'incoming')
        write(dest, b'old')
        try:
            with open(dest + ':extra', 'wb') as stream:
                stream.write(b'old stream')
        except OSError as exc:
            self.skipTest(f'The test filesystem does not support alternate streams: {exc}')
        expected = destination_fingerprint(dest)
        with open(dest + ':extra', 'wb') as stream:
            stream.write(b'changed stream')
        worker = self.worker(source=source, pairs=[(source, dest)], choice='replace', expected={dest: expected})
        worker.run()
        self.assertEqual(read(dest), b'old')
        with open(dest + ':extra', 'rb') as stream:
            self.assertEqual(stream.read(), b'changed stream')
        self.assertEqual(worker.issues[0]['kind'], 'conflict')

    @unittest.skipUnless(os.name == 'nt', 'Windows sharing protections')
    def test_locked_destination_is_left_untouched(self):
        from windows_file_safety import _kernel, _open, _READ
        source = os.path.join(self.source, 'one')
        dest = os.path.join(self.target, 'one')
        write(source, b'incoming')
        write(dest, b'old')
        expected = destination_fingerprint(dest)
        handle = _open(dest, _READ, 0)
        try:
            worker = self.worker(source=source, pairs=[(source, dest)], choice='replace', expected={dest: expected})
            worker.run()
        finally:
            _kernel.CloseHandle(handle)
        self.assertEqual(read(dest), b'old')
        self.assertEqual(read(source), b'incoming')
        self.assertTrue(worker.issues)

    @unittest.skipUnless(os.name == 'nt', 'NTFS alternate streams require Windows')
    def test_replacement_can_lock_and_preserve_incoming_streams(self):
        source = os.path.join(self.source, 'one')
        dest = os.path.join(self.target, 'one')
        write(source, b'incoming')
        write(dest, b'old')
        try:
            with open(source + ':extra', 'wb') as stream:
                stream.write(b'incoming stream')
            with open(dest + ':extra', 'wb') as stream:
                stream.write(b'old stream')
        except OSError as exc:
            self.skipTest(f'The test filesystem does not support alternate streams: {exc}')
        worker = self.worker(source=source, pairs=[(source, dest)], choice='replace',
                             expected={dest: destination_fingerprint(dest)})
        worker.run()
        self.assertEqual(worker.issues, [])
        self.assertEqual(read(dest), b'incoming')
        with open(dest + ':extra', 'rb') as stream:
            self.assertEqual(stream.read(), b'incoming stream')

    @unittest.skipUnless(os.name == 'nt', 'Windows handle rename')
    def test_replacement_supports_non_bmp_filenames(self):
        source = os.path.join(self.source, 'report-😀.txt')
        dest = os.path.join(self.target, 'report-😀.txt')
        write(source, b'incoming')
        write(dest, b'old')
        worker = self.worker(source=source, pairs=[(source, dest)], choice='replace',
                             expected={dest: destination_fingerprint(dest)})
        worker.run()
        self.assertEqual(worker.issues, [])
        self.assertEqual(read(dest), b'incoming')

    @unittest.skipUnless(os.name == 'nt', 'Windows sharing protections')
    def test_destination_backup_survives_if_another_file_appears_during_replace(self):
        source = os.path.join(self.source, 'one')
        dest = os.path.join(self.target, 'one')
        write(source, b'incoming')
        write(dest, b'old destination')
        worker = self.worker(source=source, pairs=[(source, dest)], choice='replace',
                             expected={dest: destination_fingerprint(dest)})
        real_commit = worker._commit_new
        def replace_race(temporary, target):
            write(target, b'created by another application')
            return real_commit(temporary, target)
        with mock.patch.object(worker, '_commit_new', side_effect=replace_race):
            worker.run()
        self.assertEqual(read(dest), b'created by another application')
        self.assertEqual(read(source), b'incoming')
        self.assertEqual(worker.issues[0]['kind'], 'cleanup')
        self.assertEqual(read(worker.issues[0]['destination']), b'old destination')

    def test_new_source_item_during_move_is_reported(self):
        write(os.path.join(self.source, 'first'), b'first')
        worker = self.worker('move')
        real_copy = worker._copy_file
        def add_during_copy(*args):
            real_copy(*args)
            write(os.path.join(self.source, 'new'), b'new')
        with mock.patch('resilient_transfer._rename_no_replace', return_value=False), \
             mock.patch.object(worker, '_copy_file', side_effect=add_during_copy):
            worker.run()
        self.assertTrue(os.path.exists(os.path.join(self.source, 'new')))
        self.assertTrue(any('remained or appeared' in item['error'] for item in worker.issues))

    def test_retry_folder_skips_unchanged_copies_from_same_task(self):
        for name in ('one', 'two', 'three'):
            write(os.path.join(self.source, name), name.encode())
        actual_scan = os.scandir
        class InterruptedScan:
            def __init__(self, path):
                self.iterator = actual_scan(path)
                self.count = 0
            def __iter__(self):
                return self
            def __next__(self):
                if self.count:
                    raise PermissionError('scan interrupted')
                self.count += 1
                return next(self.iterator)
            def close(self):
                self.iterator.close()
        def scan(path):
            return InterruptedScan(path) if path == self.source else actual_scan(path)
        ledger = {}
        first = self.worker(ledger=ledger)
        with mock.patch('resilient_transfer.os.scandir', side_effect=scan):
            first.run()
        self.assertEqual(first.files_done, 1)
        issue = first.issues[0]
        retry = self.worker(pairs=[(issue['source'], issue['destination'])], ledger=ledger)
        retry.run()
        self.assertEqual(retry.files_done, 2)
        self.assertEqual(retry.issues, [])

    @unittest.skipUnless(os.name == 'nt', 'Windows change-time regression')
    def test_retry_does_not_skip_changed_source_with_restored_mtime(self):
        source = os.path.join(self.source, 'one')
        write(source, b'old')
        ledger = {}
        first = self.worker(source=source, ledger=ledger)
        first.run()
        old_stat = os.stat(source)
        time.sleep(.02)
        write(source, b'new')
        os.utime(source, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        retry = self.worker(source=source, pairs=[(source, os.path.join(self.target, 'one'))], ledger=ledger)
        retry.run()
        self.assertEqual(read(os.path.join(self.target, 'one')), b'old')
        self.assertEqual(retry.issues[0]['kind'], 'conflict')

    def test_new_folder_preserves_modification_time(self):
        old = 978307200
        write(os.path.join(self.source, 'child'), b'data')
        os.utime(self.source, (old, old))
        worker = self.worker()
        worker.run()
        self.assertEqual(int(os.stat(os.path.join(self.target, 'source')).st_mtime), old)

    def test_file_metadata_warning_does_not_discard_copied_data(self):
        source = os.path.join(self.source, 'file')
        write(source, b'contents')
        worker = self.worker(source=source)
        with mock.patch('resilient_transfer.shutil.copystat', side_effect=OSError('timestamps unavailable')):
            worker.run()
        self.assertEqual(read(os.path.join(self.target, 'file')), b'contents')
        self.assertEqual(worker.issues[0]['kind'], 'metadata')
        self.assertIn('attributes', worker.issues[0]['error'])

    def test_flat_folder_starts_copy_before_scanning_all_entries(self):
        for index in range(100):
            write(os.path.join(self.source, f'{index:03}'))
        actual_scan = os.scandir
        enumerated = []
        closed = []
        class CountedScan:
            def __init__(self, path):
                self.iterator = actual_scan(path)
            def __next__(self):
                entry = next(self.iterator)
                enumerated.append(entry.name)
                return entry
            def close(self):
                self.iterator.close()
                closed.append(True)
        def scan(path):
            return CountedScan(path) if path == self.source else actual_scan(path)
        worker = self.worker()
        real_copy = worker._copy_file
        first = []
        def copy_and_cancel(*args):
            first.append(len(enumerated))
            real_copy(*args)
            worker.cancel()
        with mock.patch('resilient_transfer.os.scandir', side_effect=scan), \
             mock.patch.object(worker, '_copy_file', side_effect=copy_and_cancel):
            worker.run()
        self.assertEqual(first, [1])
        self.assertTrue(closed)
        self.assertTrue(worker.result['cancelled'])

    def test_cloud_reparse_tags_are_not_mistaken_for_junctions(self):
        regular = dict(st_mode=0o100644, st_file_attributes=0x400)
        cloud = SimpleNamespace(**regular, st_reparse_tag=0x9000101A)
        junction = SimpleNamespace(**regular, st_reparse_tag=0xA0000003)
        unknown = SimpleNamespace(**regular, st_reparse_tag=0x12345678)
        self.assertFalse(_is_link(cloud))
        self.assertTrue(_is_link(junction))
        self.assertTrue(_is_link(unknown))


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

    def _window(self):
        settings = SettingsManager(self.root, enable_backup=False)
        settings.setSetting('cache_recursive_scans', False)
        settings.setSetting('check_for_updates_on_startup', False)
        settings.setSetting('default_left_path', self.src)
        settings.setSetting('default_right_path', self.dst)
        settings.setPaneLayout('both')
        window = FileManagerApp(settings)
        self.addCleanup(window.close)
        self.queue = window._transfer_queue
        return window

    @unittest.skipUnless(os.name == 'nt', 'Windows executable replacement')
    def test_f6_replaces_slideshow_in_filtered_panes(self):
        source = os.path.join(self.src, 'SlideShow.exe')
        dest = os.path.join(self.dst, 'SlideShow.exe')
        write(source, b'A' * (21 * 1024 * 1024))
        write(dest, b'B' * int(20.7 * 1024 * 1024))
        write(os.path.join(self.src, 'other.txt'))
        write(os.path.join(self.dst, 'slide_show.py'))
        for path, hour, minute in ((source, 12, 4), (dest, 11, 28)):
            modified = datetime(2026, 12, 18, hour, minute).timestamp()
            os.utime(path, (modified, modified))
        window = self._window()
        window.show()
        window.activateWindow()
        QTest.qWait(60)
        left, right = window._left_panel, window._right_panel
        for pane, folder, path in ((left, self.src, source), (right, self.dst, dest)):
            pane.navigateTo(folder)
            pane.applyFilterState({'filter_text': 'slide'})
            wait_for(lambda: not pane.sourceModel().isLoading())
            pane._reselectPaths([path])
        window._setActivePanel(left)
        left.activeItemView().setFocus()
        QTest.qWait(25)
        prompts = []
        def review(dialog):
            prompts.append(dialog.windowTitle())
            QTimer.singleShot(0, dialog.accept)
            return QDialog.exec_(dialog)
        def replace(dialog):
            prompts.append((dialog._src_labels['size'].text(), dialog._dst_labels['size'].text(),
                            dialog._btn_overwrite.text(), os.path.getsize(dest)))
            QTimer.singleShot(0, dialog._btn_overwrite.click)
            return QDialog.exec_(dialog)
        with mock.patch('file_manager_app.TransferReviewDialog.exec_', review), \
             mock.patch('file_operation_queue.ConflictDialog.exec_', replace), \
             mock.patch.object(QFileDialog, 'getExistingDirectory', return_value=''):
            QTest.keyClick(left.activeItemView(), Qt.Key_F6)
            wait_for(lambda: not self.queue.hasActiveWork())
        self.assertEqual(prompts, ['Review copy', ('21.0 MB  (22,020,096 bytes)',
                                                  '20.7 MB  (21,705,523 bytes)', 'Replace', 21705523)])
        self.assertEqual(self.queue.tasks()[0].status, 'completed')
        self.assertEqual(read(dest), read(source))
        self.assertEqual(os.stat(dest).st_mtime_ns, os.stat(source).st_mtime_ns)
        for pane, path in ((left, source), (right, dest)):
            wait_for(lambda: not pane.sourceModel().isLoading())
            self.assertEqual(pane.getFilterState()['filter_text'], 'slide')
            self.assertEqual(pane.selectedPaths(), [path])
            model = pane.proxyModel()
            row = next(i for i in range(model.rowCount()) if model.index(i, 0).data() == 'SlideShow.exe')
            self.assertEqual(model.index(row, 1).data(), '21.0 MB')
            self.assertIn('12:04', model.index(row, 3).data())

    def test_folder_and_file_policies_are_separate_and_reset_for_next_job(self):
        self._window()
        folders = []
        for folder in ('first', 'second'):
            folders.append(os.path.join(self.src, folder))
            write(os.path.join(self.src, folder, 'item'), b'incoming')
            write(os.path.join(self.dst, folder, 'item'), b'original')
            write(os.path.join(self.dst, folder, 'other'), b'unrelated')
        prompts = []
        def decide(dialog):
            prompts.append((dialog._conflict_kind, dialog._btn_overwrite.text()))
            dialog._chk_apply_all.setChecked(True)
            if len(prompts) == 1:
                dialog._btn_overwrite.click()
            else:
                dialog._btn_keep_both.click()
            return dialog.result()
        with mock.patch('file_operation_queue.ConflictDialog.exec_', decide):
            self.queue.enqueueCopy(folders, self.dst)
            self.queue.enqueueCopy([folders[0]], self.dst)
            wait_for(lambda: not self.queue.hasActiveWork())
        self.assertEqual(prompts, [('folders', 'Merge'), ('files', 'Replace'), ('folders', 'Merge')])
        self.assertEqual(self.queue.issueCount(), 0)
        for folder in ('first', 'second'):
            self.assertEqual(read(os.path.join(self.dst, folder, 'item')), b'original')
            self.assertEqual(read(os.path.join(self.dst, folder, 'item (1)')), b'incoming')
            self.assertEqual(read(os.path.join(self.dst, folder, 'other')), b'unrelated')
        self.assertEqual(read(os.path.join(self.dst, 'first (1)', 'item')), b'incoming')

    def test_keep_both_from_paste_drop_move_and_structure_commands(self):
        window = self._window()
        left, right = window._left_panel, window._right_panel
        left.navigateTo(self.src)
        right.navigateTo(self.dst)
        prompts = []
        def keep_both(dialog):
            prompts.append((dialog._source_path, dialog._dest_path))
            dialog._btn_keep_both.click()
            return dialog.result()
        with mock.patch('file_operation_queue.ConflictDialog.exec_', keep_both), \
             mock.patch.object(window, '_reviewTransfer', return_value=True):
            for route in ('paste', 'drop', 'move', 'structure'):
                with self.subTest(route=route):
                    relative = os.path.join('sub', 'match') if route == 'structure' else route
                    source = os.path.join(self.src, relative)
                    dest = os.path.join(self.dst, relative)
                    write(source, b'incoming')
                    write(dest, b'original')
                    window._setActivePanel(right if route == 'paste' else left)
                    if route == 'paste':
                        with mock.patch.object(window, '_pathsFromOsClipboard', return_value=([source], 'copy')):
                            window._onPaste()
                    elif route == 'drop':
                        window._onDroppedFiles([source], self.dst, False)
                    elif route == 'move':
                        with mock.patch.object(left, 'selectedPaths', return_value=[source]):
                            window._onMoveToOther()
                    else:
                        specs = [{'full_path': source, 'relative_path': relative}]
                        with mock.patch.object(left, 'selectedTransferSpecs', return_value=(specs, '')):
                            window._onSpecialCopyKeepStructure()
                    wait_for(lambda: not self.queue.hasActiveWork())
                    self.assertEqual(prompts.pop(), (source, dest))
                    self.assertEqual(read(dest), b'original')
                    self.assertEqual(read(dest + ' (1)'), b'incoming')
                    self.assertEqual(os.path.exists(source), route in ('paste', 'structure'))
        self.assertEqual(self.queue.issueCount(), 0)

    def test_change_while_deciding_invalidates_replace(self):
        window = self._window()
        source = os.path.join(self.src, 'clash')
        dest = os.path.join(self.dst, 'clash')
        write(source, b'incoming')
        write(dest, b'old')
        def replace(dialog):
            write(dest, b'updated by another application')
            dialog._btn_overwrite.click()
            return dialog.result()
        with mock.patch('file_operation_queue.ConflictDialog.exec_', replace):
            self.queue.enqueueMove([source], self.dst)
            wait_for(lambda: not self.queue.hasActiveWork())
        task = self.queue.tasks()[0]
        self.assertEqual(read(dest), b'updated by another application')
        self.assertEqual(read(source), b'incoming')
        self.assertEqual(task.issues[0]['kind'], 'conflict')
        self.assertTrue(window._transfers_details._issue_dialogs[task.id].isVisible())

    def test_skip_move_in_merged_folder_preserves_source_without_extra_issue(self):
        self._window()
        folder = os.path.join(self.src, 'folder')
        source = os.path.join(folder, 'clash')
        dest = os.path.join(self.dst, 'folder', 'clash')
        write(source, b'incoming')
        write(os.path.join(folder, 'good'), b'other')
        write(dest, b'old')
        on_success = mock.Mock()
        def decide(dialog):
            button = dialog._btn_overwrite if dialog._conflict_kind == 'folders' else dialog._btn_skip
            button.click()
            return dialog.result()
        with mock.patch('file_operation_queue.ConflictDialog.exec_', decide):
            self.queue.enqueueMove([folder], self.dst, on_success=on_success)
            wait_for(lambda: not self.queue.hasActiveWork())
        task = self.queue.tasks()[0]
        self.assertEqual(task.status, STATUS_PARTIAL)
        self.assertEqual(task.transfer_result['skipped'], 1)
        self.assertEqual(task.transfer_result['moved'], 1)
        self.assertFalse(task.issues)
        on_success.assert_not_called()
        self.assertEqual(read(source), b'incoming')
        self.assertEqual(read(dest), b'old')
        self.assertEqual(read(os.path.join(self.dst, 'folder', 'good')), b'other')

    def test_cancel_while_prompting_wakes_worker_and_releases_queue(self):
        self._window()
        source = os.path.join(self.src, 'clash')
        dest = os.path.join(self.dst, 'clash')
        write(source, b'new')
        write(dest, b'old')
        following = os.path.join(self.src, 'following')
        write(following)
        def cancel(dialog):
            QTimer.singleShot(0, self.queue.cancelActive)
            return QDialog.exec_(dialog)
        with mock.patch('file_operation_queue.ConflictDialog.exec_', cancel):
            self.queue.enqueueMove([source], self.dst)
            self.queue.enqueueCopy([following], self.dst)
            wait_for(lambda: not self.queue.hasActiveWork())
        first, second = self.queue.tasks()
        self.assertEqual(first.status, STATUS_CANCELLED)
        self.assertFalse(first.waiting_for_decision)
        self.assertEqual(second.status, 'completed')
        self.assertEqual(read(source), b'new')
        self.assertEqual(read(dest), b'old')

    def test_failure_shows_paths_explanation_and_ready_retry(self):
        window = self._window()
        source = os.path.join(self.src, 'data.bin')
        dest = os.path.join(self.dst, 'data.bin')
        write(source)
        with mock.patch.object(ResilientTransferWorker, '_commit_new', side_effect=OSError('disk full')):
            self.queue.enqueueCopy([source], self.dst)
            wait_for(lambda: not self.queue.hasActiveWork())
        task = self.queue.tasks()[0]
        self.assertEqual(task.status, 'failed')
        self.assertNotIn('Completed', task.message)
        self.assertFalse(os.path.exists(dest))
        dialog = window._transfers_details._issue_dialogs[task.id]
        self.assertTrue(dialog.isVisible())
        detail = dialog._detail.toPlainText()
        for text in (source, dest, 'The drive is full.'):
            self.assertIn(text, detail)
        self.assertTrue(dialog._action_buttons['retry'].isEnabled())
        dialog._action_buttons['retry'].click()
        wait_for(lambda: not self.queue.hasActiveWork())
        self.assertEqual(self.queue.issueCount(), 0)
        self.assertEqual(read(dest), read(source))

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

    def test_queued_folder_retry_reuses_successful_copy_ledger(self):
        source = os.path.join(self.src, 'folder')
        for name in ('one', 'two', 'three'):
            write(os.path.join(source, name), name.encode())
        actual_scan = os.scandir
        class InterruptedScan:
            def __init__(self, path):
                self.iterator = actual_scan(path)
                self.count = 0
            def __next__(self):
                if self.count:
                    raise PermissionError('scan interrupted')
                self.count += 1
                return next(self.iterator)
            def close(self):
                self.iterator.close()
        def scan(path):
            return InterruptedScan(path) if path == source else actual_scan(path)
        with mock.patch('resilient_transfer.os.scandir', side_effect=scan):
            self.queue.enqueueCopy([source], self.dst)
            wait_for(lambda: not self.queue.hasActiveWork())
        task = self.queue.tasks()[0]
        self.assertEqual(task.transfer_result['files'], 1)
        self.queue.reviewIssues(task.id, task.issues[:], 'retry')
        wait_for(lambda: not self.queue.hasActiveWork())
        self.assertEqual(self.queue.issueCount(), 0)
        self.assertEqual(sorted(os.listdir(os.path.join(self.dst, 'folder'))), ['one', 'three', 'two'])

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

    def test_main_window_asks_before_continuing_to_next_job(self):
        first = os.path.join(self.src, 'clash')
        second = os.path.join(self.src, 'next')
        write(first, b'new')
        write(second, b'next')
        write(os.path.join(self.dst, 'clash'), b'old')
        settings = SettingsManager(self.root, enable_backup=False)
        settings.setSetting('cache_recursive_scans', False)
        window = FileManagerApp(settings)
        self.addCleanup(window.close)
        prompts = []
        def skip(dialog):
            prompts.append(dialog._source_path)
            self.assertTrue(window._transfer_queue.activeTask().waiting_for_decision)
            self.assertFalse(os.path.exists(os.path.join(self.dst, 'next')))
            dialog._btn_skip.click()
            return dialog.result()
        with mock.patch('file_operation_queue.ConflictDialog.exec_', skip):
            window._transfer_queue.enqueueCopy([first], self.dst)
            window._transfer_queue.enqueueCopy([second], self.dst)
            wait_for(lambda: not window._transfer_queue.hasActiveWork())
        self.assertEqual(prompts, [first])
        self.assertEqual(read(os.path.join(self.dst, 'clash')), b'old')
        self.assertEqual(read(os.path.join(self.dst, 'next')), b'next')
        self.assertEqual(window._transfer_queue.issueCount(), 0)
        self.assertEqual(window._transfer_queue.tasks()[0].status, 'skipped')
        self.assertTrue(window._transfers_bar.isHidden())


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

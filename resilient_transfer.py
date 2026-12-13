"""Unattended copy and move worker.

Each file is committed independently. Issues are returned to the queue for
review instead of blocking the worker while other files are waiting.
"""
import ctypes
from contextlib import ExitStack
import errno
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import time

from PyQt5.QtCore import QThread, pyqtSignal

from size_format import formatFileSize
from transfer_file_safety import DestinationChanged, DestinationSnapshot, RecoveryRequired, replace_with_backup
from transfer_ledger import TransferLedger, digest
from windows_file_safety import LockedFile, change_token, handle_change_token, open_stream, stream_names, unique_backup


class Cancelled(Exception):
    pass


def path_signature(path):
    """Identity and content metadata, or None when a path no longer exists."""
    try:
        item = os.lstat(path)
        return (item.st_dev, item.st_ino, item.st_mode, item.st_size, item.st_mtime_ns)
    except FileNotFoundError:
        return None


def source_fingerprint(path):
    """Metadata used to recognize a completed copy during a later retry."""
    signature = path_signature(path)
    if signature is None:
        return None
    streams = []
    for name in sorted(stream_names(path)):
        info = os.stat(path + name)
        streams.append((name, info.st_size, info.st_mtime_ns))
    return signature, tuple(streams)


def destination_fingerprint(path):
    """Include named streams in the reviewed identity of a regular file."""
    signature = path_signature(path)
    if signature is None:
        return None
    if stat.S_ISREG(signature[2]):
        return DestinationSnapshot(source_fingerprint(path), change_token(path))
    return DestinationSnapshot(signature, None)


def _is_link(item):
    if stat.S_ISLNK(item.st_mode):
        return True
    if not getattr(item, 'st_file_attributes', 0) & 0x400:
        return False
    tag = getattr(item, 'st_reparse_tag', 0)
    # Cloud placeholders are not name-surrogate links. Other unknown reparse
    # types remain blocked until their behavior can be verified.
    if tag == 0x80000015 or tag & 0xFFFF0FFF == 0x9000001A:
        return False
    return True


def _rename_no_replace(source, dest):
    """Rename without replacing another process's destination.

    Return False when this platform cannot promise no-replace semantics.
    Other errors are raised so the caller can choose the right fallback.
    """
    if os.name == 'nt':
        os.rename(source, dest)  # Windows rename fails if dest exists.
        return True
    if sys.platform.startswith('linux'):
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, 'renameat2', None)
        if renameat2 is None:
            return False
        result = renameat2(-100, os.fsencode(source), -100, os.fsencode(dest), 1)
        if result == 0:
            return True
        code = ctypes.get_errno()
        if code in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            return False
        raise OSError(code, os.strerror(code), dest)
    return False


def _relation(source, dest):
    """Check resolved paths so aliases cannot put a folder inside itself."""
    src = os.path.normcase(os.path.realpath(os.path.abspath(source)))
    dst = os.path.normcase(os.path.realpath(os.path.abspath(dest)))
    if src == dst:
        return 'same'
    try:
        if os.path.isdir(source) and os.path.commonpath((src, dst)) == src:
            return 'inside'
    except ValueError:
        pass
    return None


def _numbered_path(path):
    base, extension = os.path.splitext(path)
    number = 1
    candidate = path
    while os.path.lexists(candidate):
        candidate = f'{base} ({number}){extension}'
        number += 1
    return candidate


class ResilientTransferWorker(QThread):
    progressChanged = pyqtSignal(int, str, str)
    operationFinished = pyqtSignal(bool, str)
    errorOccurred = pyqtSignal(str, str)

    def __init__(self, operation, sources, destination, parent=None, *,
                 relative_paths=None, pairs=None, choice=None, expected=None, cleanup_roots=None,
                 ledger=None):
        super().__init__(parent)
        self.operation = operation
        self.sources = list(sources)
        self.destination = destination
        self.relative_paths = relative_paths
        self.pairs = list(pairs) if pairs is not None else None
        self.choice = choice
        self.expected = expected or {}
        self.cleanup_roots = cleanup_roots or {}
        self.ledger = ledger if ledger is not None else TransferLedger()
        self.cancelled = False
        self.result = None
        self.issues = []
        self._issue_paths = set()
        self._issue_parents = set()
        self._recovery_paths = set()
        self.error_count = 0
        self.conflict_count = 0
        self.warning_count = 0
        self.completed_pairs = []
        self.files_done = 0
        self.folders_renamed = 0
        self.bytes_done = 0
        self.bytes_written = 0
        self.current_bytes = 0
        self.current_total = 0
        self.single_file = False
        self.started = 0
        self.last_update = 0

    def cancel(self):
        self.cancelled = True

    def _check(self):
        if self.cancelled:
            raise Cancelled()

    def _issue(self, kind, source, dest, message):
        issue = dict(kind=kind, source=source, destination=dest, error=str(message))
        if kind == 'conflict':
            try:
                issue['destination_signature'] = destination_fingerprint(dest)
            except OSError:
                issue['destination_signature'] = None
        self.issues.append(issue)
        path = os.path.normcase(os.path.normpath(source)) if source else ''
        if path:
            self._issue_paths.add(path)
            parent = os.path.dirname(path)
            while parent and parent not in self._issue_parents:
                self._issue_parents.add(parent)
                next_parent = os.path.dirname(parent)
                if next_parent == parent:
                    break
                parent = next_parent
        if kind == 'conflict':
            self.conflict_count += 1
        elif kind in ('metadata', 'cleanup'):
            self.warning_count += 1
        else:
            self.error_count += 1
        self._progress(source)

    def _progress(self, source='', force=False):
        now = time.monotonic()
        if not force and now - self.last_update < .1:
            return
        self.last_update = now
        elapsed = max(now - self.started, .001)
        parts = [f'{self.files_done:,} files', f'{formatFileSize(self.bytes_done)} completed',
                 f'{formatFileSize(int(self.bytes_written / elapsed))}/s',
                 f'{self.error_count:,} errors', f'{self.conflict_count:,} conflicts',
                 f'{self.warning_count:,} warnings']
        if self.folders_renamed:
            parts.append(f'{self.folders_renamed:,} folders moved')
        if self.current_total:
            parts.append(f'current file {formatFileSize(self.current_bytes)} / {formatFileSize(self.current_total)}')
        percent = -1
        if self.single_file and self.current_total:
            percent = min(100, self.current_bytes * 100 // self.current_total)
        self.progressChanged.emit(percent, source, ' · '.join(parts))

    def _pairs(self):
        if self.pairs is not None:
            yield from self.pairs
            return
        for index, source in enumerate(self.sources):
            relative = self.relative_paths[index] if self.relative_paths else os.path.basename(os.path.normpath(source))
            parts = relative.replace('\\', '/').split('/')
            if os.path.isabs(relative) or '..' in parts or not relative or os.path.splitdrive(relative)[0]:
                self._issue('error', source, self.destination, 'Invalid destination path')
                continue
            yield source, os.path.join(self.destination, relative)

    def run(self):
        self.started = time.monotonic()
        self._progress('Preparing…', True)
        try:
            for source, dest in self._pairs():
                self._check()
                try:
                    relation = _relation(source, dest)
                    self.single_file = len(self.sources) == 1 and os.path.isfile(source)
                except (OSError, ValueError) as exc:
                    self._issue('error', source, dest, exc)
                    self.completed_pairs.append((source, dest))
                    continue
                if relation == 'inside':
                    self._issue('error', source, dest, 'Cannot copy or move a folder into itself.')
                    self.completed_pairs.append((source, dest))
                    continue
                if relation == 'same':
                    if self.operation == 'move':
                        self.completed_pairs.append((source, dest))
                        continue
                    dest = _numbered_path(dest)
                self._transfer_tree(source, dest)
                if self.operation == 'move' and source in self.cleanup_roots:
                    self._prune_source_parents(source, self.cleanup_roots[source], dest)
                self.completed_pairs.append((source, dest))
        except Cancelled:
            self.cancelled = True
        except Exception as exc:
            # Do not lose the report if an unexpected error reaches the worker.
            self._issue('error', source if 'source' in locals() else '',
                        dest if 'dest' in locals() else self.destination, exc)
        self.current_total = 0
        self._progress('', True)
        self.result = dict(issues=self.issues, files=self.files_done,
                           folders=self.folders_renamed, bytes=self.bytes_done,
                           cancelled=self.cancelled)
        status = 'Cancelled' if self.cancelled else ('Completed with issues' if self.issues else 'Completed')
        message = (f'{status} · {self.files_done:,} files · '
                   f'{self.error_count:,} errors · {self.conflict_count:,} conflicts · '
                   f'{self.warning_count:,} warnings')
        if self.folders_renamed:
            message += f' · {self.folders_renamed:,} folders moved'
        self.operationFinished.emit(not self.cancelled and not self.issues, message)

    def _prune_source_parents(self, source, root, dest):
        parent = os.path.dirname(os.path.normpath(source))
        boundary = os.path.normcase(os.path.normpath(root))
        while parent:
            key = os.path.normcase(os.path.normpath(parent))
            try:
                if os.path.commonpath((key, boundary)) != boundary:
                    break
                os.rmdir(parent)
            except ValueError:
                break
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                    self._issue('cleanup', parent, dest, f'Could not remove original folder: {exc}')
                break
            if key == boundary:
                break
            parent = os.path.dirname(parent)

    def _transfer_tree(self, source, dest):
        # Process entries as they are enumerated, keeping only one iterator per
        # active directory instead of collecting a potentially huge folder.
        stack = [('visit', source, dest)]
        unreadable = set()
        open_iterators = set()
        try:
            while stack:
                self._check()
                item = stack.pop()
                action, src, dst = item[:3]
                if action == 'iterate':
                    iterator = item[3]
                    try:
                        entry = next(iterator)
                    except StopIteration:
                        iterator.close()
                        open_iterators.discard(iterator)
                    except OSError as exc:
                        iterator.close()
                        open_iterators.discard(iterator)
                        unreadable.add(src)
                        self._issue('error', src, dst, exc)
                    else:
                        stack.append(item)
                        key = os.path.normcase(os.path.normpath(entry.path))
                        if key not in self._recovery_paths:
                            stack.append(('visit', entry.path, os.path.join(dst, entry.name)))
                    continue
                if action == 'finish':
                    created, initial = item[3:]
                    if created:
                        try:
                            os.utime(dst, ns=(initial.st_atime_ns, initial.st_mtime_ns))
                            os.chmod(dst, stat.S_IMODE(initial.st_mode))
                        except OSError as exc:
                            self._issue('metadata', src, dst, f'Folder contents were processed, but some attributes could not be preserved: {exc}')
                    if self.operation == 'move' and src not in unreadable:
                        try:
                            os.rmdir(src)
                        except OSError as exc:
                            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                                self._report_remaining(src, dst)
                            elif exc.errno != errno.ENOENT:
                                self._issue('cleanup', src, dst, f'Could not remove original folder: {exc}')
                    continue
                try:
                    info = os.lstat(src)
                    if _is_link(info):
                        self._issue('error', src, dst, 'Link or junction was left for manual transfer.')
                        continue
                    is_dir = stat.S_ISDIR(info.st_mode)
                    if not is_dir and not stat.S_ISREG(info.st_mode):
                        self._issue('error', src, dst, 'Unsupported file type.')
                        continue
                    try:
                        dest_info = os.lstat(dst)
                    except FileNotFoundError:
                        dest_info = None
                    previous = self.ledger.get(os.path.normcase(os.path.normpath(src)))
                    if previous and dest_info and not is_dir:
                        old_dest, old_source, old_output = previous
                        try:
                            unchanged = (old_dest == digest(os.path.normcase(os.path.normpath(dst)))
                                         and digest((source_fingerprint(src), change_token(src))) == old_source
                                         and digest(destination_fingerprint(dst)) == old_output)
                        except OSError:
                            unchanged = False
                        if unchanged:
                            continue
                    if self.choice == 'replace' and dst in self.expected:
                        if self.expected[dst] != destination_fingerprint(dst):
                            self._issue('conflict', src, dst, 'Destination changed after you reviewed it.')
                            continue
                    merge = bool(is_dir and dest_info and stat.S_ISDIR(dest_info.st_mode) and not _is_link(dest_info))
                    replacing = False
                    if dest_info and not merge:
                        if self.choice == 'keep_both':
                            dst = _numbered_path(dst)
                            dest_info = None
                        elif self.choice == 'replace' and not is_dir and stat.S_ISREG(dest_info.st_mode) and not _is_link(dest_info):
                            if self.expected.get(dst) != destination_fingerprint(dst):
                                self._issue('conflict', src, dst, 'Destination changed after you reviewed it.')
                                continue
                            replacing = True
                        else:
                            self._issue('conflict', src, dst, 'An item already exists at the destination.')
                            continue
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    if self.operation == 'move' and dest_info is None:
                        try:
                            if _rename_no_replace(src, dst):
                                if is_dir:
                                    self.folders_renamed += 1
                                else:
                                    self.files_done += 1
                                self._progress(src)
                                continue
                        except FileExistsError:
                            self._issue('conflict', src, dst, 'An item appeared at the destination.')
                            continue
                        except OSError as exc:
                            if not is_dir and exc.errno != errno.EXDEV and getattr(exc, 'winerror', None) != 17:
                                raise
                            # A locked child may prevent a whole-folder rename.
                    if is_dir:
                        created = dest_info is None
                        if dest_info is None:
                            os.mkdir(dst)
                        if not self._copy_directory_streams(src, dst):
                            unreadable.add(src)
                        stack.append(('finish', src, dst, created, info))
                        try:
                            iterator = os.scandir(src)
                            open_iterators.add(iterator)
                            stack.append(('iterate', src, dst, iterator))
                        except OSError as exc:
                            unreadable.add(src)
                            self._issue('error', src, dst, exc)
                    else:
                        self._copy_file(src, dst, info, replacing)
                except Cancelled:
                    raise
                except (OSError, ValueError, NotImplementedError) as exc:
                    self._issue('error', src, dst, exc)
        finally:
            for iterator in open_iterators:
                iterator.close()

    def _report_remaining(self, source, dest):
        try:
            with os.scandir(source) as entries:
                for entry in entries:
                    path = os.path.normcase(os.path.normpath(entry.path))
                    if path in self._recovery_paths:
                        continue
                    if path not in self._issue_paths and path not in self._issue_parents:
                        self._issue('error', entry.path, os.path.join(dest, entry.name),
                                    'This source item remained or appeared during the move and was not transferred.')
        except OSError as exc:
            self._issue('cleanup', source, dest, f'The original folder still contains items that could not be checked: {exc}')

    def _copy_directory_streams(self, source, dest):
        try:
            names = stream_names(source)
            for suffix in names:
                self._check()
                with open_stream(source + suffix) as incoming, open(dest + suffix, 'xb') as out:
                    while True:
                        self._check()
                        block = incoming.read(1024 * 1024)
                        if not block:
                            break
                        out.write(block)
            if names and self.operation == 'move':
                self._issue('cleanup', source, dest,
                            'The original folder was kept because its additional data could not be locked safely.')
                return False
            return True
        except OSError as exc:
            self._issue('metadata', source, dest, f'Could not preserve folder additional data: {exc}')
            return False

    def _copy_file(self, source, dest, before, replacing):
        fd, temporary = tempfile.mkstemp(prefix='.waypane-', dir=os.path.dirname(dest))
        written = 0
        source_backup = None
        source_marked_for_removal = False
        committed_destination = None
        try:
            self.current_total = before.st_size
            self.current_bytes = 0
            with ExitStack() as stack:
                if os.name == 'nt':
                    lock = stack.enter_context(LockedFile(source, delete=self.operation == 'move'))
                    incoming = stack.enter_context(lock.reader())
                else:
                    lock = None
                    incoming = stack.enter_context(open(source, 'rb'))
                out = stack.enter_context(os.fdopen(fd, 'wb'))
                fd = None
                opened = os.fstat(incoming.fileno())
                original = (before.st_dev, before.st_ino, before.st_mode, before.st_size, before.st_mtime_ns)
                if (opened.st_dev, opened.st_ino, opened.st_mode, opened.st_size, opened.st_mtime_ns) != original:
                    raise OSError('Source changed before copying began.')
                original_fingerprint = source_fingerprint(source)
                source_change = (lambda: handle_change_token(lock.handle, source)) if lock else (lambda: change_token(source))
                original_change = source_change()
                stream_readers = []
                self.current_total += sum(size for _suffix, size, _mtime in original_fingerprint[1])
                for suffix, _size, _mtime in original_fingerprint[1]:
                    stream_readers.append((suffix, stack.enter_context(open_stream(source + suffix))))
                while True:
                    self._check()
                    block = incoming.read(1024 * 1024)
                    if not block:
                        break
                    out.write(block)
                    written += len(block)
                    self.bytes_written += len(block)
                    self.current_bytes = written
                    self._progress(source)
                out.close()
                for suffix, reader in stream_readers:
                    try:
                        with open(temporary + suffix, 'wb') as stream_out:
                            while True:
                                self._check()
                                block = reader.read(1024 * 1024)
                                if not block:
                                    break
                                stream_out.write(block)
                                written += len(block)
                                self.bytes_written += len(block)
                                self.current_bytes = written
                                self._progress(source)
                    except OSError as exc:
                        raise OSError(f'Could not preserve additional file data ({suffix}). The original was kept. {exc}') from exc
                if source_fingerprint(source) != original_fingerprint or source_change() != original_change:
                    raise OSError('Source changed while it was being copied. The original was kept.')
                metadata_error = None
                try:
                    shutil.copystat(source, temporary)
                except OSError as exc:
                    metadata_error = str(exc)
                self._check()
                if replacing:
                    try:
                        backup = replace_with_backup(temporary, dest, self.expected.get(dest), destination_fingerprint, self._commit_new)
                    except DestinationChanged as exc:
                        self._issue('conflict', source, dest, exc)
                        return
                    except RecoveryRequired as exc:
                        self._issue('cleanup', source, exc.backup, exc)
                        return
                    if backup:
                        self._issue('cleanup', source, backup, 'The previous destination was kept as a backup because it changed or could not be removed safely.')
                elif not self._commit_new(temporary, dest):
                    self._issue('conflict', source, dest, 'An item appeared at the destination.')
                    return
                self.files_done += 1
                self.bytes_done += written
                try:
                    committed_destination = destination_fingerprint(dest)
                except OSError as exc:
                    detail = 'Data was written, but the destination could not be verified.'
                    if self.operation == 'move':
                        detail += ' The original was kept.'
                    self._issue('cleanup' if self.operation == 'move' else 'metadata', source, dest,
                                f'{detail} {exc}')
                    return
                if metadata_error:
                    self._issue('metadata', source, dest, f'File data copied, but some attributes could not be preserved: {metadata_error}')
                if self.operation == 'copy':
                    try:
                        self.ledger[os.path.normcase(os.path.normpath(source))] = (
                            digest(os.path.normcase(os.path.normpath(dest))), digest((original_fingerprint, original_change)),
                            digest(committed_destination))
                    except (OSError, sqlite3.Error) as exc:
                        self._issue('metadata', source, dest,
                                    f'File copied, but some retry history could not be saved: {exc}')
                if self.operation == 'move':
                    try:
                        if source_fingerprint(source) != original_fingerprint:
                            self._issue('cleanup', source, dest, 'Copied, but the original changed and was kept.')
                        elif lock is None:
                            self._issue('cleanup', source, dest, 'Copied, but the original was kept because safe removal is unavailable.')
                        else:
                            # Keep another link until after deletion and a final
                            # locked check of every stream. A late stream writer
                            # cannot make the only original disappear unnoticed.
                            source_backup = unique_backup(source)
                            os.link(source, source_backup)
                            self._recovery_paths.add(os.path.normcase(os.path.normpath(source_backup)))
                            if source_fingerprint(source_backup) != original_fingerprint:
                                raise OSError('The original changed before it could be safely moved.')
                            lock.delete(validate=lambda: source_fingerprint(source) == original_fingerprint)
                            source_marked_for_removal = True
                    except (OSError, ValueError, NotImplementedError) as exc:
                        where = source_backup if source_backup and os.path.lexists(source_backup) else dest
                        self._issue('cleanup', source, where,
                                    f'Copied to {dest}, but the original could not be removed safely: {exc}')
            if source_backup and source_marked_for_removal:
                self._finish_source_backup(source, source_backup, dest, original_fingerprint, committed_destination)
        finally:
            if fd is not None:
                os.close(fd)
            self.current_total = 0
            self.current_bytes = 0
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            except OSError as exc:
                self._issue('cleanup', source, temporary, f'Could not remove temporary file: {exc}')

    def _finish_source_backup(self, source, backup, dest, original, committed):
        """Remove the recovery link only after both copies are locked and checked."""
        try:
            if os.path.lexists(source):
                raise OSError('An item remains or appeared at the original path.')
            with ExitStack() as stack:
                backup_lock = stack.enter_context(LockedFile(backup, delete=True, read=False))
                stack.enter_context(LockedFile(dest, read=False))
                for path in (backup, dest):
                    for suffix in stream_names(path):
                        stack.enter_context(open_stream(path + suffix))
                if source_fingerprint(backup) != original or destination_fingerprint(dest) != committed:
                    raise OSError('The source or destination changed after copying.')
                backup_lock.delete(validate=lambda: source_fingerprint(backup) == original
                                   and destination_fingerprint(dest) == committed)
        except (OSError, ValueError, NotImplementedError) as exc:
            self._issue('cleanup', source, backup,
                        f'Copied to {dest}. A recovery copy was kept at {backup}: {exc}')

    @staticmethod
    def _commit_new(temporary, dest):
        try:
            if _rename_no_replace(temporary, dest):
                return True
        except FileExistsError:
            return False
        try:
            os.link(temporary, dest)
            return True
        except FileExistsError:
            return False
        except OSError as exc:
            raise OSError(f'Cannot safely publish this file without risking an existing destination: {exc}') from exc

"""Per-file transfers with optional interactive conflict resolution."""
import ctypes
from contextlib import ExitStack
import errno
import hashlib
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time

from PyQt5.QtCore import QThread, pyqtSignal

from size_format import formatFileSize
from transfer_file_safety import (
    DestinationChanged, DestinationSnapshot, RecoveryRequired, VerificationFailed,
    replace_with_backup, set_aside_unverified,
)
from transfer_ledger import TransferLedger, digest
from windows_file_safety import LockedFile, change_token, handle_change_token, open_stream, stream_names, unique_backup


class Cancelled(Exception):
    def __str__(self):
        return 'Transfer cancelled.'


def _stat_signature(item):
    mode = item.st_mode
    if os.name == 'nt' and stat.S_ISREG(mode):
        # Windows lstat infers these bits from the extension. An open
        # descriptor and a recovery link can have different or no extensions.
        mode &= ~(stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return item.st_dev, item.st_ino, mode, item.st_size, item.st_mtime_ns


def path_signature(path):
    """Identity and content metadata, or None when a path no longer exists."""
    try:
        return _stat_signature(os.lstat(path))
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
        identity = source_fingerprint(path)
        if not identity or identity[0] != signature:
            raise DestinationChanged('The destination changed while it was being checked.')
        return DestinationSnapshot(identity, change_token(path))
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


def transfer_counts(result):
    parts = [f"{result['copied']:,} copied", f"{result['moved']:,} moved"]
    for key, label in (('folders', 'folder{s} moved'), ('created', 'folder{s} created'),
                       ('skipped', 'skipped'), ('failed', 'failed'), ('retained', 'original{s} kept')):
        count = result[key]
        if count:
            parts.append(f"{count:,} {label.format(s='' if count == 1 else 's')}")
    return ' · '.join(parts)


class ResilientTransferWorker(QThread):
    progressChanged = pyqtSignal(int, str, str)
    operationFinished = pyqtSignal(bool, str)
    errorOccurred = pyqtSignal(str, str)
    conflictDetected = pyqtSignal(str, str, str)

    def __init__(self, operation, sources, destination, parent=None, *,
                 relative_paths=None, pairs=None, choice=None, expected=None, cleanup_roots=None,
                 ledger=None, interactive=False):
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
        self.interactive = interactive
        self._condition = threading.Condition()
        self._response = None
        self._policies = {}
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
        self.files_moved = 0
        self.skipped = 0
        self.retained = 0
        self.folders_created = 0
        self.folders_renamed = 0
        self.bytes_done = 0
        self.bytes_written = 0
        self.current_bytes = 0
        self.current_total = 0
        self.check_contents = False
        self.verifying = False
        self.single_file = False
        self.started = 0
        self.last_update = 0

    def cancel(self):
        with self._condition:
            self.cancelled = True
            self._condition.notify_all()

    def setConflictResponse(self, choice, apply_to_all=False):
        with self._condition:
            self._response = choice, apply_to_all
            self._condition.notify_all()

    def _ask_conflict(self, source, dest, kind):
        if kind in self._policies:
            return self._policies[kind]
        with self._condition:
            self._check()
            self._response = None
            self.conflictDetected.emit(source, dest, kind)
            self._condition.wait_for(lambda: self.cancelled or self._response is not None)
            self._check()
            choice, remember = self._response
        if choice in (None, 'cancel'):
            raise Cancelled()
        if remember:
            self._policies[kind] = choice
        return choice

    def _check(self):
        if self.cancelled:
            raise Cancelled()

    def _record_remaining(self, source):
        """Do not re-report a skipped or failed child as a new move source."""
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

    def _skip(self, source):
        self.skipped += 1
        self._record_remaining(source)
        self._progress(source)

    def _issue(self, kind, source, dest, message):
        issue = dict(kind=kind, source=source, destination=dest, error=str(message))
        if kind == 'conflict':
            try:
                issue['destination_signature'] = destination_fingerprint(dest)
            except OSError:
                issue['destination_signature'] = None
        self.issues.append(issue)
        self._record_remaining(source)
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
        if self.skipped:
            parts.append(f'{self.skipped:,} skipped')
        if self.verifying:
            parts.insert(0, 'Verifying')
        if self.current_total:
            parts.append(f'current file {formatFileSize(self.current_bytes)} / {formatFileSize(self.current_total)}')
        percent = -1
        if self.single_file and self.current_total:
            total = self.current_total * (2 if self.check_contents else 1)
            done = self.current_bytes + (self.current_total if self.verifying else 0)
            percent = min(99, done * 100 // total)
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
                        self._skip(source)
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
                           copied=self.files_done - self.files_moved, moved=self.files_moved,
                           folders=self.folders_renamed, created=self.folders_created,
                           skipped=self.skipped, retained=self.retained, failed=self.error_count,
                           bytes=self.bytes_done, cancelled=self.cancelled)
        done = self.files_done or self.folders_renamed
        if self.cancelled:
            status = 'Cancelled'
        elif self.issues:
            status = 'Partial transfer' if done else 'Transfer failed'
        elif self.skipped:
            status = 'Partial transfer' if done or self.folders_created else 'Skipped'
        else:
            status = 'Completed'
        message = f'{status} · {transfer_counts(self.result)}'
        if self.conflict_count:
            message += f' · {self.conflict_count:,} conflicts'
        if self.warning_count:
            message += f' · {self.warning_count:,} warnings'
        self.operationFinished.emit(not (self.cancelled or self.issues or self.skipped), message)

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

    def _resolve_existing(self, src, dst, info, dest_info):
        """Return the chosen path and the exact file authorized for replacement."""
        folder = stat.S_ISDIR(info.st_mode)
        kind = 'mixed'
        if not _is_link(dest_info):
            if folder and stat.S_ISDIR(dest_info.st_mode):
                kind = 'folders'
            elif not folder and stat.S_ISREG(dest_info.st_mode):
                kind = 'files'
        if self.choice == 'keep_both':
            return _numbered_path(dst), None
        if dst in self.expected and self.choice == 'replace':
            choice, snapshot = 'replace', self.expected[dst]
        elif self.interactive:
            snapshot = destination_fingerprint(dst) if kind != 'mixed' else None
            source_change = change_token(src) if not folder else None
            choice = self._ask_conflict(src, dst, kind)
            self._check()
            if choice == 'skip':
                self._skip(src)
                return None, None
            if (_stat_signature(info) != path_signature(src)
                    or (not folder and source_change != change_token(src))):
                raise OSError('The source changed while you were deciding. Please check it and retry.')
            if choice == 'keep_both':
                return _numbered_path(dst), None
        elif kind == 'folders':
            return dst, None
        else:
            self._issue('conflict', src, dst, 'An item already exists at the destination.')
            return None, None

        if not snapshot or snapshot != destination_fingerprint(dst):
            self._issue('conflict', src, dst, 'Destination changed after you reviewed it.')
            return None, None
        if kind == 'folders' and choice == 'merge':
            return dst, None
        if kind == 'files' and choice == 'replace':
            return dst, snapshot
        self._issue('conflict', src, dst, 'This kind of item cannot be replaced safely.')
        return None, None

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
                    replacing = None
                    if dest_info is not None:
                        original_dst = dst
                        dst, replacing = self._resolve_existing(src, dst, info, dest_info)
                        if dst is None:
                            continue
                        if dst != original_dst:
                            dest_info = None
                    elif self.choice == 'replace' and dst in self.expected:
                        self._issue('conflict', src, dst, 'Destination disappeared after you reviewed it.')
                        continue
                    self._check()
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    if self.operation == 'move' and dest_info is None:
                        try:
                            if _rename_no_replace(src, dst):
                                if is_dir:
                                    self.folders_renamed += 1
                                else:
                                    self.files_done += 1
                                    self.files_moved += 1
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
                            self.folders_created += 1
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
                    expected = os.fstat(incoming.fileno()).st_size
                    written = 0
                    while True:
                        self._check()
                        block = incoming.read(1024 * 1024)
                        if not block:
                            break
                        if out.write(block) != len(block):
                            raise OSError('Incomplete folder stream write.')
                        written += len(block)
                if written != expected or os.stat(dest + suffix).st_size != expected:
                    raise OSError('Incomplete folder stream copy.')
            if names and self.operation == 'move':
                self._issue('cleanup', source, dest,
                            'The original folder was kept because its additional data could not be locked safely.')
                return False
            return True
        except OSError as exc:
            self._issue('metadata', source, dest, f'Could not preserve folder additional data: {exc}')
            return False

    def _write_stream(self, source, reader, out, expected_size):
        checksum = hashlib.sha256() if self.check_contents else None
        written = 0
        while True:
            self._check()
            block = reader.read(1024 * 1024)
            if not block:
                break
            if out.write(block) != len(block):
                raise OSError('The destination accepted only part of a write.')
            if checksum:
                checksum.update(block)
            written += len(block)
            self.bytes_written += len(block)
            self.current_bytes += len(block)
            self._progress(source)
        if written != expected_size:
            raise OSError(f'Incomplete copy. Expected {expected_size:,} bytes and read {written:,}.')
        return checksum.digest() if checksum else None

    def _verify_output(self, dest, staged, checksums, locks):
        """Verify the published file before releasing any previous copy."""
        with ExitStack() as guard:
            if checksums and os.name == 'nt':
                output = guard.enter_context(LockedFile(dest))
                readers = {'': guard.enter_context(output.reader())}
                for suffix in checksums:
                    if suffix:
                        readers[suffix] = guard.enter_context(open_stream(dest + suffix))
            elif checksums:
                readers = {'': guard.enter_context(open(dest, 'rb'))}
            snapshot = destination_fingerprint(dest)
            if not snapshot or snapshot.identity != staged:
                raise VerificationFailed('The destination is missing or differs from the staged file.')
            if checksums:
                self.verifying = True
                self.current_bytes = 0
                self._progress(dest, self.single_file)
                for suffix, expected in checksums.items():
                    checksum = hashlib.sha256()
                    while True:
                        self._check()
                        block = readers[suffix].read(1024 * 1024)
                        if not block:
                            break
                        checksum.update(block)
                        self.current_bytes += len(block)
                        self._progress(dest)
                    if checksum.digest() != expected:
                        raise VerificationFailed(f'The contents of {dest}{suffix} do not match the source.')
                if destination_fingerprint(dest) != snapshot:
                    raise VerificationFailed('The destination changed during verification.')
                self._check()
                # Protect the verified result through backup or source removal.
                locks.enter_context(guard.pop_all())
            return snapshot

    def _publish(self, source, dest, temporary, output_identity, staged, checksums, replacing, stack):
        """Return the verified destination, keeping prior data recoverable until then."""
        committed_destination = None

        def verify():
            nonlocal committed_destination
            try:
                committed_destination = self._verify_output(dest, staged, checksums, stack)
            except Cancelled:
                # Return the unchanged output to staging so cancellation
                # can restore the old file without leaving a duplicate.
                if os.name == 'nt' and output_identity.st_ino:
                    with LockedFile(dest, delete=True, read=False) as output:
                        if source_fingerprint(dest) == staged:
                            if not os.path.lexists(temporary):
                                output.rename(temporary)
                            elif os.path.samestat(output_identity, os.lstat(temporary)):
                                output.delete(validate=lambda: source_fingerprint(dest) == staged)
                raise
            except OSError as exc:
                detail = f'The destination could not be verified. The original was kept. {exc}'
                if replacing or isinstance(exc, VerificationFailed):
                    try:
                        recovery = set_aside_unverified(dest, output_identity)
                        if recovery:
                            detail += f' Unverified output kept at {recovery}'
                    except OSError as error:
                        detail += f' Unable to move the unverified output aside. {error}'
                raise OSError(detail) from exc
            finally:
                self.verifying = False

        if replacing:
            try:
                backup = replace_with_backup(temporary, dest, replacing, destination_fingerprint,
                                             self._commit_new, verify=verify)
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
        else:
            verify()
        return committed_destination

    def _copy_file(self, source, dest, before, replacing):
        fd, temporary = tempfile.mkstemp(prefix='.waypane-', dir=os.path.dirname(dest))
        source_backup = None
        source_marked_for_removal = False
        self.check_contents = bool(replacing) or self.operation == 'move'
        output_identity = None
        checksums = {}
        try:
            output_identity = os.fstat(fd)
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
                if _stat_signature(opened) != _stat_signature(before):
                    raise OSError('Source changed before copying began.')
                original_fingerprint = source_fingerprint(source)
                if not original_fingerprint or original_fingerprint[0] != _stat_signature(opened):
                    raise OSError('The source changed while it was being opened.')
                if self.operation == 'move':
                    self.retained += 1
                source_change = (lambda: handle_change_token(lock.handle, source)) if lock else (lambda: change_token(source))
                original_change = source_change()
                stream_readers = []
                self.current_total += sum(size for _suffix, size, _mtime in original_fingerprint[1])
                for suffix, size, _mtime in original_fingerprint[1]:
                    stream_readers.append((suffix, size, stack.enter_context(open_stream(source + suffix))))
                main_hash = self._write_stream(source, incoming, out, before.st_size)
                out.close()
                if self.check_contents:
                    checksums[''] = main_hash
                for suffix, size, reader in stream_readers:
                    try:
                        with open(temporary + suffix, 'wb') as stream_out:
                            stream_hash = self._write_stream(source, reader, stream_out, size)
                            if self.check_contents:
                                checksums[suffix] = stream_hash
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
                staged = source_fingerprint(temporary)
                if (not staged or staged[0][:2] != (output_identity.st_dev, output_identity.st_ino)
                        or staged[0][3] != before.st_size
                        or [s[:2] for s in staged[1]] != [s[:2] for s in original_fingerprint[1]]):
                    raise OSError('The staged file or its additional data did not match the source.')

                committed_destination = self._publish(
                    source, dest, temporary, output_identity, staged, checksums, replacing, stack)
                if committed_destination is None:
                    return
                self.files_done += 1
                self.bytes_done += self.current_total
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
                    self._check()
                    try:
                        if source_fingerprint(source) != original_fingerprint or source_change() != original_change:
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
                            lock.delete(validate=lambda: source_fingerprint(source) == original_fingerprint
                                        and destination_fingerprint(dest) == committed_destination and not self.cancelled)
                            source_marked_for_removal = True
                    except (OSError, ValueError, NotImplementedError) as exc:
                        where = source_backup if source_backup and os.path.lexists(source_backup) else dest
                        self._issue('cleanup', source, where,
                                    f'Copied to {dest}, but the original could not be removed safely: {exc}')
            if source_backup and source_marked_for_removal:
                if self._finish_source_backup(source, source_backup, dest, original_fingerprint, committed_destination):
                    self.files_moved += 1
                    self.retained -= 1
        finally:
            if fd is not None:
                os.close(fd)
            self.current_total = 0
            self.current_bytes = 0
            try:
                if output_identity and os.path.samestat(output_identity, os.lstat(temporary)):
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
                                   and destination_fingerprint(dest) == committed and not self.cancelled)
            return True
        except (OSError, ValueError, NotImplementedError) as exc:
            self._issue('cleanup', source, backup,
                        f'Copied to {dest}. A recovery copy was kept at {backup}: {exc}')
            return False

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

"""Unattended copy and move worker.

Each file is committed independently. Issues are returned to the queue for
review instead of blocking the worker while other files are waiting.
"""
import ctypes
import errno
import os
import shutil
import stat
import sys
import tempfile
import time

from PyQt5.QtCore import QThread, pyqtSignal

from size_format import formatFileSize


class Cancelled(Exception):
    pass


def path_signature(path):
    """Identity and content metadata, or None when a path no longer exists."""
    try:
        item = os.lstat(path)
        return (item.st_dev, item.st_ino, item.st_mode, item.st_size, item.st_mtime_ns)
    except FileNotFoundError:
        return None


def _is_link(item):
    # Windows junctions and other reparse points must not be followed.
    return stat.S_ISLNK(item.st_mode) or bool(getattr(item, 'st_file_attributes', 0) & 0x400)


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
                 relative_paths=None, pairs=None, choice=None, expected=None, cleanup_roots=None):
        super().__init__(parent)
        self.operation = operation
        self.sources = list(sources)
        self.destination = destination
        self.relative_paths = relative_paths
        self.pairs = list(pairs) if pairs is not None else None
        self.choice = choice
        self.expected = expected or {}
        self.cleanup_roots = cleanup_roots or {}
        self.cancelled = False
        self.result = None
        self.issues = []
        self.error_count = 0
        self.conflict_count = 0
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
                issue['destination_signature'] = path_signature(dest)
            except OSError:
                issue['destination_signature'] = None
        self.issues.append(issue)
        if kind == 'conflict':
            self.conflict_count += 1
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
                 f'{self.error_count:,} errors', f'{self.conflict_count:,} conflicts']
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
                   f'{self.error_count:,} errors · {self.conflict_count:,} conflicts')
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
        # Explicit stack avoids the Python recursion limit and closes scandir
        # handles promptly, including for very deep folder trees.
        stack = [('visit', source, dest)]
        unreadable = set()
        while stack:
            self._check()
            action, src, dst = stack.pop()
            if action == 'finish':
                if self.operation == 'move' and src not in unreadable:
                    try:
                        os.rmdir(src)
                    except OSError as exc:
                        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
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
                if self.choice == 'replace' and dst in self.expected:
                    if self.expected[dst] != path_signature(dst):
                        self._issue('conflict', src, dst, 'Destination changed after you reviewed it.')
                        continue
                merge = bool(is_dir and dest_info and stat.S_ISDIR(dest_info.st_mode) and not _is_link(dest_info))
                replacing = False
                if dest_info and not merge:
                    if self.choice == 'keep_both':
                        dst = _numbered_path(dst)
                        dest_info = None
                    elif self.choice == 'replace' and not is_dir and stat.S_ISREG(dest_info.st_mode) and not _is_link(dest_info):
                        if self.expected.get(dst) != path_signature(dst):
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
                    if dest_info is None:
                        os.mkdir(dst)
                    stack.append(('finish', src, dst))
                    try:
                        with os.scandir(src) as entries:
                            for entry in entries:
                                self._check()
                                stack.append(('visit', entry.path, os.path.join(dst, entry.name)))
                    except OSError as exc:
                        unreadable.add(src)
                        self._issue('error', src, dst, exc)
                else:
                    self._copy_file(src, dst, info, replacing)
            except Cancelled:
                raise
            except OSError as exc:
                self._issue('error', src, dst, exc)

    def _copy_file(self, source, dest, before, replacing):
        expected = path_signature(dest) if replacing else None
        fd, temporary = tempfile.mkstemp(prefix='.waypane-', dir=os.path.dirname(dest))
        written = 0
        try:
            self.current_total = before.st_size
            self.current_bytes = 0
            with os.fdopen(fd, 'wb') as out, open(source, 'rb') as incoming:
                opened = os.fstat(incoming.fileno())
                original = (before.st_dev, before.st_ino, before.st_mode, before.st_size, before.st_mtime_ns)
                if (opened.st_dev, opened.st_ino, opened.st_mode, opened.st_size, opened.st_mtime_ns) != original:
                    raise OSError('Source changed before copying began.')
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
            if path_signature(source) != original:
                raise OSError('Source changed while it was being copied. The original was kept.')
            try:
                shutil.copystat(source, temporary)
            except OSError:
                pass  # Some cloud drives reject timestamps but accept file data.
            self._check()
            if replacing:
                if path_signature(dest) != expected or expected != self.expected.get(dest):
                    self._issue('conflict', source, dest, 'Destination changed during copying.')
                    return
                os.replace(temporary, dest)
            elif not self._commit_new(temporary, dest):
                self._issue('conflict', source, dest, 'An item appeared at the destination.')
                return
            self.files_done += 1
            self.bytes_done += written
            if self.operation == 'move':
                try:
                    if path_signature(source) != original:
                        self._issue('cleanup', source, dest, 'Copied, but the original changed and was kept.')
                    else:
                        os.unlink(source)
                except OSError as exc:
                    self._issue('cleanup', source, dest, f'Copied, but the original could not be removed: {exc}')
        finally:
            self.current_total = 0
            self.current_bytes = 0
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            except OSError as exc:
                self._issue('cleanup', source, temporary, f'Could not remove temporary file: {exc}')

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
        except OSError:
            # Filesystems without links need an exclusive placeholder. It is
            # atomically replaced only while it still identifies our file.
            try:
                fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                return False
            ident = None
            try:
                ident = os.fstat(fd)
                os.close(fd)
                fd = None
                current = os.lstat(dest)
                if (ident.st_dev, ident.st_ino) != (current.st_dev, current.st_ino):
                    return False
                os.replace(temporary, dest)
                return True
            except Exception:
                try:
                    current = os.lstat(dest)
                    if ident is not None and (ident.st_dev, ident.st_ino) == (current.st_dev, current.st_ino):
                        os.unlink(dest)
                except OSError:
                    pass
                raise
            finally:
                if fd is not None:
                    os.close(fd)

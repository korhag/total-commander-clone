"""
Waypane - File Operation Queue
Non-blocking FIFO queue for copy, move, and delete operations.
Runs one FileOperationWorker at a time and emits signals for UI updates.
"""

import os
import uuid
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QDialog
from transfer_ledger import TransferLedger

from file_operations import (
    FileOperationWorker,
    ConflictDialog,
    CONFLICT_CANCEL,
    CONFLICT_KEEP_BOTH,
    CONFLICT_OVERWRITE,
    _resolveConflictPath,
)


# ------------------------------------------------------------
# Task status constants
# ------------------------------------------------------------
STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_SKIPPED = "skipped"


# ============================================================
# Class: FileOperationTask
# Purpose: Represents a single queued file operation.
# ============================================================
@dataclass
class FileOperationTask:
    id: str
    operation: str
    source_paths: List[str]
    destination: str = ""
    status: str = STATUS_PENDING
    progress: int = 0
    current_file: str = ""
    detail: str = ""
    message: str = ""
    clear_clipboard_on_success: bool = False
    relative_paths: Optional[List[str]] = None
    on_success: Optional[Callable[[], None]] = field(default=None, repr=False)
    archive_path: str = ""
    members: Optional[List[str]] = None
    archive_format: str = ""
    archive_replace: bool = False
    archive_expected: object = None
    password: str = ""
    compression_level: str = ""
    base_dir: str = ""
    waiting_for_decision: bool = False
    issues: list = field(default_factory=list)
    transfer_result: Optional[dict] = None
    transfer_pairs: Optional[list] = None
    transfer_choice: Optional[str] = None
    expected_destinations: dict = field(default_factory=dict)
    cleanup_roots: dict = field(default_factory=dict)
    transfer_ledger: object = field(default_factory=TransferLedger)
    origin_task_id: Optional[str] = None
    origin_issues: list = field(default_factory=list)
    dismissed_issue_count: int = 0

    def summaryLabel(self):
        """Short label for list rows and the transfers bar."""
        count = len(self.source_paths)
        op_names = {
            FileOperationWorker.OPERATION_COPY: "Copy",
            FileOperationWorker.OPERATION_MOVE: "Move",
            FileOperationWorker.OPERATION_DELETE: "Delete",
            "extract": "Extract",
            "compress": "Compress",
        }
        op = op_names.get(self.operation, self.operation.capitalize())
        if self.relative_paths:
            op = f"{op} (structure)"
        if self.operation == FileOperationWorker.OPERATION_DELETE:
            return f"{op} {count} item(s)"
        if self.operation in (FileOperationWorker.OPERATION_COPY, FileOperationWorker.OPERATION_MOVE):
            parents = list(dict.fromkeys(os.path.dirname(path) for path in self.source_paths))
            source = parents[0] if len(parents) == 1 else "Multiple source folders"
            return f"{op} {count} {'item' if count == 1 else 'items'} · {source} → {self.destination}"
        return f"{op} {count} item(s) → {self.destination}"



# ============================================================
# Class: FileOperationQueue
# Purpose: FIFO queue manager; runs one worker at a time.
# ============================================================
class FileOperationQueue(QObject):

    taskAdded = pyqtSignal(object)
    taskUpdated = pyqtSignal(object)
    taskFinished = pyqtSignal(object, bool, str)
    queueIdle = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tasks: List[FileOperationTask] = []
        self._worker: Optional[FileOperationWorker] = None
        self._current_task: Optional[FileOperationTask] = None
        self._parent_window = parent
        self._conflict_dialog = None

    # --------------------------------------------------------
    # Public API
    # --------------------------------------------------------
    def setParentWindow(self, window):
        """Main window used as parent for conflict dialogs."""
        self._parent_window = window

    def tasks(self):
        """Return a shallow copy of all tasks (including finished)."""
        return list(self._tasks)

    def activeTask(self):
        """Currently running task, or None."""
        return self._current_task

    def pendingCount(self):
        return sum(1 for t in self._tasks if t.status == STATUS_PENDING)

    def hasActiveWork(self):
        return any(
            t.status in (STATUS_PENDING, STATUS_RUNNING)
            for t in self._tasks
        )

    def issueCount(self):
        return sum(len(task.issues) for task in self._tasks)

    def reviewIssues(self, task_id, issues, action):
        """Resolve selected records or queue an exact-path retry."""
        task = self._taskById(task_id)
        if not task:
            return None
        current_ids = {id(item) for item in task.issues}
        selected = [item for item in issues if id(item) in current_ids and not item.get('retrying')]
        if action == 'dismiss':
            selected_ids = {id(item) for item in selected}
            task.issues = [item for item in task.issues if id(item) not in selected_ids]
            task.dismissed_issue_count += len(selected)
            self._refreshIssueMessage(task)
            self.taskUpdated.emit(task)
            self._checkIdle()
            return None
        wanted = 'error' if action == 'retry' else 'conflict'
        selected = [item for item in selected if item['kind'] == wanted]
        if not selected or action not in ('retry', 'replace', 'keep_both'):
            return None
        expected = {}
        if action == 'replace':
            for item in selected:
                expected[item['destination']] = item.get('destination_signature')
        for item in selected:
            item['retrying'] = True
        self.taskUpdated.emit(task)
        if task.operation == 'compress':
            item = selected[0]
            return self._enqueue(
                'compress', task.source_paths, item['destination'],
                archive_format=task.archive_format, password=task.password,
                compression_level=task.compression_level, base_dir=task.base_dir,
                archive_replace=action == 'replace' or (action == 'retry' and task.archive_replace),
                archive_expected=(item.get('destination_signature') if action == 'replace' else task.archive_expected),
                transfer_choice=action if action == 'keep_both' else None,
                transfer_pairs=[(item['source'], item['destination']) for item in selected],
                origin_task_id=task.id, origin_issues=selected,
            )
        cleanup_roots = {}
        roots_by_path = {os.path.normcase(os.path.normpath(root)): root for root in task.source_paths}
        for item in selected:
            source = item['source']
            path = os.path.normpath(source)
            while path:
                root = roots_by_path.get(os.path.normcase(path))
                if root is not None:
                    cleanup_roots[source] = task.cleanup_roots.get(root, root)
                    break
                parent = os.path.dirname(path)
                if parent == path:
                    break
                path = parent
        return self._enqueue(task.operation, [item['source'] for item in selected], task.destination,
                             transfer_pairs=[(item['source'], item['destination']) for item in selected],
                             transfer_choice=action if action != 'retry' else None,
                             expected_destinations=expected, cleanup_roots=cleanup_roots, origin_task_id=task.id,
                             origin_issues=selected, transfer_ledger=task.transfer_ledger)

    def enqueueCopy(self, file_paths, destination, on_success=None, relative_paths=None):
        return self._enqueue(
            FileOperationWorker.OPERATION_COPY,
            file_paths,
            destination,
            on_success,
            relative_paths=relative_paths,
        )

    def enqueueMove(
        self,
        file_paths,
        destination,
        on_success=None,
        clear_clipboard_on_success=False,
        relative_paths=None,
    ):
        return self._enqueue(
            FileOperationWorker.OPERATION_MOVE,
            file_paths,
            destination,
            on_success,
            clear_clipboard_on_success=clear_clipboard_on_success,
            relative_paths=relative_paths,
        )

    def enqueueDelete(self, file_paths):
        return self._enqueue(
            FileOperationWorker.OPERATION_DELETE, file_paths, ""
        )

    def enqueueExtract(
        self,
        archive_path,
        destination,
        members=None,
        password="",
        on_success=None,
    ):
        """Extract a whole archive (members is None) or those members."""
        sources = list(members) if members else [archive_path]
        return self._enqueue(
            "extract",
            sources,
            destination,
            on_success,
            archive_path=archive_path,
            members=list(members) if members else None,
            password=password or "",
        )

    def enqueueCompress(
        self,
        sources,
        archive_out,
        fmt,
        level,
        password="",
        base_dir="",
        on_success=None,
        replace_existing=False,
        expected_destination=None,
    ):
        """Create one archive. archive_out is the new file, not a folder."""
        return self._enqueue(
            "compress",
            sources,
            archive_out,
            on_success,
            archive_format=fmt or "zip",
            password=password or "",
            compression_level=level or "normal",
            base_dir=base_dir or "",
            archive_replace=replace_existing,
            archive_expected=expected_destination,
        )

    def cancelActive(self):
        """Cancel the currently running task."""
        if self._current_task and self._worker:
            self._worker.cancel()
            if self._conflict_dialog is not None:
                self._conflict_dialog.reject()

    def cancelTask(self, task_id):
        """Cancel a pending task or the running task."""
        task = self._taskById(task_id)
        if not task:
            return
        if task.status == STATUS_PENDING:
            self._finishRetry(task, set())
            task.status = STATUS_CANCELLED
            task.message = "Cancelled."
            self.taskUpdated.emit(task)
            self.taskFinished.emit(task, False, task.message)
            self._tryStartNext()
            return
        if task.status == STATUS_RUNNING and self._worker:
            self.cancelActive()

    def shutdown(self, timeout_ms):
        """Cancel pending and running work before the app exits.

        Returns True when no worker is left running after timeout_ms.
        """
        for task in self._tasks:
            if task.status == STATUS_PENDING:
                task.status = STATUS_CANCELLED
                task.message = "Cancelled."
        worker = self._worker
        if worker is None:
            return True
        worker.cancel()
        if self._conflict_dialog is not None:
            self._conflict_dialog.reject()
        return worker.wait(timeout_ms)

    def clearCompleted(self):
        """Remove finished tasks from the list."""
        previous = self._tasks
        self._tasks = [
            t for t in self._tasks
            if t.status in (STATUS_PENDING, STATUS_RUNNING) or t.issues
        ]
        retained = {id(task.transfer_ledger) for task in self._tasks}
        closed = set()
        for task in previous:
            ledger = task.transfer_ledger
            key = id(ledger)
            if key not in retained and key not in closed:
                ledger.close()
                closed.add(key)
        self._checkIdle()

    # --------------------------------------------------------
    # Internal enqueue / worker lifecycle
    # --------------------------------------------------------
    def _enqueue(
        self,
        operation,
        file_paths,
        destination,
        on_success=None,
        clear_clipboard_on_success=False,
        relative_paths=None,
        archive_path="",
        members=None,
        archive_format="",
        password="",
        compression_level="",
        base_dir="",
        archive_replace=False,
        archive_expected=None,
        transfer_pairs=None,
        transfer_choice=None,
        expected_destinations=None,
        cleanup_roots=None,
        transfer_ledger=None,
        origin_task_id=None,
        origin_issues=None,
    ):
        if not file_paths:
            return None
        rels = None
        if relative_paths is not None:
            rels = list(relative_paths)
            if len(rels) != len(file_paths):
                rels = None
        task = FileOperationTask(
            id=str(uuid.uuid4()),
            operation=operation,
            source_paths=list(file_paths),
            destination=destination or "",
            on_success=on_success,
            clear_clipboard_on_success=clear_clipboard_on_success,
            relative_paths=rels,
            archive_path=archive_path or "",
            members=list(members) if members else None,
            archive_format=archive_format or "",
            archive_replace=archive_replace,
            archive_expected=archive_expected,
            password=password or "",
            compression_level=compression_level or "",
            base_dir=base_dir or "",
            transfer_pairs=transfer_pairs,
            transfer_choice=transfer_choice,
            expected_destinations=expected_destinations or {},
            cleanup_roots=cleanup_roots or {},
            transfer_ledger=transfer_ledger if transfer_ledger is not None else TransferLedger(),
            origin_task_id=origin_task_id,
            origin_issues=origin_issues or [],
        )
        self._tasks.append(task)
        self.taskAdded.emit(task)
        self._tryStartNext()
        return task.id

    def _tryStartNext(self):
        if self._worker is not None:
            return
        for task in self._tasks:
            if task.status == STATUS_PENDING:
                self._startTask(task)
                return
        self._checkIdle()

    def _startTask(self, task):
        self._current_task = task
        task.status = STATUS_RUNNING
        task.progress = 0
        task.current_file = ""
        task.detail = "Preparing..."
        self.taskUpdated.emit(task)

        self._worker = self._createWorker(task)
        self._worker.progressChanged.connect(self._onProgress)
        self._worker.operationFinished.connect(self._onFinished)
        self._worker.errorOccurred.connect(self._onError)
        if task.operation in ("extract", "copy", "move"):
            self._worker.conflictDetected.connect(self._onConflictDetected)
        self._worker.start()

    def _createWorker(self, task):
        """Pick the thread class for this operation."""
        if task.operation in (FileOperationWorker.OPERATION_COPY, FileOperationWorker.OPERATION_MOVE):
            from resilient_transfer import ResilientTransferWorker
            return ResilientTransferWorker(
                task.operation, task.source_paths, task.destination, self,
                relative_paths=task.relative_paths, pairs=task.transfer_pairs,
                choice=task.transfer_choice, expected=task.expected_destinations,
                cleanup_roots=task.cleanup_roots,
                ledger=task.transfer_ledger,
                interactive=self._parent_window is not None,
            )
        if task.operation == FileOperationWorker.OPERATION_DELETE:
            from trash_worker import TrashWorker
            return TrashWorker(task.source_paths, self)
        if task.operation == "extract":
            from archive_operations import ArchiveExtractWorker

            return ArchiveExtractWorker(
                task.archive_path,
                task.members,
                task.destination,
                password=task.password,
                parent=self,
            )
        if task.operation == "compress":
            from archive_operations import ArchiveCompressWorker

            return ArchiveCompressWorker(
                task.source_paths,
                task.destination,
                task.archive_format,
                task.compression_level,
                password=task.password,
                base_dir=task.base_dir,
                replace_existing=task.archive_replace,
                expected_destination=task.archive_expected,
                keep_both=task.transfer_choice == 'keep_both',
                retry_pairs=task.transfer_pairs,
                parent=self,
            )
        return FileOperationWorker(
            task.operation,
            task.source_paths,
            task.destination,
            self,
            relative_paths=task.relative_paths,
        )

    def _onProgress(self, percent, file_name, detail):
        task = self._current_task
        if not task:
            return
        task.progress = percent
        task.current_file = file_name or ""
        task.detail = detail or ""
        self.taskUpdated.emit(task)

    def _onError(self, file_name, error_msg):
        task = self._current_task
        if not task:
            return
        task.current_file = f"Error: {file_name} - {error_msg}"

    def _onConflictDetected(self, source_path, dest_path, kind):
        task = self._current_task
        if not task or not self._worker:
            return
        worker = self._worker
        if self.sender() is not None and self.sender() is not worker:
            return
        transferring = task.operation in ("copy", "move")
        if transferring and worker.cancelled is True:
            return
        op_name = {FileOperationWorker.OPERATION_COPY: "Copy", "extract": "Extract"}.get(task.operation, "Move")
        dialog = None
        try:
            dialog = ConflictDialog(source_path, dest_path, op_name, self._parent_window,
                                    conflict_kind=kind if transferring else None)
            self._conflict_dialog = dialog
            task.waiting_for_decision = True
            self.taskUpdated.emit(task)
            accepted = dialog.exec_() == QDialog.Accepted
            if self._current_task is not task or self._worker is not worker:
                return
            choice, apply_to_all = dialog.getChoice() if accepted else (CONFLICT_CANCEL, False)
        except Exception:
            # A failed GUI must never strand the worker in a wait.
            worker.cancel()
            raise
        finally:
            if self._conflict_dialog is dialog:
                self._conflict_dialog = None
            if dialog is not None:
                dialog.deleteLater()
            task.waiting_for_decision = False
            self.taskUpdated.emit(task)
        if self._current_task is not task or self._worker is not worker:
            return
        if transferring:
            worker.setConflictResponse('replace' if choice == CONFLICT_OVERWRITE else choice,
                                       apply_to_all=apply_to_all)
            return
        if not choice or choice == CONFLICT_CANCEL:
            worker.setConflictResponse(CONFLICT_CANCEL, apply_to_all=False)
            return
        new_dest = _resolveConflictPath(dest_path) if choice == CONFLICT_KEEP_BOTH else None
        worker.setConflictResponse(choice, new_dest, apply_to_all)

    def _onFinished(self, success, message):
        task = self._current_task
        worker = self._worker
        if self._conflict_dialog is not None:
            self._conflict_dialog.reject()
        self._worker = None
        self._current_task = None

        if worker:
            worker.progressChanged.disconnect(self._onProgress)
            worker.operationFinished.disconnect(self._onFinished)
            worker.errorOccurred.disconnect(self._onError)
            if hasattr(worker, 'conflictDetected'):
                try:
                    worker.conflictDetected.disconnect(self._onConflictDetected)
                except TypeError:
                    pass
            worker.wait(3000)

        if not task:
            self._tryStartNext()
            return

        result = getattr(worker, 'result', None)
        if isinstance(result, dict):
            task.transfer_result = result
            task.issues = list(result['issues'])
            self._finishRetry(task, set(worker.completed_pairs))
        task.message = message
        task.progress = 100 if success else task.progress
        if (result is not None and result['cancelled']) or (result is None and not success and "cancel" in message.lower()):
            task.status = STATUS_CANCELLED
        elif success:
            task.status = STATUS_COMPLETED
            if task.on_success:
                task.on_success()
        elif result and (result['files'] or result['folders'] or
                         (result.get('created') and not task.issues)):
            task.status = STATUS_PARTIAL
        elif result and result.get('skipped') and not task.issues:
            task.status = STATUS_SKIPPED
        else:
            task.status = STATUS_FAILED

        self.taskUpdated.emit(task)
        self.taskFinished.emit(task, success, message)
        self._tryStartNext()

    def _finishRetry(self, task, completed):
        origin = self._taskById(task.origin_task_id) if task.origin_task_id else None
        if not origin:
            return
        resolved = set()
        for item in task.origin_issues:
            if (item['source'], item['destination']) in completed:
                resolved.add(id(item))
            else:
                item.pop('retrying', None)
        origin.issues = [item for item in origin.issues if id(item) not in resolved]
        self._refreshIssueMessage(origin)
        self.taskUpdated.emit(origin)

    @staticmethod
    def _refreshIssueMessage(task):
        if not task.transfer_result:
            return
        result = task.transfer_result
        if task.operation == FileOperationWorker.OPERATION_DELETE:
            parts = [f"{result['files']:,} items sent to Trash"]
        elif task.operation == 'compress':
            parts = [f"{result['files']:,} items compressed"]
        elif 'copied' in result:
            from resilient_transfer import transfer_counts
            parts = [transfer_counts(result)]
        else:
            parts = [f"{result['files']:,} files transferred"]
        if result['folders'] and 'copied' not in result:
            parts.append(f"{result['folders']:,} folders moved")
        if task.issues:
            parts.append(f"{len(task.issues):,} issues still to review")
        else:
            parts.append('Review finished. Follow-up results appear as separate transfers')
        if task.dismissed_issue_count:
            parts.append(f"{task.dismissed_issue_count:,} skipped or dismissed")
        task.message = ' · '.join(parts)

    def _taskById(self, task_id):
        for task in self._tasks:
            if task.id == task_id:
                return task
        return None

    def _checkIdle(self):
        if not self.hasActiveWork():
            self.queueIdle.emit()

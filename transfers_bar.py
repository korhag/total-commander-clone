"""
Waypane - Transfers Bar
Compact bottom row for active file transfers and a modeless details popup.
Closing the popup does not cancel operations.
"""

from PyQt5.QtWidgets import (
    QFrame, QHBoxLayout, QVBoxLayout, QLabel, QProgressBar,
    QPushButton, QDialog, QScrollArea, QWidget, QSizePolicy, QTableView,
    QAbstractItemView, QPlainTextEdit, QApplication,
)
from PyQt5.QtCore import Qt, pyqtSignal, QAbstractTableModel, QModelIndex

from file_operation_queue import (
    FileOperationQueue,
    FileOperationTask,
    STATUS_PENDING,
    STATUS_RUNNING,
    STATUS_COMPLETED,
    STATUS_PARTIAL,
    STATUS_FAILED,
    STATUS_CANCELLED,
    STATUS_SKIPPED,
)
from file_operations import FileOperationWorker, explainFileError


# ------------------------------------------------------------
# Helper: status display text
# ------------------------------------------------------------
def _statusText(status):
    return {
        STATUS_PENDING: "Queued",
        STATUS_RUNNING: "Running",
        STATUS_COMPLETED: "Done",
        STATUS_PARTIAL: "Partial transfer",
        STATUS_FAILED: "Failed",
        STATUS_CANCELLED: "Cancelled",
        STATUS_SKIPPED: "Skipped",
    }.get(status, status)


def _operationVerb(task):
    if not task:
        return "Transferring"
    names = {
        FileOperationWorker.OPERATION_COPY: "Copying",
        FileOperationWorker.OPERATION_MOVE: "Moving",
        FileOperationWorker.OPERATION_DELETE: "Deleting",
        "extract": "Extracting",
        "compress": "Compressing",
    }
    return names.get(task.operation, "Processing")


# ============================================================
# Class: TransfersBar
# Purpose: Single-line row above the F-key bar showing active
#          transfer progress. Click opens details popup.
# ============================================================
class TransfersBar(QFrame):

    detailsRequested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("transfersBar")
        self.setVisible(False)
        self._initUI()

    def _initUI(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(8)

        self._summary_label = QLabel("Transferring...")
        self._summary_label.setObjectName("transfersSummary")
        self._summary_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        layout.addWidget(self._summary_label, 1)

        self._progress = QProgressBar()
        self._progress.setObjectName("transfersProgress")
        self._progress.setRange(0, 100)
        self._progress.setFixedWidth(160)
        self._progress.setTextVisible(False)
        layout.addWidget(self._progress)

        self._details_btn = QPushButton("Details")
        self._details_btn.clicked.connect(self.detailsRequested.emit)
        layout.addWidget(self._details_btn)

        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setObjectName("transfersCancel")
        self._cancel_btn.setFocusPolicy(Qt.NoFocus)
        layout.addWidget(self._cancel_btn)

        self.setCursor(Qt.PointingHandCursor)

    def cancelButton(self):
        return self._cancel_btn

    def updateFromQueue(self, queue: FileOperationQueue):
        active = queue.activeTask()
        pending = queue.pendingCount()
        issues = queue.issueCount()
        if not active and pending == 0 and not issues:
            self.setVisible(False)
            return

        self.setVisible(True)
        self._details_btn.setText(f"Review issues ({issues:,})" if issues else "Details")
        if active:
            verb = "Waiting for a decision" if active.waiting_for_decision else _operationVerb(active)
            name = active.current_file or "…"
            detail = active.detail or ""
            extra = f"  ·  +{pending} waiting" if pending else ""
            text = f"{verb}  {detail}  ·  {name}{extra}" if detail else f"{verb}  {name}{extra}"
            self._summary_label.setText(text.strip())
            self._progress.setVisible(True)
            self._progress.setRange(0, 0 if active.progress < 0 else 100)
            if active.progress >= 0:
                self._progress.setValue(active.progress)
            self._cancel_btn.setVisible(True)
            self._cancel_btn.setEnabled(active.status == STATUS_RUNNING)
        elif issues:
            self._summary_label.setText(f"Transfers need attention · {issues:,} unresolved")
            self._progress.setVisible(False)
            self._cancel_btn.setVisible(False)
        else:
            self._summary_label.setText(f"{pending} transfer(s) queued")
            self._progress.setVisible(True)
            self._progress.setRange(0, 100)
            self._progress.setValue(0)
            self._cancel_btn.setVisible(True)
            self._cancel_btn.setEnabled(False)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            if not self._cancel_btn.geometry().contains(event.pos()):
                self.detailsRequested.emit()
                event.accept()
                return
        super().mousePressEvent(event)


# ============================================================
# Class: _TaskRowWidget
# Purpose: One row in the transfers details dialog.
# ============================================================
class _TaskRowWidget(QFrame):

    cancelRequested = pyqtSignal(str)
    reviewRequested = pyqtSignal(str)

    def __init__(self, task: FileOperationTask, parent=None):
        super().__init__(parent)
        self._task_id = task.id
        self._last_status = None
        self.setObjectName("transferTaskRow")
        self._build(task)

    def _build(self, task):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)

        top = QHBoxLayout()
        self._summary = QLabel(task.summaryLabel())
        self._summary.setWordWrap(True)
        top.addWidget(self._summary, 1)

        self._status = QLabel(_statusText(task.status))
        self._status.setObjectName("transferTaskStatus")
        top.addWidget(self._status)

        self._review_btn = QPushButton("Review issues")
        self._review_btn.clicked.connect(lambda: self.reviewRequested.emit(self._task_id))
        top.addWidget(self._review_btn)

        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setFocusPolicy(Qt.NoFocus)
        self._cancel_btn.clicked.connect(lambda: self.cancelRequested.emit(self._task_id))
        top.addWidget(self._cancel_btn)
        layout.addLayout(top)

        self._file_label = QLabel("")
        self._file_label.setObjectName("transferTaskFile")
        layout.addWidget(self._file_label)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        layout.addWidget(self._progress)

        self.updateTask(task)

    def updateTask(self, task: FileOperationTask):
        if self._last_status is None:
            self._summary.setText(task.summaryLabel())
            self._summary.setToolTip("\n".join(task.source_paths) + "\n→ " + task.destination)
        self._last_status = task.status
        self._status.setText("Waiting for a decision" if task.waiting_for_decision else _statusText(task.status))
        self._review_btn.setVisible(bool(task.issues))
        self._review_btn.setText(f"Review {len(task.issues):,} issues")
        can_cancel = task.status in (STATUS_PENDING, STATUS_RUNNING)
        self._cancel_btn.setVisible(can_cancel)
        self._cancel_btn.setEnabled(can_cancel)

        if task.status == STATUS_RUNNING:
            self._file_label.setText(f"{task.detail}\n{task.current_file}".strip())
            self._progress.setVisible(True)
            self._progress.setRange(0, 0 if task.progress < 0 else 100)
            if task.progress >= 0:
                self._progress.setValue(task.progress)
        elif task.status == STATUS_PENDING:
            self._file_label.setText("Waiting in queue…")
            self._progress.setVisible(False)
        else:
            self._file_label.setText(task.message or "")
            self._progress.setVisible(task.status == STATUS_COMPLETED)
            self._progress.setRange(0, 100)
            self._progress.setValue(100 if task.status == STATUS_COMPLETED else task.progress)


class _IssueModel(QAbstractTableModel):
    """Virtual rows keep a long error report responsive."""
    def __init__(self, task, parent=None):
        super().__init__(parent)
        self.task = task
        self.items = list(task.issues)

    def refresh(self):
        self.beginResetModel()
        self.items = list(self.task.issues)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.items)

    def columnCount(self, parent=QModelIndex()):
        return 3

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return ('Issue', 'Source', 'Destination')[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or role not in (Qt.DisplayRole, Qt.ToolTipRole):
            return None
        issue = self.items[index.row()]
        kind = {'error': 'Failed', 'conflict': 'Conflict', 'cleanup': 'Needs attention',
                'metadata': 'Metadata warning'}.get(issue['kind'], issue['kind'])
        if issue.get('retrying'):
            kind += ' · queued'
        return (kind, issue['source'], issue['destination'])[index.column()]


class TransferIssuesDialog(QDialog):
    def __init__(self, queue, task, parent=None):
        super().__init__(parent)
        self._queue, self._task = queue, task
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle('Review transfer issues')
        self.resize(900, 500)
        layout = QVBoxLayout(self)
        self._heading = QLabel()
        self._heading.setTextFormat(Qt.PlainText)
        self._heading.setWordWrap(True)
        layout.addWidget(self._heading)
        instruction = QLabel('Select issues to replace, keep both, retry, skip, or dismiss.')
        instruction.setWordWrap(True)
        layout.addWidget(instruction)
        self._model = _IssueModel(task, self)
        self._table = QTableView()
        self._table.setModel(self._model)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.setColumnWidth(0, 130)
        self._table.setColumnWidth(1, 300)
        self._table.selectionModel().selectionChanged.connect(self._showSelection)
        layout.addWidget(self._table, 1)
        self._detail = QPlainTextEdit()
        self._detail.setReadOnly(True)
        self._detail.setMaximumHeight(110)
        self._detail.setPlaceholderText('Select an issue to see the explanation and full paths.')
        layout.addWidget(self._detail)
        self._action_buttons = {}
        for entries in (
            (('select', 'Select all', self._table.selectAll), ('retry', 'Retry failed', lambda: self._act('retry')),
             ('copy', 'Copy report', self._copyReport)),
            (('replace', 'Replace', lambda: self._act('replace')), ('keep_both', 'Keep both', lambda: self._act('keep_both')),
             ('dismiss', 'Skip / dismiss', lambda: self._act('dismiss'))),
        ):
            actions = QHBoxLayout()
            for key, title, callback in entries:
                button = QPushButton(title)
                button.clicked.connect(callback)
                actions.addWidget(button)
                self._action_buttons[key] = button
            layout.addLayout(actions)
        self._queue.taskUpdated.connect(self._taskUpdated)
        self._refresh()

    def _selected(self):
        return [self._model.items[index.row()] for index in self._table.selectionModel().selectedRows()]

    def _showSelection(self):
        selected = self._selected()
        eligible = [issue for issue in selected if not issue.get('retrying')]
        kinds = {issue['kind'] for issue in eligible}
        self._action_buttons['retry'].setEnabled('error' in kinds)
        self._action_buttons['replace'].setEnabled('conflict' in kinds)
        self._action_buttons['keep_both'].setEnabled('conflict' in kinds)
        self._action_buttons['dismiss'].setEnabled(bool(eligible))
        self._action_buttons['select'].setEnabled(bool(self._task.issues))
        self._action_buttons['copy'].setEnabled(bool(self._task.issues))
        if not selected:
            self._detail.clear()
            return
        issue = selected[0]
        error = issue['error']
        hint = explainFileError(error)
        self._detail.setPlainText(f"{hint + chr(10) + chr(10) if hint else ''}{error}\n\nFrom: {issue['source']}\nTo: {issue['destination']}")

    def _act(self, action):
        selected = self._selected()
        if selected:
            self._queue.reviewIssues(self._task.id, selected, action)

    def _copyReport(self):
        lines = [f"{item['kind'].upper()}\nFrom: {item['source']}\nTo: {item['destination']}\n{item['error']}" for item in self._task.issues]
        QApplication.clipboard().setText('\n\n'.join(lines))

    def _taskUpdated(self, task):
        if task is self._task:
            self._refresh()

    def _refresh(self):
        self._heading.setText(f"{self._task.message}\n{self._task.summaryLabel()}")
        self._model.refresh()
        if self._model.items:
            self._table.selectRow(0)
        elif self.isVisible():
            self.close()
        self._showSelection()


# ============================================================
# Class: TransfersDetailsDialog
# Purpose: Modeless popup listing all transfer tasks.
#          Safe to close — operations continue in background.
# ============================================================
class TransfersDetailsDialog(QDialog):

    def __init__(self, queue: FileOperationQueue, parent=None):
        super().__init__(parent)
        self._queue = queue
        self._rows = {}
        self._row_statuses = {}
        self._issue_dialogs = {}
        self.setWindowTitle("File Transfers")
        self.setWindowFlags(
            self.windowFlags() & ~Qt.WindowContextHelpButtonHint
        )
        self.setMinimumWidth(520)
        self.setMinimumHeight(280)
        self._initUI()
        self._rebuildRows()

    def _initUI(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        self._list_container = QWidget()
        self._list_layout = QVBoxLayout(self._list_container)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(6)
        self._list_layout.addStretch(1)
        scroll.setWidget(self._list_container)
        layout.addWidget(scroll, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self._clear_btn = QPushButton("Clear completed")
        self._clear_btn.clicked.connect(self._onClearCompleted)
        btn_row.addWidget(self._clear_btn)
        layout.addLayout(btn_row)

    def _rebuildRows(self):
        for row in self._rows.values():
            row.setParent(None)
            row.deleteLater()
        self._rows.clear()
        self._row_statuses.clear()

        while self._list_layout.count() > 1:
            item = self._list_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        for task in self._orderedTasks():
            row = _TaskRowWidget(task, self._list_container)
            row.cancelRequested.connect(self._queue.cancelTask)
            row.reviewRequested.connect(self._showIssues)
            self._rows[task.id] = row
            self._row_statuses[task.id] = task.status
            self._list_layout.insertWidget(self._list_layout.count() - 1, row)

        self._clear_btn.setEnabled(
            any(
                t.status not in (STATUS_RUNNING, STATUS_PENDING) and not t.issues
                for t in self._queue.tasks()
            )
        )

    def _orderedTasks(self):
        rank = {STATUS_RUNNING: 0, STATUS_PENDING: 1}
        return sorted(self._queue.tasks(), key=lambda task: rank.get(task.status, 2))

    def _reorderRows(self):
        for index, task in enumerate(self._orderedTasks()):
            row = self._rows.get(task.id)
            if row:
                self._list_layout.removeWidget(row)
                self._list_layout.insertWidget(index, row)
        self._clear_btn.setEnabled(any(
            t.status not in (STATUS_RUNNING, STATUS_PENDING) and not t.issues
            for t in self._queue.tasks()))

    def onTaskAdded(self, task):
        row = _TaskRowWidget(task, self._list_container)
        row.cancelRequested.connect(self._queue.cancelTask)
        row.reviewRequested.connect(self._showIssues)
        self._rows[task.id] = row
        self._row_statuses[task.id] = task.status
        self._list_layout.insertWidget(self._list_layout.count() - 1, row)
        self._reorderRows()

    def onTaskUpdated(self, task):
        row = self._rows.get(task.id)
        if row:
            row.updateTask(task)
        if self._row_statuses.get(task.id) != task.status:
            self._row_statuses[task.id] = task.status
            self._reorderRows()
        else:
            self._clear_btn.setEnabled(any(
                t.status not in (STATUS_RUNNING, STATUS_PENDING) and not t.issues
                for t in self._queue.tasks()))

    def onTaskFinished(self, task, success, message):
        row = self._rows.get(task.id)
        if row:
            row.updateTask(task)
        self._reorderRows()

    def _onClearCompleted(self):
        self._queue.clearCompleted()
        self._rebuildRows()
        if not self._queue.tasks():
            self._clear_btn.setEnabled(False)

    def _showIssues(self, task_id):
        task = next((item for item in self._queue.tasks() if item.id == task_id), None)
        if not task or not task.issues:
            return
        dialog = self._issue_dialogs.get(task_id)
        if dialog is None:
            dialog = TransferIssuesDialog(self._queue, task, self)
            self._issue_dialogs[task_id] = dialog
            dialog.destroyed.connect(lambda: self._issue_dialogs.pop(task_id, None))
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def closeEvent(self, event):
        """Closing is safe — queue keeps running."""
        event.accept()

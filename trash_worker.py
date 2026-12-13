"""Background Recycle Bin operations with retryable failures."""
import os

from PyQt5.QtCore import QThread, pyqtSignal


class TrashWorker(QThread):
    progressChanged = pyqtSignal(int, str, str)
    operationFinished = pyqtSignal(bool, str)
    errorOccurred = pyqtSignal(str, str)

    def __init__(self, paths, parent=None):
        super().__init__(parent)
        self.paths = list(paths)
        self.cancelled = False
        self.result = None
        self.completed_pairs = []

    def cancel(self):
        self.cancelled = True

    def run(self):
        issues = []
        completed = 0
        for index, path in enumerate(self.paths):
            if self.cancelled:
                break
            self.progressChanged.emit(int(index * 100 / max(1, len(self.paths))),
                                      path, f'{completed:,} items sent to Trash')
            try:
                from send2trash import send2trash
                send2trash(path)
                completed += 1
            except ImportError:
                issues.append(dict(kind='error', source=path, destination='',
                                   error='Recycle Bin or Trash is unavailable. The original was kept.'))
            except Exception as exc:
                location = ('The original remains at its source.' if os.path.lexists(path)
                            else 'The original is no longer at its source. Check Trash.')
                issues.append(dict(kind='error', source=path, destination='',
                                   error=f'Could not complete the Trash operation. {location} {exc}'))
            self.completed_pairs.append((path, ''))
        self.result = dict(issues=issues, files=completed, folders=0, bytes=0,
                           cancelled=self.cancelled)
        status = 'Cancelled' if self.cancelled else ('Completed with issues' if issues else 'Completed')
        message = f'{status} · {completed:,} items sent to Trash · {len(issues):,} issues'
        self.operationFinished.emit(not self.cancelled and not issues, message)

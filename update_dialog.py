"""Show each version's origin and offer only the appropriate build actions."""
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout


class UpdateDialog(QDialog):
    def __init__(self, result, parent=None):
        super().__init__(parent)
        self.action = None
        self.setWindowTitle("Check for Updates")
        self.setMinimumWidth(470)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        headline = self._label(result.get("message") or "Could not check for updates.")
        headline.setObjectName("sectionLabel")
        layout.addWidget(headline)
        card = QFrame()
        card.setObjectName("updateVersions")
        grid = QGridLayout(card)
        grid.setContentsMargins(14, 12, 14, 12)
        grid.setVerticalSpacing(8)
        self.versions = {}
        for row, (caption, key) in enumerate((("Running version", "local"),
                                              ("Local source", "source_version"),
                                              ("GitHub", "remote"))):
            grid.addWidget(QLabel(caption), row, 0)
            version = result.get(key)
            value = self._label("v" + version if version else "Unavailable")
            value.setObjectName("sectionLabel")
            value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.versions[key] = value
            grid.addWidget(value, row, 1)
        layout.addWidget(card)
        for warning in (result.get("remote_error"), result.get("blocked")):
            if warning:
                layout.addWidget(self._label(warning))
        info = QGridLayout()
        info.setColumnStretch(1, 1)
        for row, (caption, value) in enumerate((
                ("Repository", f"{result.get('repository', '')} · {result.get('branch', '')}"),
                ("Project folder", result.get("repo_root") or "Not found"),
                ("Last checked", result.get("checked_at", "")))):
            label = QLabel(caption)
            label.setObjectName("cardHint")
            info.addWidget(label, row, 0, Qt.AlignTop)
            info.addWidget(self._label(value), row, 1)
        layout.addLayout(info)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        if result.get("can_rebuild"):
            self._button(buttons, "Rebuild local", "local")
        if result.get("can_update"):
            self._button(buttons, "Download and update", "remote")
        if result.get("status") == "update_available":
            self._button(buttons, "Skip this version", "skip")
        buttons.addStretch()
        self._button(buttons, "Check again", "retry")
        close = QPushButton("Close")
        close.setDefault(True)
        close.clicked.connect(self.reject)
        buttons.addWidget(close)

    @staticmethod
    def _label(text):
        label = QLabel()
        label.setTextFormat(Qt.PlainText)
        label.setText(text)
        label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        label.setWordWrap(True)
        return label

    def _button(self, layout, caption, action):
        button = QPushButton(caption)
        if action in ("local", "remote"):
            button.setObjectName("buildAction")
        button.setAutoDefault(False)
        button.clicked.connect(lambda: self._choose(action))
        layout.addWidget(button)

    def _choose(self, action):
        self.action = action
        self.accept()

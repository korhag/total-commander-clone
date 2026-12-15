"""
Waypane - Libraries Panel
Sidebar for the active library: roots, field filters, and matching folders.
"""

from functools import partial

from PyQt5.QtCore import Qt, pyqtSignal, QSignalBlocker, QEvent, QItemSelectionModel
from PyQt5.QtGui import QPainter, QPen, QPalette, QColor
from PyQt5.QtWidgets import (
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QCheckBox, QStyle, QStyleOptionButton, QApplication,
    QMenu, QPushButton, QScrollArea, QTreeWidget, QTreeWidgetItem, QTabWidget, QComboBox,
    QVBoxLayout, QWidget, QSplitter, QAbstractItemView, QToolButton, QSizePolicy,
)

from library_manager import foldText, matchesFolderFilters, valueKey


ROLE_ITEM_TYPE = Qt.UserRole
ROLE_LIBRARY_ID = Qt.UserRole + 1
ROLE_ROOT_ID = Qt.UserRole + 2
ROLE_PATH = Qt.UserRole + 3
ROLE_CONNECTION = Qt.UserRole + 4
CONNECTION_LABELS = {"unverified": "Unverified", "conflict": "Marker conflict",
                     "local": "This computer", "offline": "Offline", "checking": "Checking…"}


class _ValueCheck(QCheckBox):
    """Keep a visible check mark even in themes with solid filled indicators."""

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        super().paintEvent(event)
        colors = getattr(QApplication.instance(), "_theme_colors", None)
        if not colors or not self.isChecked():
            return
        option = QStyleOptionButton()
        self.initStyleOption(option)
        rect = self.style().subElementRect(QStyle.SE_CheckBoxIndicator, option, self)
        ink = Qt.black if QColor(colors["active_border"]).lightness() > 130 else Qt.white
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(ink, 2, Qt.SolidLine, Qt.RoundCap))
        x, y = rect.center().x(), rect.center().y()
        painter.drawLine(x - 4, y, x - 1, y + 3)
        painter.drawLine(x - 1, y + 3, x + 5, y - 3)


class _MaximizeButton(QToolButton):
    """Draw the corners with the active theme's text color."""
    restoring = False

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setPen(QPen(self.palette().color(QPalette.ButtonText), 1.5))
        painter.translate(self.rect().center())
        if self.restoring:
            painter.drawRect(-6, -3, 9, 9)
            painter.drawLine(-3, -6, 6, -6)
            painter.drawLine(6, -6, 6, 3)
        else:
            for _ in range(4):
                painter.drawLine(-6, -2, -6, -6)
                painter.drawLine(-6, -6, -2, -6)
                painter.rotate(90)


class _FieldFilterRow(QWidget):
    """Browse known values locally. Commit partial matches explicitly."""
    changed = pyqtSignal()
    menuRequested = pyqtSignal(str, object)
    expansionChanged = pyqtSignal(str, bool)
    PAGE = 8

    def __init__(self, field, values, counts, state, expanded, parent):
        super().__init__(parent)
        self._field_id = field["id"]
        self._field_name = field["name"]
        self._values = values
        self._counts = counts
        self._limit = self.PAGE
        self._checked = {valueKey(v): v for v in values if valueKey(v) in state.get("checked", ())}
        self._terms = state.get("terms", [])
        self.setObjectName(f"fieldFilterRow:{self._field_id}")
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 3, 0, 3)
        box.setSpacing(2)
        title = QHBoxLayout()
        title.setSpacing(4)
        self._toggle = QToolButton()
        self._toggle.setObjectName("libraryFieldToggle")
        self._toggle.setCheckable(True)
        self._toggle.setChecked(expanded)
        self._toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._toggle.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._toggle.setText(self._field_name.replace("&", "&&"))
        self._toggle.setToolTip(self._field_name)
        self._toggle.setContextMenuPolicy(Qt.CustomContextMenu)
        self._toggle.customContextMenuRequested.connect(self._emitMenu)
        title.addWidget(self._toggle, 1)
        self._count = QLabel()
        title.addWidget(self._count)
        options = QToolButton()
        options.setText("⋯")
        options.setToolTip("Manage values, rename or delete this field")
        options.setAccessibleName("Manage " + self._field_name)
        options.clicked.connect(lambda: self.menuRequested.emit(self._field_id, options.mapToGlobal(options.rect().bottomLeft())))
        title.addWidget(options)
        box.addLayout(title)

        self._body = QWidget()
        body = QVBoxLayout(self._body)
        body.setContentsMargins(14, 0, 2, 2)
        body.setSpacing(2)
        self._edit = QLineEdit(state.get("draft", ""))
        self._edit.setObjectName(f"fieldFilterEdit:{self._field_id}")
        self._edit.setClearButtonEnabled(True)
        self._edit.setPlaceholderText("Find a value…" if values else "Contains…")
        self._edit.setToolTip("Search this list. Press Enter to match part of a value.")
        self._contains = QToolButton()
        self._contains.setText("Contains")
        self._contains.setToolTip("Filter folders containing this text")
        self._contains.clicked.connect(self._onCommit)
        search = QHBoxLayout()
        search.addWidget(self._edit)
        search.addWidget(self._contains)
        self._choices = QVBoxLayout()
        if len(values) > 4:
            body.addLayout(search)
        body.addLayout(self._choices)
        if len(values) <= 4:
            body.addLayout(search)
        box.addWidget(self._body)
        self._toggle.toggled.connect(self._expand)
        self._edit.textChanged.connect(self._search)
        self._edit.returnPressed.connect(self._onCommit)
        self._edit.textEdited.connect(self._liveText)
        self._refreshTitle()
        self._body.setVisible(expanded)
        if expanded:
            self._drawChoices()

    def fieldId(self):
        return self._field_id

    def fieldName(self):
        return self._field_name

    def state(self):
        return dict(checked=set(self._checked), terms=list(self._terms), draft=self._edit.text())

    def termsForFilter(self):
        terms = list(self._terms)
        draft = self._edit.text().strip()
        if not self._values and draft and draft not in terms:
            terms.append(draft)
        return terms

    def checkedValues(self):
        return self._checked

    def _expand(self, expanded):
        self._body.setVisible(expanded)
        self._refreshTitle()
        if expanded:
            self._drawChoices()
        self.expansionChanged.emit(self._field_id, expanded)

    def _refreshTitle(self):
        self._toggle.setArrowType(Qt.DownArrow if self._toggle.isChecked() else Qt.RightArrow)
        active = len(self._checked) + len(self.termsForFilter())
        n = len(self._values)
        self._count.setText(f"{active} active" if active else f"{n} value" + ("" if n == 1 else "s"))

    def _liveText(self, text):
        if not self._values:
            self._refreshTitle()
            self.changed.emit()

    def _search(self, text):
        self._limit = self.PAGE
        self._drawChoices()

    def _drawChoices(self):
        while self._choices.count():
            widget = self._choices.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        query = valueKey(self._edit.text())
        self._contains.setVisible(bool(query and self._values))
        matches = [v for v in self._values if not query or query in valueKey(v)]
        if not matches:
            hint = QLabel("No matching values" if self._values else "No saved values yet")
            self._choices.addWidget(hint)
        for value in matches[:self._limit]:
            key = valueKey(value)
            usage = self._counts.get(key, 0)
            line = QWidget()
            layout = QHBoxLayout(line)
            layout.setContentsMargins(0, 0, 0, 0)
            check = _ValueCheck(value.replace("&", "&&"))
            check.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            check.setToolTip(f"{value} · {usage} saved folder" + ("" if usage == 1 else "s"))
            check.setChecked(key in self._checked)
            check.toggled.connect(partial(self._check, value))
            layout.addWidget(check, 1)
            layout.addWidget(QLabel(str(usage)))
            self._choices.addWidget(line)
        if len(matches) > self._limit:
            more = QToolButton()
            more.setText(f"Show more ({len(matches) - self._limit})")
            more.clicked.connect(self._showMore)
            self._choices.addWidget(more)

    def _showMore(self):
        self._limit += self.PAGE
        self._drawChoices()

    def _check(self, value, checked):
        if checked:
            self._checked[valueKey(value)] = value
        else:
            self._checked.pop(valueKey(value), None)
        self._refreshTitle()
        self.changed.emit()

    def clearFilter(self):
        self._terms.clear()
        self._checked.clear()
        with QSignalBlocker(self._edit):
            self._edit.clear()
        self._refreshTitle()
        if self._toggle.isChecked():
            self._drawChoices()
        self.changed.emit()

    def _emitMenu(self, pos):
        widget = self.sender() if self.sender() is not None else self
        self.menuRequested.emit(self._field_id, widget.mapToGlobal(pos))

    def _onCommit(self):
        text = self._edit.text().strip()
        if not text:
            return
        if foldText(text) not in {foldText(term) for term in self._terms}:
            self._terms.append(text)
        self._edit.clear()
        self._refreshTitle()
        self.changed.emit()

    def removeFilter(self, text, exact):
        if exact:
            self._checked.pop(valueKey(text), None)
            self._drawChoices()
        else:
            self._terms = [t for t in self._terms if t != text]
            if not self._values and self._edit.text().strip() == text:
                self._edit.clear()
        self._refreshTitle()
        self.changed.emit()


# ------------------------------------------------------------
# Class: LibrariesPanel
# Purpose: Active library, its roots, a field filter, and the
#          folders that match. Signals ask the main window to
#          change saved data.
# ------------------------------------------------------------
class LibrariesPanel(QWidget):

    activeLibraryChanged = pyqtSignal(str)
    locationRequested = pyqtSignal(str, str, str, str)
    confirmRequested = pyqtSignal(str, str)
    markerRequested = pyqtSignal(str, str)
    addLibraryRequested = pyqtSignal()
    addRootRequested = pyqtSignal()
    scanLibrariesRequested = pyqtSignal()
    importLibraryRequested = pyqtSignal()
    exportLibraryRequested = pyqtSignal(str)
    renameLibraryRequested = pyqtSignal(str)
    deleteLibraryRequested = pyqtSignal(str)
    renameRootRequested = pyqtSignal(str, str)
    locateRootRequested = pyqtSignal(str, str)
    removeRootRequested = pyqtSignal(str, str)
    editFieldsRequested = pyqtSignal(list)
    selectionRequested = pyqtSignal(list)
    manageRequested = pyqtSignal(str)
    splitRequested = pyqtSignal()
    expandRequested = pyqtSignal()
    maximizeRequested = pyqtSignal()
    createFieldRequested = pyqtSignal()
    renameFieldRequested = pyqtSignal(str)
    deleteFieldRequested = pyqtSignal(str)

    # --------------------------------------------------------
    # Method: __init__
    # --------------------------------------------------------
    def __init__(self, parent=None):
        super().__init__(parent)
        self._libraries = []
        self._folders = []
        self._fields = []
        self._suggestions = {}
        self._rows = []
        self._selected_library_id = ""
        self._other_pane_available = True

        self._filter_memory = {}
        self._expanded = {}
        self._updating = False
        self._sections = {key: QWidget() for key in ("tree", "filters", "results")}
        self._tabs = QTabWidget()
        self._tabs.setObjectName("libraryTabs")
        self._tabs.setDocumentMode(True)
        self._splitter = QSplitter(Qt.Vertical)
        self._splitter.setChildrenCollapsible(False)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._splitter)
        self.groupSections()
        layout = QVBoxLayout(self._sections["tree"])
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        self._split = self._toolButton("Split panels", "Open the Library workspace", self.splitRequested.emit)

        first_row = QHBoxLayout()
        first_row.setSpacing(4)
        self._btn_add_library = self._toolButton(
            "Add library",
            "Add library\n\nCreate a library. Roots and fields belong to it.",
            self.addLibraryRequested.emit,
        )
        self._btn_add_root = self._toolButton(
            "Add root",
            "Add root\n\nAdd a folder to the active library.",
            self.addRootRequested.emit,
        )
        first_row.addWidget(self._btn_add_library)
        first_row.addWidget(self._btn_add_root)
        first_row.addStretch()
        layout.addLayout(first_row)

        self._btn_scan = self._toolButton("Scan", "Find moved roots and check availability",
                                           self.scanLibrariesRequested.emit)
        more = QToolButton()
        more.setText("More")
        more.setPopupMode(QToolButton.InstantPopup)
        self._more = QMenu(more)
        self._more.addAction("Import library…", self.importLibraryRequested.emit)
        self._export = self._more.addAction("Export library…", lambda: self.exportLibraryRequested.emit(self._selected_library_id))
        more.setMenu(self._more)
        actions = QHBoxLayout()
        actions.addWidget(self._btn_scan)
        actions.addWidget(more)
        actions.addStretch()
        layout.addLayout(actions)

        self._tree = QTreeWidget()
        self._tree.setObjectName("libraryTree")
        self._tree.setHeaderHidden(True)
        self._tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._onTreeMenu)
        self._tree.currentItemChanged.connect(self._rootActions)
        self._tree.itemClicked.connect(self._clickTree)
        self._tree.installEventFilter(self)
        self._tree.setMinimumHeight(45)
        layout.addWidget(self._tree, 1)
        self._root_notice = self._locationBar(layout)

        layout = QVBoxLayout(self._sections["filters"])
        layout.setContentsMargins(4, 4, 4, 4)
        self._picker = QComboBox()
        self._picker.setAccessibleName("Active library")
        self._picker.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._picker.activated.connect(lambda index: self._setActiveLibrary(self._picker.itemData(index)))
        library_line = QHBoxLayout()
        library_line.addWidget(self._picker, 1)
        library_line.addWidget(self._split)
        layout.addLayout(library_line)
        self._fields_label = QLabel("Fields")
        self._fields_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        line = QHBoxLayout()
        line.addWidget(self._fields_label, 1)
        self._new = self._toolButton("+ Field", "Create a field", self.createFieldRequested.emit)
        line.addWidget(self._new)
        layout.addLayout(line)

        self._field_search = QLineEdit()
        self._field_search.setObjectName("libraryFieldSearch")
        self._field_search.setPlaceholderText("Search fields")
        self._field_search.textChanged.connect(self._applyFieldSearch)
        layout.addWidget(self._field_search)

        self._fields_host = QWidget()
        self._fields_host.setContextMenuPolicy(Qt.CustomContextMenu)
        self._fields_host.customContextMenuRequested.connect(self._onFieldsBackgroundMenu)
        self._fields_layout = QVBoxLayout(self._fields_host)
        self._fields_layout.setContentsMargins(0, 0, 0, 0)
        self._fields_layout.setSpacing(0)
        self._fields_layout.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self._fields_host)
        layout.addWidget(scroll, 1)

        layout = QVBoxLayout(self._sections["results"])
        layout.setContentsMargins(4, 4, 4, 4)
        self._results_label = QLabel("Saved folders")
        self._results_label.setTextFormat(Qt.PlainText)
        self._results_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._results_label.setWordWrap(True)
        self._results_label.setCursor(Qt.OpenHandCursor)
        self._results_label.setToolTip("Drag to move results. Double-click to maximize or restore.")
        self._results_label.setStyleSheet("font-weight: bold;")
        line = QHBoxLayout()
        line.addWidget(self._results_label, 1)
        self._expand = self._toolButton("Expand", "Open a full-height results column", self.expandRequested.emit)
        line.addWidget(self._expand)
        self._maximize = _MaximizeButton()
        self._maximize.setMinimumSize(26, 26)
        self._maximize.clicked.connect(self.maximizeRequested.emit)
        line.addWidget(self._maximize)
        self.setResultsMode(False, False, False)
        layout.addLayout(line)
        self._offline = QLabel()
        self._offline.setWordWrap(True)
        self._offline.hide()
        layout.addWidget(self._offline)
        search = QHBoxLayout()
        self._edit_button = self._toolButton("Edit Fields", "Edit selected folders", self._editSelected)
        self._edit_button.setEnabled(False)
        self._query = QLineEdit()
        self._query.setClearButtonEnabled(True)
        self._query.setPlaceholderText("Search folders or paths")
        self._query.textChanged.connect(self._rebuildResults)
        search.addWidget(self._query, 1)
        search.addWidget(self._edit_button)
        layout.addLayout(search)
        self._summary = QWidget()
        self._summary_layout = QHBoxLayout(self._summary)
        self._summary_layout.setContentsMargins(0, 0, 0, 0)
        self._terms = QListWidget()
        self._terms.setObjectName("libraryFilterSummary")
        self._terms.setFlow(QListWidget.LeftToRight)
        self._terms.setMinimumWidth(0)
        self._terms.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self._terms.setFixedHeight(self.fontMetrics().height() + 34)
        self._terms.itemClicked.connect(self._dropTerm)
        self._terms.itemActivated.connect(self._dropTerm)
        self._terms.setToolTip("Match any value within each field and all fields together. Select a filter to remove it.")
        self._summary_layout.addWidget(self._terms)
        self._summary_layout.addWidget(self._toolButton("Clear all", "Clear folder and field filters", self._clearAll))
        layout.addWidget(self._summary)
        self._summary.hide()
        self._empty = QLabel()
        self._empty.setWordWrap(True)
        layout.addWidget(self._empty)
        self._empty.hide()

        self._results_list = QListWidget()
        self._results_list.setObjectName("libraryResults")
        self._results_list.setSpacing(3)
        self._results_list.setAlternatingRowColors(True)
        self._results_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._results_list.setTextElideMode(Qt.ElideMiddle)
        self._results_list.setWordWrap(True)
        self._results_list.setResizeMode(QListWidget.Adjust)
        self._results_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self._results_list.customContextMenuRequested.connect(self._onResultMenu)
        self._results_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self._results_list.installEventFilter(self)
        self._results_list.itemSelectionChanged.connect(self._selectionChanged)
        self._results_list.itemClicked.connect(self._clickResult)
        layout.addWidget(self._results_list, 1)
        self._result_notice = self._locationBar(layout)

    def setResultsMode(self, split, detached, maximized):
        self._expand.setVisible(not maximized)
        self._expand.setText("Sidebar" if detached and not split else "Expand")
        self._expand.setToolTip("Return results to the sidebar" if detached and not split
                                else "Open a full-height results column")
        self._maximize.restoring = maximized
        self._maximize.update()
        tip = "Restore layout (Esc)" if maximized else "Maximize results"
        self._maximize.setToolTip(tip)
        self._maximize.setAccessibleName(tip)
        self._results_label.setCursor(Qt.ArrowCursor if maximized else Qt.OpenHandCursor)

    def groupSections(self):
        self._splitter.addWidget(self._tabs)
        for key, title in (("filters", "Filters"), ("tree", "Roots")):
            self._tabs.addTab(self._sections[key], title)
        self._tabs.setCurrentIndex(0)
        self._tabs.show()
        self._splitter.addWidget(self._sections["results"])
        self._sections["results"].show()
        self._splitter.setSizes([420, 340])

    def expansionState(self):
        return self._expanded

    def restoreExpansion(self, expanded):
        self._expanded = {lid: dict(items) for lid, items in expanded.items()
                          if isinstance(items, dict)} if isinstance(expanded, dict) else {}

    def setData(self, libraries, folders, fields, suggestions=None, selected_library_id="", counts=None):
        self._updating = True
        previous = {row.fieldId(): row.state() for row in self._rows}
        self._counts = counts or {}
        self._libraries = libraries or []
        self._folders = folders or []
        self._fields = fields or []
        self._suggestions = suggestions or {}

        available = {library.get("id", "") for library in self._libraries}
        chosen = selected_library_id if selected_library_id in available else ""
        if not chosen and self._libraries:
            chosen = self._libraries[0].get("id", "")
        changed = chosen != self._selected_library_id
        if changed:
            self._filter_memory[self._selected_library_id] = (previous, self._query.text())
            previous, query = self._filter_memory.get(chosen, ({}, ""))
            self._query.setText(query)
            self._field_search.clear()
        self._selected_library_id = chosen
        self._picker.clear()
        for library in self._libraries:
            self._picker.addItem(library.get("name", "Library"), library["id"])
        if not chosen:
            self._picker.addItem("No library")
        self._picker.setEnabled(bool(chosen))
        self._picker.setCurrentIndex(max(0, self._picker.findData(chosen)))
        self._picker.setToolTip(self._picker.currentText() + " · Change active library")
        self._new.setEnabled(bool(chosen))
        self._export.setEnabled(bool(chosen))

        self._rebuildTree()
        self._rebuildFieldRows(previous)
        self._updating = False
        self._rebuildResults()
        if changed:
            self.activeLibraryChanged.emit(chosen)

    def valueChoices(self):
        return self._suggestions

    def selectedLibraryId(self):
        return self._selected_library_id

    def setOtherPaneAvailable(self, available):
        self._other_pane_available = available

    def setScanning(self, scanning):
        self._btn_scan.setEnabled(not scanning)
        self._btn_scan.setText("Scanning…" if scanning else "Scan")

    def _toolButton(self, text, tip, callback):
        button = QPushButton(text)
        button.setObjectName("bookmarksToolButton")
        button.setToolTip(tip)
        button.clicked.connect(callback)
        return button

    # --------------------------------------------------------
    # Method: _rebuildTree
    # Purpose: Libraries and their roots. The active library is bold.
    # --------------------------------------------------------
    def _rebuildTree(self):
        self._tree.blockSignals(True)
        expanded = {self._tree.topLevelItem(i).data(0, ROLE_LIBRARY_ID): self._tree.topLevelItem(i).isExpanded()
                    for i in range(self._tree.topLevelItemCount())}
        old = self._tree.currentItem()
        root_id = old.data(0, ROLE_ROOT_ID) if old else None
        self._tree.clear()
        current = None
        for library in self._libraries:
            library_id = library.get("id", "")
            root_count = len(library.get("roots", []))
            noun = "root" if root_count == 1 else "roots"
            library_item = QTreeWidgetItem([f"{library.get('name', 'Library')} · {root_count} {noun}"])
            library_item.setData(0, ROLE_ITEM_TYPE, "library")
            library_item.setData(0, ROLE_LIBRARY_ID, library_id)
            font = library_item.font(0)
            font.setBold(library_id == self._selected_library_id)
            library_item.setFont(0, font)
            self._tree.addTopLevelItem(library_item)
            library_item.setExpanded(expanded.get(library_id, True))
            if library_id == self._selected_library_id:
                current = library_item

            for root in library.get("roots", []):
                state = root.get("connection", "connected" if root.get("is_available") else "offline")
                suffix = f"  ·  {CONNECTION_LABELS[state]}" if state in CONNECTION_LABELS else ""
                root_item = QTreeWidgetItem([f"{root.get('name', 'Root')}{suffix}"])
                root_item.setData(0, ROLE_ITEM_TYPE, "root")
                root_item.setData(0, ROLE_LIBRARY_ID, library_id)
                root_item.setData(0, ROLE_ROOT_ID, root.get("id", ""))
                root_item.setData(0, ROLE_PATH, root.get("path", ""))
                root_item.setData(0, ROLE_CONNECTION, state)
                tip = root.get("path") or root.get("last_seen_path") or ""
                root_item.setToolTip(0, tip)
                library_item.addChild(root_item)
                if root_id == root.get("id") and library_id == self._selected_library_id:
                    current = root_item

        if current is not None:
            self._tree.setCurrentItem(current)
        self._tree.blockSignals(False)
        self._rootActions()

    # --------------------------------------------------------
    # Method: _rebuildFieldRows
    # --------------------------------------------------------
    def _rebuildFieldRows(self, previous):
        while self._fields_layout.count():
            item = self._fields_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self._rows = []

        self._fields_label.setText("Fields")

        if not self._fields:
            hint = "Open Roots to add or import a library." if not self._selected_library_id else "Use + Field to create your first field."
            label = QLabel(hint)
            label.setWordWrap(True)
            self._fields_layout.addWidget(label)
        else:
            expanded = self._expanded.setdefault(self._selected_library_id, {})
            populated = next((f["id"] for f in self._fields if self._suggestions.get(f["id"])), None)
            if not expanded and populated:
                expanded[populated] = True
            for field in self._fields:
                field_id = field["id"]
                row = _FieldFilterRow(
                    field, self._suggestions.get(field_id, []), self._counts.get(field_id, {}),
                    previous.get(field_id, {}), expanded.get(field_id) is True, self._fields_host,
                )
                row.expansionChanged.connect(expanded.__setitem__)
                row.changed.connect(self._rebuildResults)
                row.menuRequested.connect(self._onFieldMenu)
                self._fields_layout.addWidget(row)
                self._rows.append(row)
        self._fields_layout.addStretch(1)
        self._applyFieldSearch()

    def _applyFieldSearch(self):
        query = foldText(self._field_search.text())
        for row in self._rows:
            row.setVisible(not query or query in foldText(row.fieldName()))

    # --------------------------------------------------------
    # Method: _rebuildResults
    # Purpose: Folders in the active library that match the
    #          field terms currently on screen.
    # --------------------------------------------------------
    def _rebuildResults(self):
        if self._updating:
            return
        filters, exact = {}, {}
        self._terms.clear()
        for row in self._rows:
            fid = row.fieldId()
            terms = row.termsForFilter()
            choices = row.checkedValues()
            if terms:
                filters[fid] = terms
            if choices:
                exact[fid] = set(choices)
            for is_exact, values in ((True, choices.values()), (False, terms)):
                for term in values:
                    op = "·" if is_exact else "contains"
                    item = QListWidgetItem(f"{row.fieldName()} {op} {term}  ×")
                    item.setData(Qt.UserRole, (row, term, is_exact))
                    self._terms.addItem(item)
        query = foldText(self._query.text().strip())
        filtered = bool(filters or exact or query)
        self._summary.setVisible(filtered)
        self._terms.setVisible(bool(filters or exact))
        offline = 0
        view = self._results_list
        selected = {self._key(i.data(Qt.UserRole)) for i in view.selectedItems()}
        current = self._key(view.currentItem().data(Qt.UserRole)) if view.currentItem() else None
        scroll = view.verticalScrollBar()
        position = scroll.value()
        view.blockSignals(True)
        view.clear()
        for folder in self._folders:
            if query and not any(query in foldText(folder.get(k)) for k in
                                 ("display_name", "relative_path", "resolved_path", "root_name")):
                continue
            if not matchesFolderFilters(folder.get("field_map") or {}, filters, exact):
                continue
            offline += not folder.get("is_available")
            item = QListWidgetItem(self._resultLabel(folder))
            item.setData(Qt.UserRole, folder)
            item.setToolTip(self._resultTip(folder))
            view.addItem(item)
            key = self._key(folder)
            item.setSelected(key in selected)
            if key == current:
                view.setCurrentItem(item, QItemSelectionModel.NoUpdate)
        view.blockSignals(False)
        view.doItemsLayout()
        scroll.setValue(position)
        self._edit_button.setEnabled(bool(self._paths()))
        self._resultActions()
        total = len(self._folders)
        name = self._libraryName(self._selected_library_id)
        caption = (f"{view.count()} of {total} folders" if filtered else
                   f"All saved folders ({total})")
        self._results_label.setText(f"{name} · {caption}" if self._selected_library_id else "Saved folders")
        self._offline.setText(f"{offline} offline · Select a folder to retry")
        self._offline.setVisible(bool(offline))
        self._empty.setVisible(not view.count())
        view.setVisible(bool(view.count()))
        active = next((lib for lib in self._libraries if lib["id"] == self._selected_library_id), {})
        if not active:
            hint = "Create a library or import one from More."
        elif not active.get("roots"):
            hint = "Add a root folder to start organizing projects."
        elif self._folders:
            hint = "No matches. Clear filters or try another search."
        else:
            hint = "Select folders in Files and choose Edit Fields. Scan checks saved locations."
        self._empty.setText(hint)

    @staticmethod
    def _key(folder):
        return (folder.get("library_id"), folder.get("root_id"), folder.get("relative_path"))

    def _dropTerm(self, item):
        row, term, exact = item.data(Qt.UserRole)
        row.removeFilter(term, exact)

    def _clearAll(self):
        self._updating = True
        self._query.clear()
        self._field_search.clear()
        for row in self._rows:
            row.clearFilter()
        self._updating = False
        self._rebuildResults()

    def _paths(self):
        records = [i.data(Qt.UserRole) for i in self._results_list.selectedItems()]
        paths = [r["resolved_path"] for r in records if r.get("is_available") and r.get("resolved_path")]
        self._edit_button.setToolTip(f"Edit {len(paths)} folders · {len(records) - len(paths)} offline"
                                   if records else "Select folders to edit their fields")
        return paths

    def _editSelected(self):
        paths = self._paths()
        if paths:
            self.editFieldsRequested.emit(paths)

    def _selectionChanged(self):
        paths = self._paths()
        self._edit_button.setEnabled(bool(paths))
        self._resultActions()
        if paths:
            self.selectionRequested.emit(paths)

    def _resultLabel(self, folder):
        name = folder.get("display_name") or "Folder"
        root = folder.get("root_name") or ""
        relative = folder.get("relative_path") or ""
        if relative == name:
            relative = ""
        if root and relative:
            place = f"{root} / {relative}"
        else:
            place = root or relative
        state = folder.get("connection")
        if not folder.get("is_available"):
            label = f"[missing folder]  {name}" if state and state != "offline" else f"[offline]  {name}"
        elif state in ("unverified", "conflict"):
            label = f"[{CONNECTION_LABELS[state]}]  {name}"
        else:
            label = name
        if place:
            label += "\n" + place
        details = "   ·   ".join(f"{f['name']}  {', '.join(f['values'])}" for f in folder.get("fields", []))
        return label + ("\n" + details if details else "")

    def _resultTip(self, folder):
        lines = []
        path = folder.get("resolved_path") or ""
        if path:
            lines.append(path)
        for field in folder.get("fields") or []:
            values = ", ".join(field.get("values") or [])
            lines.append(f"{field.get('name', '')}: {values}")
        note = (folder.get("note") or "").strip()
        if note:
            lines.append(note)
        if not folder.get("is_available"):
            lines.append("Offline")
        return "\n".join(lines)

    def _libraryName(self, library_id):
        for library in self._libraries:
            if library.get("id") == library_id:
                return library.get("name", "Library")
        return "Library"

    def _setActiveLibrary(self, library_id):
        if library_id and library_id != self._selected_library_id:
            self.activeLibraryChanged.emit(library_id)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            item = obj.currentItem()
            if item and not event.isAutoRepeat():
                if obj is self._tree:
                    self._clickTree(item)
                else:
                    self._clickResult(item)
            return True
        return super().eventFilter(obj, event)

    @staticmethod
    def _rootData(item):
        if not item or item.data(0, ROLE_ITEM_TYPE) != "root":
            return None
        state = item.data(0, ROLE_CONNECTION)
        return dict(library_id=item.data(0, ROLE_LIBRARY_ID), root_id=item.data(0, ROLE_ROOT_ID),
                    resolved_path=item.data(0, ROLE_PATH), relative_path="",
                    connection=state, is_available=state != "offline")

    def _clickTree(self, item, column=0):
        if QApplication.keyboardModifiers() & (Qt.ControlModifier | Qt.ShiftModifier):
            return
        data = self._rootData(item)
        lid = item.data(0, ROLE_LIBRARY_ID)
        self._setActiveLibrary(lid)
        if data and lid == self._selected_library_id:
            self._open(data)

    def _clickResult(self, item):
        if not QApplication.keyboardModifiers() & (Qt.ControlModifier | Qt.ShiftModifier):
            self._open(item.data(Qt.UserRole))

    def _open(self, data, mode="here"):
        self.locationRequested.emit(data["library_id"], data["root_id"], data["relative_path"], mode)

    def _locationBar(self, layout):
        bar = QWidget()
        box = QHBoxLayout(bar)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(2)
        bar.message = QLabel()
        bar.message.setWordWrap(True)
        box.addWidget(bar.message)
        bar.action = self._toolButton("", "", lambda: self._resolve(bar.data))
        box.addWidget(bar.action)
        layout.addWidget(bar)
        bar.hide()
        return bar

    def _rootActions(self):
        self._showNotice(self._root_notice, self._rootData(self._tree.currentItem()))

    def _resultActions(self):
        selected = self._results_list.selectedItems()
        self._showNotice(self._result_notice, selected[0].data(Qt.UserRole) if len(selected) == 1 else None)

    def _showNotice(self, bar, data):
        bar.data = data
        state = data.get("connection", "offline") if data else None
        if not data:
            bar.hide()
            return
        if not data.get("resolved_path"):
            message = "Choose the root folder."
            label = "Locate root…"
        elif not data.get("is_available"):
            message = "Root is offline." if state == "offline" else "Folder missing from this root."
            label = "Retry"
        elif state == "unverified":
            message = "Confirm to edit fields."
            label = "Confirm location"
        elif state == "conflict":
            message = "Marker conflict. Editing is blocked."
            label = "Locate root…"
        else:
            bar.hide()
            return
        bar.message.setText(message)
        bar.action.setText(label)
        bar.action.setToolTip(data.get("resolved_path", ""))
        bar.show()

    def _resolve(self, data):
        if not data.get("resolved_path"):
            self.locateRootRequested.emit(data["library_id"], data["root_id"])
        elif not data.get("is_available"):
            self._open(data)
        elif data.get("connection") == "unverified":
            self.confirmRequested.emit(data["library_id"], data["root_id"])
        else:
            self.locateRootRequested.emit(data["library_id"], data["root_id"])

    def _locationMenu(self, menu, data):
        path = data.get("resolved_path")
        lid, rid = data["library_id"], data["root_id"]
        menu.addAction("Open here" if data.get("is_available") else "Retry",
                       lambda: self._open(data)).setEnabled(bool(path))
        menu.addAction("Open in new tab", lambda: self._open(data, "tab")).setEnabled(bool(path))
        other = menu.addAction("Open in other pane", lambda: self._open(data, "other"))
        other.setEnabled(bool(path and self._other_pane_available))
        menu.addAction("Copy path", lambda: QApplication.clipboard().setText(path)).setEnabled(bool(path))
        menu.addSeparator()
        if data.get("connection") == "unverified":
            menu.addAction("Confirm location…", lambda: self.confirmRequested.emit(lid, rid))
        if data.get("connection") in ("unverified", "local"):
            menu.addAction("Create shared marker…", lambda: self.markerRequested.emit(lid, rid))
        menu.addAction("Locate root…", lambda: self.locateRootRequested.emit(lid, rid))

    def _onTreeMenu(self, pos):
        item = self._tree.itemAt(pos)
        menu = QMenu(self)
        if item is None:
            menu.addAction("New library", self.addLibraryRequested.emit)
            menu.addAction("Import library", self.importLibraryRequested.emit)
            menu.exec_(self._tree.viewport().mapToGlobal(pos))
            menu.deleteLater()
            return

        item_type = item.data(0, ROLE_ITEM_TYPE)
        library_id = item.data(0, ROLE_LIBRARY_ID) or ""
        if item_type == "library":
            menu.addAction("Rename", lambda: self.renameLibraryRequested.emit(library_id))
            menu.addAction("Export", lambda: self.exportLibraryRequested.emit(library_id))
            menu.addAction("Delete", lambda: self.deleteLibraryRequested.emit(library_id))
        elif item_type == "root":
            root_id = item.data(0, ROLE_ROOT_ID) or ""
            self._locationMenu(menu, self._rootData(item))
            menu.addAction("Rename", lambda: self.renameRootRequested.emit(library_id, root_id))
            menu.addAction(
                "Remove from library",
                lambda: self.removeRootRequested.emit(library_id, root_id),
            )
        menu.exec_(self._tree.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _onFieldMenu(self, field_id, global_pos):
        menu = QMenu(self)
        menu.addAction("Manage values…", lambda: self.manageRequested.emit(field_id))
        menu.addAction("Rename", lambda: self.renameFieldRequested.emit(field_id))
        menu.addAction("Delete", lambda: self.deleteFieldRequested.emit(field_id))
        menu.addAction("Clear filter", lambda: self._clearFieldFilter(field_id))
        menu.addSeparator()
        menu.addAction("New field", self.createFieldRequested.emit)
        menu.exec_(global_pos)

    def _onFieldsBackgroundMenu(self, pos):
        menu = QMenu(self)
        menu.addAction("New field", self.createFieldRequested.emit)
        menu.exec_(self._fields_host.mapToGlobal(pos))

    def _clearFieldFilter(self, field_id):
        for row in self._rows:
            if row.fieldId() == field_id:
                row.clearFilter()
                return

    def _onResultMenu(self, pos):
        item = self._results_list.itemAt(pos)
        if item is None:
            return
        folder = item.data(Qt.UserRole)
        menu = QMenu(self)
        self._locationMenu(menu, folder)
        if folder.get("is_available"):
            menu.addAction("Edit Fields…", self._editSelected)
        menu.exec_(self._results_list.viewport().mapToGlobal(pos))
        menu.deleteLater()

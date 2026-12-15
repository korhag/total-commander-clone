"""
Waypane - Libraries Panel
Sidebar for the active library: roots, field filters, and matching folders.
"""

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMenu, QPushButton, QScrollArea, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget, QSplitter, QAbstractItemView, QToolButton, QSizePolicy,
)

from library_dialogs import FoldingCompleter
from library_manager import foldText, matchesFolderFilters


ROLE_ITEM_TYPE = Qt.UserRole
ROLE_LIBRARY_ID = Qt.UserRole + 1
ROLE_ROOT_ID = Qt.UserRole + 2
ROLE_PATH = Qt.UserRole + 3


# ------------------------------------------------------------
# Class: _FieldFilterRow
# Purpose: One field in the middle panel. Typing filters live.
#          Enter, or a suggestion, keeps that text as a term.
# ------------------------------------------------------------
class _FieldFilterRow(QWidget):

    changed = pyqtSignal()
    menuRequested = pyqtSignal(str, object)

    def __init__(self, field, suggestions, terms, draft, parent=None):
        super().__init__(parent)
        self._field_id = field.get("id", "")
        self._field_name = field.get("name", "")
        self._terms = list(terms or [])
        self.setObjectName(f"fieldFilterRow:{self._field_id}")
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._emitMenu)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 4)
        layout.setSpacing(2)

        self._name = QLabel(self._field_name)
        self._name.setStyleSheet("font-weight: bold;")
        self._name.setContextMenuPolicy(Qt.CustomContextMenu)
        self._name.customContextMenuRequested.connect(self._emitMenu)
        self._name.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._name.setTextFormat(Qt.PlainText)
        self._name.setToolTip(self._field_name)
        options = QToolButton()
        options.setText("⋯")
        options.setToolTip("Manage values, rename or delete this field")
        options.setAccessibleName("Manage " + self._field_name)
        options.clicked.connect(lambda: self.menuRequested.emit(self._field_id, options.mapToGlobal(options.rect().bottomLeft())))
        title = QHBoxLayout()
        title.addWidget(self._name, 1)
        title.addWidget(options)
        layout.addLayout(title)

        self._edit = QLineEdit(draft or "")
        self._edit.setObjectName(f"fieldFilterEdit:{self._field_id}")
        self._edit.setPlaceholderText("Filter values")
        self._completer = FoldingCompleter(self._edit)
        self._edit.setCompleter(self._completer)
        self._completer.setOptions(suggestions or [])
        self._edit.textEdited.connect(self._onEdited)
        self._edit.returnPressed.connect(self._onCommit)
        self._completer.activated[str].connect(self._onPicked)
        picker = QToolButton()
        picker.setText("▾")
        picker.setToolTip("Browse existing values")
        picker.clicked.connect(self._browse)
        picker.setEnabled(bool(suggestions))
        line = QHBoxLayout()
        line.addWidget(self._edit)
        line.addWidget(picker)
        layout.addLayout(line)

        self._chips = QVBoxLayout()
        self._chips.setContentsMargins(0, 0, 0, 0)
        self._chips.setSpacing(2)
        layout.addLayout(self._chips)
        self._rebuildChips()

    def _browse(self):
        self._edit.setFocus()
        self._completer.setPrefix(self._edit.text())

    def fieldId(self):
        return self._field_id

    def fieldName(self):
        return self._field_name

    def committedTerms(self):
        return list(self._terms)

    def draft(self):
        return self._edit.text()

    def termsForFilter(self):
        terms = list(self._terms)
        typed = self._edit.text().strip()
        if typed and foldText(typed) not in {foldText(term) for term in terms}:
            terms.append(typed)
        return terms

    def clearFilter(self):
        self._terms = []
        self._edit.clear()
        self._rebuildChips()
        self.changed.emit()

    def _emitMenu(self, pos):
        widget = self.sender() if self.sender() is not None else self
        self.menuRequested.emit(self._field_id, widget.mapToGlobal(pos))

    def _onEdited(self, text):
        self._completer.setPrefix(text)
        self.changed.emit()

    def _onPicked(self, text):
        self._edit.setText(text)
        self._onCommit()

    def _onCommit(self):
        text = self._edit.text().strip()
        if not text:
            return
        if foldText(text) not in {foldText(term) for term in self._terms}:
            self._terms.append(text)
        self._edit.clear()
        self._rebuildChips()
        self.changed.emit()

    def _rebuildChips(self):
        while self._chips.count():
            item = self._chips.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        for term in self._terms:
            button = QPushButton(f"{term}  ×")
            button.setObjectName("bookmarksToolButton")
            button.setToolTip("Remove this filter")
            button.clicked.connect(lambda checked, value=term: self._removeTerm(value))
            self._chips.addWidget(button)

    def _removeTerm(self, term):
        self._terms = [item for item in self._terms if foldText(item) != foldText(term)]
        self._rebuildChips()
        self.changed.emit()


# ------------------------------------------------------------
# Class: LibrariesPanel
# Purpose: Active library, its roots, a field filter, and the
#          folders that match. Signals ask the main window to
#          change saved data.
# ------------------------------------------------------------
class LibrariesPanel(QWidget):

    activeLibraryChanged = pyqtSignal(str)
    navigateRequested = pyqtSignal(str)
    navigateOtherRequested = pyqtSignal(str)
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
    openTabRequested = pyqtSignal(str)
    manageRequested = pyqtSignal(str)
    splitRequested = pyqtSignal()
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
        self._updating = False
        self._sections = {key: QWidget() for key in ("tree", "filters", "results")}
        self._splitter = QSplitter(Qt.Vertical)
        self._splitter.setChildrenCollapsible(False)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._splitter)
        self.groupSections()
        layout = QVBoxLayout(self._sections["tree"])
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        title = QLabel("Libraries")
        title.setStyleSheet("font-weight: bold; font-size: 12px;")
        header = QHBoxLayout()
        self._title = title
        header.addWidget(title, 1)
        split = self._toolButton("Split panels", "Open the Library workspace", self.splitRequested.emit)
        self._split = split
        header.addWidget(split)
        layout.addLayout(header)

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
        self._tree.currentItemChanged.connect(self._onTreeClicked)
        self._tree.itemActivated.connect(self._onTreeDoubleClicked)
        self._tree.setMinimumHeight(45)
        layout.addWidget(self._tree, 1)

        layout = QVBoxLayout(self._sections["filters"])
        layout.setContentsMargins(4, 4, 4, 4)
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
        self._results_label = QLabel("Matching folders (0)")
        self._results_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        line = QHBoxLayout()
        line.addWidget(self._results_label, 1)
        self._edit_button = self._toolButton("Edit Fields", "Edit selected folders", self._editSelected)
        line.addWidget(self._edit_button)
        self._edit_button.setEnabled(False)
        layout.addLayout(line)
        self._query = QLineEdit()
        self._query.setClearButtonEnabled(True)
        self._query.setPlaceholderText("Search folders or paths")
        self._query.textChanged.connect(self._rebuildResults)
        layout.addWidget(self._query)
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
        self._results_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self._results_list.customContextMenuRequested.connect(self._onResultMenu)
        self._results_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self._results_list.itemActivated.connect(self._onResultDoubleClicked)
        self._results_list.itemSelectionChanged.connect(self._selectionChanged)
        self._results_list.itemClicked.connect(lambda item: self._selectionChanged())
        layout.addWidget(self._results_list, 1)

    # --------------------------------------------------------
    # Method: setData
    # Purpose: Show one library's roots, fields, and folders.
    #          Filter text the user already typed is kept.
    # --------------------------------------------------------
    def groupSections(self):
        for section in self._sections.values():
            self._splitter.addWidget(section)
            section.show()
        self._splitter.setSizes([220, 240, 300])

    def setData(self, libraries, folders, fields, suggestions=None, selected_library_id=""):
        self._updating = True
        previous_terms = {row.fieldId(): row.committedTerms() for row in self._rows}
        previous_drafts = {row.fieldId(): row.draft() for row in self._rows}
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
            self._filter_memory[self._selected_library_id] = (previous_terms, previous_drafts, self._query.text())
            previous_terms, previous_drafts, query = self._filter_memory.get(chosen, ({}, {}, ""))
            self._query.setText(query)
            self._field_search.clear()
        self._selected_library_id = chosen
        self._new.setEnabled(bool(chosen))
        self._export.setEnabled(bool(chosen))

        self._rebuildTree()
        self._rebuildFieldRows(previous_terms, previous_drafts)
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
            library_item = QTreeWidgetItem([f"{library.get('name', 'Library')} ({root_count})"])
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
                suffix = "" if root.get("is_available") else " [offline]"
                root_item = QTreeWidgetItem([f"{root.get('name', 'Root')}{suffix}"])
                root_item.setData(0, ROLE_ITEM_TYPE, "root")
                root_item.setData(0, ROLE_LIBRARY_ID, library_id)
                root_item.setData(0, ROLE_ROOT_ID, root.get("id", ""))
                root_item.setData(0, ROLE_PATH, root.get("path", "") if root.get("is_available") else "")
                tip = root.get("path") or root.get("last_seen_path") or ""
                root_item.setToolTip(0, tip)
                library_item.addChild(root_item)
                if root_id == root.get("id") and library_id == self._selected_library_id:
                    current = root_item

        if current is not None:
            self._tree.setCurrentItem(current)
        self._tree.blockSignals(False)

    # --------------------------------------------------------
    # Method: _rebuildFieldRows
    # --------------------------------------------------------
    def _rebuildFieldRows(self, previous_terms, previous_drafts):
        while self._fields_layout.count():
            item = self._fields_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self._rows = []

        library_name = self._libraryName(self._selected_library_id)
        if self._selected_library_id:
            self._fields_label.setText(f"Fields · {library_name}")
            self._fields_label.setToolTip(library_name)
        else:
            self._fields_label.setText("Fields")

        if not self._fields:
            hint = "Create a library first." if not self._selected_library_id else "No fields yet. Right-click to add one."
            label = QLabel(hint)
            label.setWordWrap(True)
            self._fields_layout.addWidget(label)
        else:
            for field in self._fields:
                field_id = field.get("id", "")
                row = _FieldFilterRow(
                    field,
                    self._suggestions.get(field_id, []),
                    previous_terms.get(field_id, []),
                    previous_drafts.get(field_id, ""),
                    self._fields_host,
                )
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
        filters = {}
        self._terms.clear()
        for row in self._rows:
            terms = row.termsForFilter()
            if terms:
                filters[row.fieldId()] = terms
                for term in terms:
                    item = QListWidgetItem(f"{row.fieldName()} · {term}  ×")
                    item.setData(Qt.UserRole, (row, term))
                    self._terms.addItem(item)
        query = foldText(self._query.text().strip())
        self._summary.setVisible(bool(filters or query))
        view = self._results_list
        selected = {self._key(i.data(Qt.UserRole)) for i in view.selectedItems()}
        scroll = view.verticalScrollBar()
        position = scroll.value()
        view.blockSignals(True)
        view.clear()
        for folder in self._folders:
            if query and not any(query in foldText(folder.get(k)) for k in
                                 ("display_name", "relative_path", "resolved_path", "root_name")):
                continue
            if not matchesFolderFilters(folder.get("field_map") or {}, filters):
                continue
            item = QListWidgetItem(self._resultLabel(folder))
            item.setData(Qt.UserRole, folder)
            item.setToolTip(self._resultTip(folder))
            view.addItem(item)
            item.setSelected(self._key(folder) in selected)
        view.blockSignals(False)
        view.doItemsLayout()
        scroll.setValue(position)
        self._edit_button.setEnabled(bool(self._paths()))
        self._results_label.setText(f"Matches ({view.count()})")
        self._results_label.setToolTip("Match any value within a field and all fields together.")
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
        row, term = item.data(Qt.UserRole)
        if foldText(row.draft().strip()) == foldText(term):
            row._edit.clear()
        row._removeTerm(term)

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
        label = f"{name} — {place}" if place else name
        if not folder.get("is_available"):
            label += " [offline]"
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

    def _onTreeClicked(self, item, previous):
        del previous
        if item is None:
            return
        item_type = item.data(0, ROLE_ITEM_TYPE)
        library_id = item.data(0, ROLE_LIBRARY_ID) or ""
        if item_type in ("library", "root") and library_id:
            self._setActiveLibrary(library_id)

    def _setActiveLibrary(self, library_id):
        if not library_id or library_id == self._selected_library_id:
            return
        self.activeLibraryChanged.emit(library_id)

    def _onTreeDoubleClicked(self, item, column):
        del column
        if item.data(0, ROLE_ITEM_TYPE) != "root":
            return
        path = item.data(0, ROLE_PATH) or ""
        if path:
            self.navigateRequested.emit(path)

    def _onResultDoubleClicked(self, item):
        folder = item.data(Qt.UserRole)
        path = folder.get("resolved_path")
        if path and folder.get("is_available"):
            self.navigateRequested.emit(path)

    # --------------------------------------------------------
    # Menus
    # --------------------------------------------------------
    def _onTreeMenu(self, pos):
        item = self._tree.itemAt(pos)
        menu = QMenu(self)
        if item is None:
            menu.addAction("New library", self.addLibraryRequested.emit)
            menu.addAction("Import library", self.importLibraryRequested.emit)
            menu.exec_(self._tree.viewport().mapToGlobal(pos))
            return

        item_type = item.data(0, ROLE_ITEM_TYPE)
        library_id = item.data(0, ROLE_LIBRARY_ID) or ""
        if item_type == "library":
            menu.addAction("Rename", lambda: self.renameLibraryRequested.emit(library_id))
            menu.addAction("Export", lambda: self.exportLibraryRequested.emit(library_id))
            menu.addAction("Delete", lambda: self.deleteLibraryRequested.emit(library_id))
        elif item_type == "root":
            root_id = item.data(0, ROLE_ROOT_ID) or ""
            path = item.data(0, ROLE_PATH) or ""
            open_action = menu.addAction("Open", lambda: self.navigateRequested.emit(path))
            open_action.setEnabled(bool(path))
            menu.addAction("Rename", lambda: self.renameRootRequested.emit(library_id, root_id))
            menu.addAction("Locate root...", lambda: self.locateRootRequested.emit(library_id, root_id))
            menu.addAction(
                "Remove from library",
                lambda: self.removeRootRequested.emit(library_id, root_id),
            )
        menu.exec_(self._tree.viewport().mapToGlobal(pos))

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
        path = folder.get("resolved_path")
        menu = QMenu(self)
        if path and folder.get("is_available"):
            menu.addAction("Open here", lambda: self.navigateRequested.emit(path))
            menu.addAction("Open in new tab", lambda: self.openTabRequested.emit(path))
            other = menu.addAction("Open in other pane", lambda: self.navigateOtherRequested.emit(path))
            other.setEnabled(self._other_pane_available)
            menu.addAction("Edit Fields…", self._editSelected)
        else:
            menu.addAction("Locate root…", lambda: self.locateRootRequested.emit(folder["library_id"], folder["root_id"]))
            menu.addAction("Scan again", self.scanLibrariesRequested.emit)
        menu.exec_(self._results_list.viewport().mapToGlobal(pos))
        menu.deleteLater()

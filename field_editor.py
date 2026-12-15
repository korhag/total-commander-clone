"""Selection, draft lifetime and saving for the dockable field editor."""
import os

from PyQt5.QtWidgets import QMessageBox, QLabel, QInputDialog

from library_dialogs import FolderFieldsDialog
from library_manager import sharedFieldValues, valueKey, isPathInsideRoot


class FieldEditorMixin:
    def _recordCount(self, library_id, root_id=None, field_id=None):
        return sum(1 for r in self._library_manager.getFolderTags().values()
                   if isinstance(r, dict) and r.get("library_id") == library_id
                   and (not root_id or r.get("root_id") == root_id)
                   and (not field_id or field_id in r.get("fields", {})))

    def _manageValues(self, fid):
        if not self._finishEditing():
            return
        lid = self._libraries_panel.selectedLibraryId()
        values, counts = self._library_manager.valueIndex(lid)
        unused = [v for v in values.get(fid, []) if not counts[fid].get(valueKey(v))]
        if not unused:
            QMessageBox.information(self, "Manage values", "All saved values are in use or this field is empty.")
            return
        value, ok = QInputDialog.getItem(self, "Manage values", "Remove an unused value", unused, 0, False)
        if ok and QMessageBox.question(self, "Remove unused value", f'Remove “{value}” from the list?',
                                       QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes:
            if not self._library_manager.removeUnusedValue(lid, fid, value):
                QMessageBox.warning(self, "Manage values", "Could not remove this value.")
            self._reloadLibrariesPanel(lid)

    def _filePaths(self, panel):
        if not panel or panel.isInArchive():
            return []
        entries = panel.selectedEntries()
        if not entries:
            return [panel.currentPath()] if panel.currentPath() else []
        return [e["full_path"] for e in entries if e["is_dir"]]

    def _fileSelection(self, panel):
        if panel is self._active_panel and panel.activeItemView().hasFocus():
            self._scheduleFollow(self._filePaths(panel))

    def _scheduleFollow(self, paths):
        if self._workspace.exposed("editor") and not self._closing:
            self._pending_paths = paths
            self._follow.start()

    def _followSelection(self):
        if self._editor and self._editor.dirty():
            return
        if self._workspace.exposed("editor") and not self._closing:
            self._onEditFolderFields(self._pending_paths, follow=True)

    def _onEditCurrentFolderFields(self):
        results = self._libraries_panel._results_list
        if results.hasFocus():
            paths = self._libraries_panel._paths()
        elif self._active_panel and self._workspace.exposed(self._active_panel.panelSide()):
            paths = self._filePaths(self._active_panel)
        else:
            paths = []
        self._onEditFolderFields(paths)

    def _replaceEditor(self, editor=None):
        dock = self._workspace.docks["editor"]
        old = dock.widget()
        if old:
            old.hide()
            old.deleteLater()
        self._editor = editor
        if editor is None:
            self._edit_targets = []
            editor = QLabel("Select a folder inside a library to edit its fields.")
            editor.setWordWrap(True)
        dock.setWidget(editor)
        editor.show()

    def _finishEditing(self):
        self._follow.stop()
        if self._editor and self._editor.dirty():
            choice = QMessageBox.question(self, "Unsaved fields",
                "Save changes to the folders shown in Edit Fields?",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Cancel)
            if choice == QMessageBox.Cancel:
                return False
            if choice == QMessageBox.Save:
                self._finishing_editor = True
                try:
                    if not self._editor.requestSave() or self._editor is not None:
                        return False
                finally:
                    self._finishing_editor = False
        if self._editor:
            self._replaceEditor()
        return True

    def _resetEditor(self):
        paths = [path for path, _ in self._edit_targets]
        self._replaceEditor()
        self._onEditFolderFields(paths, follow=True)

    def _saveEditor(self):
        lid = self._edit_library
        if not self._library_manager.applyFieldEdits(lid, self._edit_targets,
                                                      self._edit_before, self._editor.values()):
            QMessageBox.warning(self, "Fields not saved",
                "The folders changed or Waypane could not write its settings. Check the paths and try Save again.")
            return
        count = len(self._edit_targets)
        self._reloadLibrariesPanel(lid)
        self._showStatus(f"Saved fields for {count} folder" + ("s." if count != 1 else "."))
        if getattr(self, "_finishing_editor", False):
            self._replaceEditor()
        else:
            self._resetEditor()

    def _onEditFolderFields(self, folder_paths, *, follow=False):
        self._follow.stop()
        raw = [folder_paths] if isinstance(folder_paths, str) else folder_paths
        paths = list(dict.fromkeys(p for p in (raw or []) if p))
        if self._editor and paths == [p for p, _ in self._edit_targets]:
            if not follow:
                self._workspace.reveal("editor")
            return
        if not self._finishEditing():
            self._workspace.reveal("editor")
            return
        if not paths:
            if not follow:
                self._workspace.reveal("editor")
                self._showStatus("Select a folder to edit its fields.")
            return
        manager = self._library_manager
        libraries = manager.getLibraries() if follow else self._requireLibrary()
        if not libraries:
            return
        lid = self._libraries_panel.selectedLibraryId() or self._settings.getSidebarState().get("active_library_id")
        matching = [lib for lib in libraries if any(isPathInsideRoot(p, r.get("path"))
                    for r in lib["roots"] for p in paths)]
        if lid not in {lib["id"] for lib in matching}:
            if len(matching) == 1:
                lid = matching[0]["id"]
            elif len(matching) > 1:
                if follow:
                    return
                names = [f"{lib['name']} ({lib['id'][:8]})" for lib in matching]
                selected, ok = QInputDialog.getItem(self, "Edit Fields", "Choose a library", names, 0, False)
                if not ok:
                    return
                lid = matching[names.index(selected)]["id"]
            elif follow:
                return
            elif len(paths) == 1 and os.path.isdir(paths[0]):
                if QMessageBox.question(self, "Library root", "Add this folder as a library root?",
                                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                    return
                self._onAddRoot(paths[0])
                lid = self._libraries_panel.selectedLibraryId()
        library = self._libraryById(lid)
        targets, maps = [], []
        checked = set()
        for path in paths:
            ctx = manager.resolveFolderContext(path, lid) if library else None
            if ctx:
                root = ctx["root"]
                if root["id"] not in checked:
                    state = manager.connection(lid, root, live=True)
                    if state not in ("local", "connected"):
                        if follow:
                            return
                        if state == "conflict":
                            QMessageBox.warning(self, "Edit Fields", "This marker belongs to another root. "
                                                "Use Locate root to choose the correct folder.")
                            return
                        if state != "unverified" or not self._confirmLibraryRoot(lid, root["id"]):
                            return
                    checked.add(root["id"])
                key = ctx["folder_key"]
                targets.append((path, key))
                maps.append(manager.getFolderTags().get(key, {}).get("fields", {}))
        if not targets:
            self._showStatus("No available folders in the selected library.")
            return
        if self._libraries_panel.selectedLibraryId() != lid:
            self._reloadLibrariesPanel(lid)
        before = sharedFieldValues(maps)
        usage = {}
        for fields in maps:
            for fid, values in fields.items():
                for key, text in {valueKey(v): v for v in values}.items():
                    pair = usage.setdefault(fid, {}).setdefault(key, [text, 0])
                    pair[1] += 1
        mixed = {}
        for fid, items in usage.items():
            for value, count in items.values():
                if count < len(targets):
                    mixed.setdefault(fid, []).append(f"{value}  ·  {count} of {len(targets)}")
        choices, counts = self._libraries_panel.valueChoices(), self._library_counts
        context = library["name"]
        if len(paths) > len(targets):
            context += f"  ·  {len(paths) - len(targets)} skipped"
        self._edit_library, self._edit_targets, self._edit_before = lid, targets, before
        dock = self._workspace.docks["editor"]
        editor = FolderFieldsDialog([p for p, _ in targets], manager.getFields(lid), before,
                                    choices, dock, counts=counts, mixed=mixed,
                                    context=context, embedded=True)
        editor.saveRequested.connect(self._saveEditor)
        editor.discardRequested.connect(self._resetEditor)
        self._replaceEditor(editor)
        if not follow:
            self._workspace.reveal("editor")
            if editor._search.isVisible():
                editor._search.setFocus()


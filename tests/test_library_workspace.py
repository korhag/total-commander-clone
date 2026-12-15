"""Regression coverage for Library workflows across the editor and workspace."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QMessageBox

from file_manager_app import FileManagerApp
from library_dialogs import rankedChoices
from library_manager import LibraryManager, readLibraryMarker
from settings_manager import SettingsManager


_APP = QApplication.instance() or QApplication([])


class LibraryWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.projects = self.base / "Projects"
        self.other = self.base / "Other"
        self.first = str(self.projects / "K25016")
        self.second = str(self.other / "K25007")
        for path in (self.first, self.second):
            Path(path).mkdir(parents=True)
        self.settings = SettingsManager(self.temp.name, enable_backup=False)
        for key, value in (("check_for_updates_on_startup", False), ("cache_recursive_scans", False),
                           ("default_left_path", str(self.projects)), ("default_right_path", str(self.other))):
            self.settings.setSetting(key, value)
        self.manager = LibraryManager(self.settings)
        self.lid = self.manager.createLibrary("Projects")["id"]
        for root in (self.projects, self.other):
            self.manager.addRoot(self.lid, str(root))
        self.fid = self.manager.createField(self.lid, "Customer")["id"]
        self.manager.setFolderFields(self.first, self.lid, {self.fid: ["abalioglu"]}, note="Keep me")
        self.settings.saveAll()

    def window(self):
        w = FileManagerApp(SettingsManager(self.temp.name, enable_backup=False))
        self.addCleanup(self.dispose, w)
        w.resize(1320, 800)
        w.show()
        w.activateWindow()
        QTest.qWait(160)
        return w

    @staticmethod
    def dispose(w):
        if not w._closing:
            w._replaceEditor()
            w.close()
        w.deleteLater()
        QTest.qWait(0)

    def test_cross_root_picker_before_sidebar_and_keyboard_save(self):
        w = self.window()
        self.assertFalse(w._library_discovery_started)
        w._onEditFolderFields([self.second])
        editor = w._editor
        editor._addField(self.fid)
        QTest.qWait(25)
        box = editor.valueEditFor("Customer")
        self.assertTrue(box.list.isVisible())
        self.assertEqual(box.list.item(0).data(Qt.UserRole), "abalioglu")
        self.assertIn("1 folder", box.list.item(0).text())
        QTest.keyClick(box, Qt.Key_Down)
        QTest.keyClick(box, Qt.Key_Return)
        self.assertTrue(editor.isVisible())
        self.assertIsNone(w._library_manager.getFolderRecordForPath(self.second, self.lid))
        QTest.keyClick(editor.valueEditFor("Customer"), Qt.Key_S, Qt.ControlModifier)
        QTest.qWait(20)
        saved = LibraryManager(SettingsManager(self.temp.name, enable_backup=False))
        self.assertEqual(saved.getFolderRecordForPath(self.second, self.lid)["fields"],
                         {self.fid: ["abalioglu"]})
        self.assertEqual(saved.valueIndex(self.lid)[1][self.fid], {"abalioglu": 2})

    def test_retention_import_and_manual_removal(self):
        m = self.manager
        self.assertFalse(m.removeUnusedValue(self.lid, self.fid, "abalioglu"))
        m.setFolderFields(self.first, self.lid, {}, note="")
        exported = str(self.base / "lib.tcclib.json")
        self.assertTrue(m.exportLibrary(self.lid, exported))
        dest = LibraryManager(SettingsManager(str(self.base / "dest"), enable_backup=False))
        dest.importLibrary(exported, refresh=False)
        self.assertEqual(dest.getFieldValues(self.lid, self.fid), ["abalioglu"])
        self.assertTrue(dest.removeUnusedValue(self.lid, self.fid, "abalioglu"))
        self.assertFalse(dest.getFieldValues(self.lid, self.fid))
        self.assertEqual(m.getFieldValues(self.lid, self.fid), ["abalioglu"])

    def test_legacy_import_seed_and_conflicting_marker(self):
        m = self.manager
        other = m.createLibrary("Unrelated")["id"]
        result = m.addRoot(other, str(self.projects))
        self.assertTrue(result["root"]["marker_warning"])
        self.assertEqual(readLibraryMarker(str(self.projects))["library_id"], self.lid)
        fid = m.createField(other, "Customer")["id"]
        self.assertFalse(m.getFieldValues(other, fid))
        path = self.base / "old.json"
        m.exportLibrary(self.lid, str(path))
        data = json.loads(path.read_text(encoding="utf8"))
        del data["library"]["fields"][0]["values"]
        path.write_text(json.dumps(data), encoding="utf8")
        m.importLibrary(str(path), replace=True, refresh=False)
        self.assertEqual(m.getFieldValues(self.lid, self.fid), ["abalioglu"])

    def test_drafts_survive_selection_and_failed_write(self):
        w = self.window()
        w._onEditFolderFields(self.second)
        editor = w._editor
        editor._addField(self.fid)
        editor.valueEditFor("Customer").setText(" ABALIOGLU ")
        editor._search.setText("New field")
        editor._onCreateField()
        self.assertEqual(editor.valueEditFor("customer").text(), " ABALIOGLU ")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            w._onEditFolderFields(self.first)
        self.assertIs(w._editor, editor)
        with patch.object(w._settings, "_writeJson", return_value=False), patch.object(QMessageBox, "warning") as warning:
            editor.requestSave()
            warning.assert_called_once()
        self.assertIsNone(w._library_manager.getFolderRecordForPath(self.second, self.lid))
        self.assertEqual(len(w._library_manager.getFields(self.lid)), 1)
        self.assertTrue(editor.dirty())
        editor.requestSave()
        self.assertEqual(w._library_manager.getFieldValues(self.lid, self.fid), ["abalioglu"])
        self.assertEqual(len(w._library_manager.getFields(self.lid)), 2)

    def test_spelling_warning_and_mixed_values(self):
        self.assertEqual(rankedChoices(["abalioglu"], "Abalıoğlu"), ["abalioglu"])
        self.assertEqual(rankedChoices(["abalioglu"], "abalioglz"), ["abalioglu"])
        w = self.window()
        w._onEditFolderFields([self.first, self.second])
        editor = w._editor
        self.assertIn("1 of 2", editor._mixed[self.fid][0])
        editor._addField(self.fid)
        box = editor.valueEditFor("customer")
        box.setText("Abalıoğlu")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel) as confirm:
            editor.requestSave()
            self.assertIn("abalioglu", confirm.call_args.args[2])
        box.setText("Second   Company")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            editor.requestSave()
        m = w._library_manager
        first = m.getFolderRecordForPath(self.first, self.lid)
        self.assertEqual(first["note"], "Keep me")
        self.assertEqual(first["fields"][self.fid], ["abalioglu", "Second Company"])
        self.assertEqual(m.getFolderRecordForPath(self.second, self.lid)["fields"][self.fid], ["Second Company"])

    def test_layout_tabs_and_shortcuts(self):
        w = self.window()
        host = w._workspace
        actions = {a.text(): a for a in w._workspace_menu.actions()}
        actions["Library"].trigger()
        QTest.qWait(100)
        for key in ("tree", "filters", "results"):
            self.assertTrue(host.exposed(key))
        p = w._libraries_panel
        edit = p._rows[0]._edit
        edit.setFocus()
        QTest.keyClicks(edit, "none")
        QTest.keyClick(edit, Qt.Key_Return)
        p._field_search.setText("status")
        self.assertEqual(p._results_list.count(), 0)
        self.assertTrue(p._terms.isVisible())
        p._clearAll()
        self.assertEqual(p._results_list.count(), 1)
        p._results_list.setFocus()
        p._results_list.setCurrentRow(0)
        with patch.object(w, "_activePanelReady", return_value=False) as file_action:
            for key in (Qt.Key_F9, Qt.Key_Delete, Qt.Key_F6, Qt.Key_F2):
                QTest.keyClick(p._results_list, key)
            file_action.assert_not_called()
        actions["Save as Custom"].trigger()
        actions["Classic"].trigger()
        self.assertFalse(host.split)
        actions["Custom"].trigger()
        QTest.qWait(40)
        self.assertTrue(host.exposed("results"))
        w._setPaneLayout("both")
        QTest.qWait(40)
        self.assertTrue(w._bothExposed())
        host.tabifyDockWidget(host.docks["left"], host.docks["right"])
        host.reveal("right")
        QTest.qWait(40)
        self.assertFalse(w._bothExposed())
        self.assertIsNone(w._getInactivePanel())
        self.assertIs(w._active_panel, w._right_panel)
        host.docks["filters"].setFloating(True)
        QTest.qWait(30)
        self.assertTrue(host.docks["filters"].isFloating())
        w.close()
        restored = self.window()
        self.assertTrue(restored._workspace.split)
        self.assertTrue(restored._workspace.exposed("results"))
        restored._workspace.preset("Reset")
        self.assertFalse(restored._workspace.split)

    def test_real_selection_and_guarded_switch(self):
        w = self.window()
        w._setActivePanel(w._left_panel)
        w._workspace.preset("Library")
        QTest.qWait(70)
        w._onEditFolderFields(self.second)
        QTest.qWait(25)
        table = w._left_panel.tableView()
        index = table.model().index(0, 0)
        QTest.mouseClick(table.viewport(), Qt.LeftButton, Qt.NoModifier, table.visualRect(index).center())
        QTest.qWait(240)
        self.assertEqual(w._edit_targets[0][0], self.first)
        w._editor.valueEditFor("Customer").setText("unfinished")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            w._workspace.docks["editor"].close()
        self.assertTrue(w._workspace.exposed("editor"))
        self.assertEqual(w._editor.valueEditFor("Customer").text(), "unfinished")

    def test_removed_location_and_atomic_deletes(self):
        w = self.window()
        w._onEditFolderFields(self.second)
        w._editor._addField(self.fid)
        w._editor.valueEditFor("Customer").setText("abalioglu")
        Path(self.second).rename(self.other / "Moved")
        with patch.object(QMessageBox, "warning") as warning:
            w._editor.requestSave()
            warning.assert_called_once()
        self.assertTrue(w._editor.dirty())
        self.assertEqual(len(w._library_manager.getFolderTags()), 1)
        root = w._library_manager.getLibraries()[0]["roots"][0]
        with patch.object(w._settings, "_writeJson", return_value=False):
            self.assertFalse(w._library_manager.removeRoot(self.lid, root["id"]))
            self.assertFalse(w._library_manager.deleteField(self.lid, self.fid))
            self.assertFalse(w._library_manager.deleteLibrary(self.lid))
        self.assertEqual(len(w._library_manager.getLibraries()[0]["roots"]), 2)
        self.assertEqual(len(w._library_manager.getFolderTags()), 1)

    def test_offline_result_never_targets_file_pane(self):
        w = self.window()
        p = w._libraries_panel
        w._reloadLibrariesPanel()
        item = p._results_list.item(0)
        folder = item.data(Qt.UserRole)
        folder.update(resolved_path="", is_available=False)
        item.setData(Qt.UserRole, folder)
        item.setSelected(True)
        p._editSelected()
        self.assertIsNone(w._editor)
        self.assertFalse(p._edit_button.isEnabled())


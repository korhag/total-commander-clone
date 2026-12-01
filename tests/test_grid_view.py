"""User-facing grid selection, layout, and tab persistence regressions."""

import os
import tempfile
import unittest

from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from file_panel import FilePanel
from panel_tabs import PanelTabBar


_APP = QApplication.instance() or QApplication([])


def wait_for_listing(panel):
    for _ in range(100):
        QApplication.processEvents()
        QTest.qWait(10)
        if not panel._source_model.isLoading():
            QApplication.processEvents()
            return
    raise AssertionError("folder listing did not finish")


class TestGridView(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        for number in range(8):
            with open(os.path.join(self.temp.name, f"file{number}.txt"), "w") as file:
                file.write("x" * (number + 1))
        self.panel = FilePanel("left")
        self.panel.resize(1000, 500)
        self.panel.show()
        self.assertTrue(self.panel.navigateTo(self.temp.name))
        wait_for_listing(self.panel)

    def tearDown(self):
        self.panel.close()
        self.panel.deleteLater()
        QTest.qWait(0)
        self.temp.cleanup()

    def test_grid_selection_survives_layout_switch_and_rename(self):
        self.panel.setViewLayout("grid")
        grid = self.panel.activeItemView()
        model = grid.model()
        first, second = model.index(0, 0), model.index(1, 0)
        QTest.mouseClick(grid.viewport(), Qt.LeftButton, Qt.NoModifier, grid.visualRect(first).center())
        QTest.mouseClick(grid.viewport(), Qt.LeftButton, Qt.ControlModifier, grid.visualRect(second).center())
        self.assertEqual(len(self.panel.selectedPaths()), 2)
        selected = set(self.panel.selectedPaths())
        self.panel.setViewLayout("details")
        self.assertEqual(set(self.panel.selectedPaths()), selected)
        self.panel.setViewLayout("grid")
        grid = self.panel.activeItemView()
        QTest.mouseClick(grid.viewport(), Qt.LeftButton, Qt.NoModifier, grid.visualRect(first).center())
        selected_path = self.panel.selectedPaths()[0]
        self.panel.startRename()
        self.assertTrue(self.panel.isRenaming())
        self.panel._rename_edit.setText("renamed.txt")
        QTest.keyClick(self.panel._rename_edit, Qt.Key_Return)
        self.assertTrue(os.path.isfile(os.path.join(self.temp.name, "renamed.txt")))
        self.assertFalse(os.path.exists(selected_path))

    def test_size_and_grid_reflow(self):
        self.panel.setViewLayout("grid")
        self.panel.setPreviewSize("large")
        QApplication.processEvents()
        grid = self.panel.activeItemView()
        large_width = grid.gridSize().width()
        self.panel.setPreviewSize("small")
        QApplication.processEvents()
        self.assertGreater(large_width, grid.gridSize().width())
        self.panel.setPreviewSize("large")
        self.panel.resize(470, 500)
        QTest.qWait(50)
        grid = self.panel.activeItemView()
        first = grid.visualRect(grid.model().index(0, 0))
        last = grid.visualRect(grid.model().index(7, 0))
        self.assertGreater(last.top(), first.top())

    def test_grid_uses_details_sort_order_and_keyboard_selection(self):
        self.panel.tableView().sortByColumn(1, Qt.DescendingOrder)
        QApplication.processEvents()
        self.panel.setViewLayout("grid")
        grid = self.panel.activeItemView()
        self.assertEqual(grid.model().index(0, 0).data(), "file7.txt")
        QTest.mouseClick(grid.viewport(), Qt.LeftButton, Qt.NoModifier,
                         grid.visualRect(grid.model().index(0, 0)).center())
        QTest.keyClick(grid, Qt.Key_Right)
        self.assertEqual([os.path.basename(path) for path in self.panel.selectedPaths()],
                         ["file6.txt"])

    def test_old_state_and_tab_switch_preserve_layout_size_and_toggle(self):
        self.panel.restoreHistoryData({"current_path": self.temp.name, "show_thumbnails": True})
        state = self.panel.getHistoryData()
        self.assertEqual(state["view_layout"], "details")
        self.assertEqual(state["preview_size"], "medium")
        self.assertTrue(state["show_thumbnails"])
        tabs = PanelTabBar(self.panel)
        try:
            self.panel.setViewLayout("grid")
            self.panel.setPreviewSize("large")
            tabs.newTab()
            self.panel.setViewLayout("details")
            self.panel.setPreviewSize("small")
            self.panel.setShowThumbnails(False)
            tabs.setCurrentIndex(0)
            state = self.panel.getHistoryData()
            self.assertEqual((state["view_layout"], state["preview_size"], state["show_thumbnails"]),
                             ("grid", "large", True))
            tabs.setCurrentIndex(1)
            state = self.panel.getHistoryData()
            self.assertEqual((state["view_layout"], state["preview_size"], state["show_thumbnails"]),
                             ("details", "small", False))
        finally:
            tabs.deleteLater()

"""Waypane's dock host. Folder tabs remain owned by their file panes."""
from functools import partial

from PyQt5.QtCore import Qt, QTimer, QByteArray, QEvent, QRect, QPoint
from PyQt5.QtWidgets import (QMainWindow, QDockWidget, QApplication, QLabel,
                             QToolButton, QTabWidget, QSizePolicy, QMenu, QShortcut, QRubberBand)


class PanelDock(QDockWidget):
    def __init__(self, host, key, title):
        super().__init__(title, host)
        self.host = host
        self.key = key
        self.setObjectName("workspace-" + key)

    def closeEvent(self, event):
        if self.key in ("left", "right"):
            event.ignore()
            self.host.app._togglePane(self.key, False)
            return
        if self.key == "results" and self.host.detached and not self.host.split:
            event.ignore()
            self.host.returnResults()
            return
        if self.key == "editor" and not self.host.app._finishEditing():
            event.ignore()
            return
        super().closeEvent(event)


class Workspace(QMainWindow):
    VERSION = 1

    def __init__(self, app):
        super().__init__(app)
        self.setWindowFlags(Qt.Widget)
        self.setObjectName("workspaceHost")
        self.app = app
        self.panel = app._libraries_panel
        self.setDockOptions(self.AllowNestedDocks | self.AllowTabbedDocks | self.GroupedDragging)
        self.setTabPosition(Qt.AllDockWidgetAreas, QTabWidget.North)
        self.split = False
        self.detached = False
        self._maxState = None
        self._sectionSizes = []
        self._dragOrigin = None
        self._preview = QRubberBand(QRubberBand.Rectangle, app)
        self.custom = {}
        self._sizes = None
        self.docks = {}
        self._refresh = QTimer(self, singleShot=True, interval=0)
        self._refresh.timeout.connect(self.sync)
        for key, title in (("left", "Left pane"), ("right", "Right pane"),
                           ("tools", "Transfer controls"), ("tree", "Roots"),
                           ("filters", "Filters"), ("results", "Matching folders"),
                           ("bookmarks", "Bookmarks"), ("editor", "Edit Fields")):
            dock = PanelDock(self, key, title)
            self.docks[key] = dock
            dock.visibilityChanged.connect(self.queueSync)
            dock.dockLocationChanged.connect(self.queueSync)
            dock.topLevelChanged.connect(self.queueSync)
            dock.installEventFilter(self)
        for side, widget in app._pane_hosts.items():
            widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
            widget.setMinimumSize(212, 230)
            self.docks[side].setWidget(widget)
        self.docks["tools"].setWidget(app._center_buttons)
        tools = self.docks["tools"]
        grip = QLabel("⠿")
        grip.setAlignment(Qt.AlignCenter)
        grip.setCursor(Qt.OpenHandCursor)
        grip.setToolTip("Drag transfer controls · Right-click for options")
        grip.setAccessibleName("Transfer controls")
        tools.setTitleBarWidget(grip)
        tools.setContextMenuPolicy(Qt.CustomContextMenu)
        tools.customContextMenuRequested.connect(self._toolsMenu)
        self.docks["editor"].setMinimumWidth(252)
        self.docks["editor"].setWidget(QLabel("Select a folder to edit its fields."))
        self._toolbar_default = app.saveState(self.VERSION)
        self.arrange(False)
        self._buildMenu()
        self.panel.splitRequested.connect(lambda: self.preset("Split"))
        self.panel.expandRequested.connect(self.expandResults)
        self.panel.maximizeRequested.connect(self.toggleResults)
        self.panel._results_label.installEventFilter(self)
        self._escape = QShortcut("Esc", app, activated=self.restoreResults)
        self._escape.setEnabled(False)

    def _toolsMenu(self, pos):
        dock = self.docks["tools"]
        menu = QMenu(dock)
        menu.addAction("Dock" if dock.isFloating() else "Float", lambda: dock.setFloating(not dock.isFloating()))
        menu.addAction("Hide transfer controls", dock.hide)
        menu.exec_(dock.mapToGlobal(pos))
        menu.deleteLater()

    def _mountResults(self):
        section = self.panel._sections["results"]
        dock = self.docks["results"]
        if not self.split and not self.detached:
            self._sectionSizes = self.panel._splitter.sizes()
            self.detached = True
        if dock.widget() is not section:
            dock.setWidget(section)
        section.show()
        self.panel.setResultsMode(self.split, self.detached, False)
        return dock

    def expandResults(self):
        if self.detached and not self.split:
            self.returnResults()
        else:
            self._positionResults("column")

    def _positionResults(self, mode, target=None):
        dock = self._mountResults()
        dock.setFloating(False)
        self.removeDockWidget(dock)
        self.addDockWidget(Qt.RightDockWidgetArea, dock)
        dock.show()
        if mode == "tab":
            self.tabifyDockWidget(target, dock)
        elif mode == "float":
            dock.setFloating(True)
            dock.resize(500, max(360, self.height() - 40))
            dock.move(target - QPoint(50, 16))
        else:
            files = [self.docks[key] for key in ("left", "right")
                     if self.exposed(key) and not self.docks[key].isFloating()]
            width = max(300, self.width() // 3)
            available = max(1, self.width() - width - 60)
            total = sum(d.width() for d in files) or 1
            sizes = [max(1, available * d.width() // total) for d in files]
            self.resizeDocks([*files, dock], [*sizes, width], Qt.Horizontal)
        dock.raise_()
        self.queueSync()

    def _restoreScroll(self, position):
        # QSplitter briefly gives a returning list zero height, resetting its range.
        view = self.panel._results_list
        def restore():
            view.doItemsLayout()
            view.verticalScrollBar().setValue(position)
        if position and not self.app._closing:
            QTimer.singleShot(0, restore)

    def returnResults(self):
        self.restoreResults()
        position = self.panel._results_list.verticalScrollBar().value()
        dock = self.docks["results"]
        dock.hide()
        dock.setFloating(False)
        dock.setWidget(None)
        section = self.panel._sections["results"]
        self.panel._splitter.addWidget(section)
        section.show()
        if self._sectionSizes:
            self.panel._splitter.setSizes(self._sectionSizes)
        self.detached = False
        self.panel.setResultsMode(False, False, False)
        self.showSection("results")
        self._restoreScroll(position)

    def toggleResults(self):
        if self._maxState is not None:
            self.restoreResults()
            return
        # Host the same widget on a temporary page. Leave all other docks in place.
        self._maxState = self.snapshot()
        self._originalScroll = self.panel._results_list.verticalScrollBar().value()
        self._floating = [dock for dock in self.docks.values() if dock.isFloating() and dock.isVisible()]
        for dock in self._floating:
            dock.hide()
        section = self.panel._sections["results"]
        if self.split or self.detached:
            self.docks["results"].setWidget(None)
        pages = self.app._workspace_pages
        pages.addWidget(section)
        pages.setCurrentWidget(section)
        self.panel.setResultsMode(self.split, self.detached, True)
        self._escape.setEnabled(True)
        self.app.activateWindow()
        self.panel._results_list.setFocus()
        self.app._syncPaneActions()
        self.app._updateActionAvailability()

    def restoreResults(self):
        if self._maxState is None:
            return
        state, self._maxState = self._maxState, None
        scroll = self.panel._results_list.verticalScrollBar()
        position = scroll.value()
        if position == scroll.maximum() and self._originalScroll > position:
            position = self._originalScroll
        self._escape.setEnabled(False)
        section = self.panel._sections["results"]
        pages = self.app._workspace_pages
        pages.removeWidget(section)
        if self.split or self.detached:
            self.docks["results"].setWidget(section)
        else:
            self.panel._splitter.addWidget(section)
            self.panel._splitter.setSizes(state["sections"])
        section.show()
        for dock in self._floating:
            dock.show()
        self._floating.clear()
        self.panel.setResultsMode(self.split, self.detached, False)
        self._restoreScroll(position)
        self.queueSync()

    def _dropTarget(self, pos):
        local = self.mapFromGlobal(pos)
        if not self.app.rect().contains(self.app.mapFromGlobal(pos)):
            return "float", pos, QRect()
        for key, dock in self.docks.items():
            if key in ("results", "tools") or dock.isFloating() or not self.exposed(key):
                continue
            area = dock.geometry()
            center = area.adjusted(area.width() // 4, area.height() // 4,
                                   -area.width() // 4, -area.height() // 4)
            if center.contains(local):
                return "tab", dock, area
        width = max(280, self.width() // 3)
        return "column", None, QRect(self.width() - width, 0, width, self.height())

    def _dragResults(self, event):
        kind = event.type()
        if kind == QEvent.MouseButtonDblClick and event.button() == Qt.LeftButton:
            self._dragOrigin = None
            self.toggleResults()
            return True
        if self._maxState is not None:
            return False
        if kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            self._dragOrigin = event.globalPos()
            return True
        if self._dragOrigin is None or kind not in (QEvent.MouseMove, QEvent.MouseButtonRelease):
            return False
        pos = event.globalPos()
        dragging = (pos - self._dragOrigin).manhattanLength() >= QApplication.startDragDistance()
        mode, target, rect = self._dropTarget(pos)
        if kind == QEvent.MouseButtonRelease:
            self._preview.hide()
            self._dragOrigin = None
            if dragging:
                self._positionResults(mode, target)
        elif dragging and not rect.isEmpty():
            rect.moveTopLeft(self.mapTo(self.app, rect.topLeft()))
            self._preview.setGeometry(rect)
            self._preview.show()
        else:
            self._preview.hide()
        return True

    def _buildMenu(self):
        a = self.app
        menu = a._workspace_menu
        for name in ("Classic", "Library", "Custom"):
            action = menu.addAction(name, partial(self.preset, name))
            if name == "Custom":
                self._custom_action = action
                action.setEnabled(False)
        menu.addAction("Save as Custom", self.saveCustom)
        menu.addAction("Reset Workspace", lambda: self.preset("Reset"))
        menu.addSeparator()
        menu.addAction("Split Library panels", lambda: self.preset("Split"))
        for key in ("tree", "filters", "results", "bookmarks", "editor", "tools"):
            dock = self.docks[key]
            if key == "editor":
                menu.addAction("Edit Fields…", a._onEditCurrentFolderFields)
            elif key == "tools":
                menu.addAction(dock.toggleViewAction())
            else:
                menu.addAction("Show " + dock.windowTitle(), partial(self.showSection, key))
        menu.addAction(a._toolbar.toggleViewAction())
        button = QToolButton()
        button.setText("Workspace")
        button.setToolTip("Workspace layouts and panels")
        button.setPopupMode(QToolButton.InstantPopup)
        button.setMenu(menu)
        a._toolbar.addWidget(button)

    def createPopupMenu(self):
        # The default Qt menu would expose empty section hosts in Classic.
        menu = super().createPopupMenu()
        if menu is not None:
            for key, dock in self.docks.items():
                if key in ("left", "right", "editor") or (not self.split and key != "tools"):
                    menu.removeAction(dock.toggleViewAction())
        return menu

    def showSection(self, key):
        self.restoreResults()
        if not self.split and not (key == "results" and self.detached):
            self.app._sidebar_tabs.setCurrentIndex(int(key != "bookmarks"))
            self.app._onToggleSidebar(True)
            if key in ("tree", "filters"):
                self.panel._tabs.setCurrentWidget(self.panel._sections[key])
            target = self.panel._sections.get(key, self.app._bookmarks_panel)
            target.setFocus()
        else:
            self.reveal(key)

    def reveal(self, key):
        self.restoreResults()
        dock = self.docks[key]
        was_hidden = dock.isHidden()
        if key == "editor" and not self.split and was_hidden and self.width() < 740:
            self.tabifyDockWidget(self.docks[self.app._active_panel.panelSide()], dock)
        dock.show()
        if key == "editor" and not self.split and was_hidden and not dock.isFloating() and not self.tabifiedDockWidgets(dock):
            self.resizeDocks([dock], [320], Qt.Horizontal)
        dock.raise_()
        if dock.isFloating():
            dock.activateWindow()

    def _group(self, separate):
        a = self.app
        a._sidebar_tabs.blockSignals(True)
        self.split = separate
        self.detached = False
        self.panel.setResultsMode(separate, False, False)
        self.panel._split.setVisible(not separate)
        a._sidebar_host.setVisible(not separate)
        if separate:
            for key, widget in dict(self.panel._sections, bookmarks=a._bookmarks_panel).items():
                dock = self.docks[key]
                if dock.widget() is not widget:
                    dock.setWidget(widget)
                widget.show()
        else:
            for key in ("tree", "filters", "results", "bookmarks"):
                self.docks[key].setWidget(None)
            self.panel.groupSections()
            if a._sidebar_tabs.indexOf(a._bookmarks_panel) < 0:
                a._sidebar_tabs.insertTab(0, a._bookmarks_panel, "Bookmarks")
            a._sidebar_tabs.setCurrentIndex(1 if a._settings.getSidebarState().get("current_tab") == "libraries" else 0)
        a._sidebar_tabs.blockSignals(False)

    def arrange(self, separate, primary="left"):
        d = self.docks
        self._sizes = None
        for dock in d.values():
            dock.hide()
            dock.setFloating(False)
            self.removeDockWidget(dock)
        self._group(separate)
        for key, dock in d.items():
            self.addDockWidget(Qt.LeftDockWidgetArea, dock)
            dock.hide()
        if separate:
            self.splitDockWidget(d["filters"], d["results"], Qt.Horizontal)
            self.splitDockWidget(d["results"], d["left"], Qt.Horizontal)
            self.splitDockWidget(d["left"], d["tools"], Qt.Horizontal)
            self.splitDockWidget(d["tools"], d["right"], Qt.Horizontal)
            self.tabifyDockWidget(d["filters"], d["tree"])
            self.tabifyDockWidget(d["filters"], d["bookmarks"])
            self.tabifyDockWidget(d["filters"], d["editor"])
            for key in ("tree", "filters", "results", "bookmarks", primary):
                d[key].show()
            d["filters"].raise_()
            self.resizeDocks([d["filters"], d["results"], d["left"], d["tools"], d["right"]],
                             [290, 540, 440, 60, 440], Qt.Horizontal)
        else:
            self.splitDockWidget(d["left"], d["tools"], Qt.Horizontal)
            self.splitDockWidget(d["tools"], d["right"], Qt.Horizontal)
            self.splitDockWidget(d["right"], d["editor"], Qt.Horizontal)
            for key in ("left", "tools", "right"):
                d[key].show()
            self.resizeDocks([d["left"], d["tools"], d["right"]], [500, 64, 500], Qt.Horizontal)

    def preset(self, name):
        self.restoreResults()
        a = self.app
        if not a._finishEditing():
            return
        if name == "Custom" and self.custom:
            self.restore(self.custom)
        else:
            primary = a._active_panel.panelSide()
            wide = name in ("Library", "Split")
            layout = a._pane_layout if name == "Split" else primary if wide else "both"
            self.arrange(wide, primary)
            a._applyPaneLayout(layout)
            if not wide:
                a._onToggleSidebar(True)
            if name == "Reset":
                a.restoreState(self._toolbar_default, self.VERSION)
                a._toolbar.show()
                a._sidebar_expanded_width = 260
                a._restoreSidebarWidth()
        a._settings.setPaneLayout(a._pane_layout)
        a._saveSidebarState(write=True)
        self.queueSync()

    def saveCustom(self):
        self.custom = self.snapshot()
        self._custom_action.setEnabled(True)
        self.app._saveSidebarState(write=True)
        self.app._showStatus("Custom workspace saved.")

    def snapshot(self):
        if self._maxState is not None:
            return self._maxState
        return {"split": self.split, "panes": self.app._pane_layout,
                "library_tab": self.panel._tabs.currentIndex(),
                "detached": self.detached, "grouped_sizes": self._sectionSizes,
                "sections": self.panel._splitter.sizes() if not self.split else [],
                "sizes": {k: [dock.width(), dock.height()] for k, dock in self.docks.items()
                          if self.exposed(k) and not dock.isFloating()},
                "docks": bytes(self.saveState(self.VERSION).toBase64()).decode(),
                "toolbar": bytes(self.app.saveState(self.VERSION).toBase64()).decode()}

    def load(self, sidebar):
        self.restoreResults()
        self.custom = sidebar.get("custom", {})
        self._custom_action.setEnabled(bool(self.custom))
        state = sidebar.get("workspace")
        if state:
            self.restore(state)
        elif self.split or self.detached:
            self.arrange(False)
            self.app._applyPaneLayout(self.app._settings.getPaneLayout())

    @staticmethod
    def _sectionHeights(sizes):
        if not isinstance(sizes, list) or not all(type(v) is int and 0 <= v < 100000 for v in sizes):
            return []
        if len(sizes) == 3:
            return [sizes[0] + sizes[1], sizes[2]]
        return sizes if len(sizes) in (1, 2) else []

    def restore(self, state):
        a = self.app
        def decode(key):
            return QByteArray.fromBase64(state[key].encode("ascii"))
        try:
            self._group(bool(state["split"]))
            if not self.split and state.get("detached"):
                self._mountResults()
                self._sectionSizes = self._sectionHeights(state.get("grouped_sizes"))
            if not self.restoreState(decode("docks"), self.VERSION) or not a.restoreState(decode("toolbar"), self.VERSION):
                raise ValueError()
            if not self.split:
                sizes = self._sectionHeights(state.get("sections"))
                if sizes:
                    self.panel._splitter.setSizes(sizes)
                self.panel._tabs.setCurrentIndex(1 if state.get("library_tab") == 1 else 0)
            elif "library_tab" not in state and state != self.custom:
                # Upgrade the old stacked preset only. Leave floating and custom layouts alone.
                d = self.docks
                sizes = state.get("sizes") or {}
                if (isinstance(sizes, dict) and "tree" in sizes and "filters" in sizes
                        and d["bookmarks"] in self.tabifiedDockWidgets(d["tree"])
                        and not d["filters"].isFloating() and not d["tree"].isFloating()):
                    self.tabifyDockWidget(d["filters"], d["tree"])
                    self.tabifyDockWidget(d["filters"], d["bookmarks"])
                    d["filters"].raise_()
            layout = state.get("panes", "both")
            if layout not in ("left", "right", "both"):
                raise ValueError()
            self._sizes = state.get("sizes")
            tools = not self.docks["tools"].isHidden()
            a._applyPaneLayout(layout, restore=getattr(a, "_state_restore_done", False))
            self.docks["tools"].setVisible(tools and layout == "both")
            for dock in [*self.docks.values(), a._toolbar]:
                if dock.isFloating() and not any(
                        s.availableGeometry().intersects(dock.frameGeometry()) for s in QApplication.screens()):
                    if dock is a._toolbar:
                        a.addToolBar(dock)
                    else:
                        dock.setFloating(False)
        except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
            self.arrange(False)
            a._applyPaneLayout("both", restore=False)
            a.restoreState(self._toolbar_default, self.VERSION)
        self.queueSync()

    def queueSync(self, *_):
        self._refresh.start()

    def eventFilter(self, obj, event):
        if obj is self.panel._results_label:
            return self._dragResults(event)
        if event.type() in (QEvent.Move, QEvent.Resize):
            self.queueSync()
        return False

    def exposed(self, key):
        if self._maxState is not None:
            return key == "results"
        dock = self.docks[key]
        return dock.isVisible() and not dock.visibleRegion().isEmpty()

    def sync(self):
        a = self.app
        if a._closing or not a.isVisible():
            return
        if self._sizes and isinstance(self._sizes, dict):
            items = [(self.docks[key], size) for key, size in self._sizes.items()
                     if key != "tools" and key in self.docks and self.exposed(key) and isinstance(size, list)
                     and len(size) == 2 and all(type(v) is int and 0 < v < 100000 for v in size)]
            self._sizes = None
            if items:
                for i, orientation in enumerate((Qt.Horizontal, Qt.Vertical)):
                    self.resizeDocks([d for d, _ in items], [s[i] for _, s in items], orientation)
        active = a._active_panel
        if active and not self.exposed(active.panelSide()):
            for side in ("left", "right"):
                if self.exposed(side):
                    a._setActivePanel(a._paneWidgets(side)[0])
                    break
        for side in ("left", "right"):
            dock = self.docks[side]
            label = f"{side.title()} pane" if a._pane_layout == "both" else "Files"
            if dock.windowTitle() != label:
                dock.setWindowTitle(label)
        a._syncPaneActions()
        a._updateDirectionButtons()
        a._updateActionAvailability()
        a._maybeScanLibraries()


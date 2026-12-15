"""Waypane's dock host. Folder tabs remain owned by their file panes."""
from functools import partial

from PyQt5.QtCore import Qt, QTimer, QByteArray, QEvent
from PyQt5.QtWidgets import (QMainWindow, QDockWidget, QApplication, QLabel,
                             QToolButton, QTabWidget, QSizePolicy)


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
        if self.key == "editor" and not self.host.app._finishEditing():
            event.ignore()
            return
        super().closeEvent(event)


class Workspace(QMainWindow):
    VERSION = 1

    def __init__(self, app):
        super().__init__(app)
        self.setWindowFlags(Qt.Widget)
        self.app = app
        self.panel = app._libraries_panel
        self.setDockOptions(self.AllowNestedDocks | self.AllowTabbedDocks | self.GroupedDragging)
        self.setTabPosition(Qt.AllDockWidgetAreas, QTabWidget.North)
        self.split = False
        self.custom = {}
        self._sizes = None
        self.docks = {}
        self._refresh = QTimer(self, singleShot=True, interval=0)
        self._refresh.timeout.connect(self.sync)
        for key, title in (("left", "Left pane"), ("right", "Right pane"),
                           ("tools", "Transfer controls"), ("tree", "Libraries"),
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
        self.docks["tools"].setFeatures(self.docks["tools"].features() | QDockWidget.DockWidgetVerticalTitleBar)
        self.docks["editor"].setMinimumWidth(252)
        self.docks["editor"].setWidget(QLabel("Select a folder to edit its fields."))
        self._toolbar_default = app.saveState(self.VERSION)
        self.arrange(False)
        self._buildMenu()
        self.panel.splitRequested.connect(lambda: self.preset("Split"))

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
        if not self.split:
            self.app._sidebar_tabs.setCurrentIndex(int(key != "bookmarks"))
            self.app._onToggleSidebar(True)
            target = self.panel._sections.get(key, self.app._bookmarks_panel)
            target.setFocus()
        else:
            self.reveal(key)

    def reveal(self, key):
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
        self.panel._title.setVisible(not separate)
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
            self.splitDockWidget(d["tree"], d["results"], Qt.Horizontal)
            self.splitDockWidget(d["results"], d["left"], Qt.Horizontal)
            self.splitDockWidget(d["left"], d["tools"], Qt.Horizontal)
            self.splitDockWidget(d["tools"], d["right"], Qt.Horizontal)
            self.splitDockWidget(d["tree"], d["filters"], Qt.Vertical)
            self.tabifyDockWidget(d["tree"], d["bookmarks"])
            self.tabifyDockWidget(d["filters"], d["editor"])
            for key in ("tree", "filters", "results", "bookmarks", primary):
                d[key].show()
            d["tree"].raise_()
            self.resizeDocks([d["tree"], d["results"], d["left"], d["tools"], d["right"]],
                             [290, 540, 440, 60, 440], Qt.Horizontal)
            self.resizeDocks([d["tree"], d["filters"]], [235, 380], Qt.Vertical)
        else:
            self.splitDockWidget(d["left"], d["tools"], Qt.Horizontal)
            self.splitDockWidget(d["tools"], d["right"], Qt.Horizontal)
            self.splitDockWidget(d["right"], d["editor"], Qt.Horizontal)
            for key in ("left", "tools", "right"):
                d[key].show()
            self.resizeDocks([d["left"], d["tools"], d["right"]], [500, 64, 500], Qt.Horizontal)

    def preset(self, name):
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
        return {"split": self.split, "panes": self.app._pane_layout,
                "sections": self.panel._splitter.sizes() if not self.split else [],
                "sizes": {k: [dock.width(), dock.height()] for k, dock in self.docks.items()
                          if self.exposed(k) and not dock.isFloating()},
                "docks": bytes(self.saveState(self.VERSION).toBase64()).decode(),
                "toolbar": bytes(self.app.saveState(self.VERSION).toBase64()).decode()}

    def load(self, sidebar):
        self.custom = sidebar.get("custom", {})
        self._custom_action.setEnabled(bool(self.custom))
        state = sidebar.get("workspace")
        if state:
            self.restore(state)
        elif self.split:
            self.arrange(False)
            self.app._applyPaneLayout(self.app._settings.getPaneLayout())

    def restore(self, state):
        a = self.app
        def decode(key):
            return QByteArray.fromBase64(state[key].encode("ascii"))
        try:
            self._group(bool(state["split"]))
            if not self.restoreState(decode("docks"), self.VERSION) or not a.restoreState(decode("toolbar"), self.VERSION):
                raise ValueError()
            if not self.split and state.get("sections"):
                self.panel._splitter.setSizes(state["sections"])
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
        if event.type() in (QEvent.Move, QEvent.Resize):
            self.queueSync()
        return False

    def exposed(self, key):
        dock = self.docks[key]
        return dock.isVisible() and not dock.visibleRegion().isEmpty()

    def sync(self):
        a = self.app
        if a._closing or not a.isVisible():
            return
        if self._sizes and isinstance(self._sizes, dict):
            items = [(self.docks[key], size) for key, size in self._sizes.items()
                     if key in self.docks and self.exposed(key) and isinstance(size, list)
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


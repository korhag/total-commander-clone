"""
Waypane - Main Application Window
Assembles the dual-pane layout, toolbar, menu bar, status bar,
right-click context menus, keyboard shortcuts, and bookmarks.
"""

import copy
from functools import partial
import os
import subprocess
import platform
import uuid

from PyQt5.QtWidgets import (
    QMainWindow, QSplitter, QToolBar, QAction, QActionGroup, QStatusBar,
    QFrame, QHBoxLayout, QPushButton, QVBoxLayout, QWidget,
    QMenu, QMessageBox, QInputDialog, QApplication, QLabel,
    QDialog, QFormLayout, QLineEdit, QDialogButtonBox, QFileDialog,
    QTabWidget, QStackedWidget, QSizePolicy, QToolButton,
)
from PyQt5.QtCore import Qt, QUrl, QTimer, QRect, QSize, QEvent, QThread, QSignalBlocker, QItemSelectionModel, pyqtSignal
from PyQt5.QtGui import QKeySequence, QDesktopServices, QIcon

from file_panel import (
    FilePanel,
    DEFAULT_DATE_MODIFIED_FORMAT,
    formatFileSize,
    resolve_date_modified_format_key,
)
from drive_list import driveLabelForPath, listDrives
from folder_stats import DriveSpaceWorker
from recursive_scan_worker import retireThread, waitForThreads
from file_operations import FileOperationWorker, explainFileError, renameFile
from file_operation_queue import FileOperationQueue
from transfers_bar import TransfersBar, TransfersDetailsDialog
from command_dialog import CommandDialog
from transfer_review_dialog import TransferReviewDialog
from batch_rename_dialog import BatchRenameDialog
from bookmarks_panel import BookmarksPanel
from dialog_utils import askText
from libraries_panel import LibrariesPanel
from workspace import Workspace
from library_dialogs import LibraryRootDialog
from field_editor import FieldEditorMixin
from library_manager import LibraryManager, checkRoot, joinRoot, normalizePath
from settings_manager import SettingsManager
from windows_shell_clipboard import setFileClipboard, getClipboardDropEffect
from app_version import APP_VERSION, APP_NAME, getWindowTitle
from file_properties_dialog import showFileProperties
from file_viewer import FileViewerWidget, FileViewerWindow, openInSystemEditor
from archive_backend import (
    archiveCacheDir,
    archiveDisplayStem,
    clearArchiveCache,
    find7zExecutable,
    getArchivePassword,
    isArchiveFile,
    isNavigablePath,
    isPasswordError,
    missing7zHint,
    pathInsideArchive,
    setArchivePassword,
    splitArchivePath,
)
from compress_dialog import CompressDialog
from panel_tabs import PanelTabBar, activeTabRecord
from responsive_layout import (
    MIN_SINGLE_PANE_WIDTH,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    SIDEBAR_AUTO_COLLAPSE_WIDTH,
    scaled,
)
from settings_dialog import SettingsDialog
from sidebar_rail import SidebarRail
from terminal_launcher import openTerminalAt
from theme import applyTheme, getUiMetrics, normalize_ui_scale, step_ui_scale, ui_scale_label
from app_updater import (
    checkRemoteAppVersion,
    getPublishPreview,
    launchUpdateAndRebuild,
    publishLocalVersionToGitHub,
)
from config_backup import _loadSavedGitAuth
from git_credentials_dialog import GitCredentialsDialog
from update_dialog import UpdateDialog


# ------------------------------------------------------------
# Shutdown waits (milliseconds) for background work on close.
# ------------------------------------------------------------
TRANSFER_SHUTDOWN_WAIT_MS = 10000
UPDATE_CHECK_SHUTDOWN_WAIT_MS = 5000
DRIVE_SPACE_SHUTDOWN_WAIT_MS = 500

# Right-click the main toolbar. Text beside the icon keeps the
# shortcut labels. Small matches the theme icon size; medium and
# large scale that size and still follow font size and density.
TOOLBAR_BUTTON_STYLES = {
    "icon_only": Qt.ToolButtonIconOnly,
    "text_beside": Qt.ToolButtonTextBesideIcon,
    "text_under": Qt.ToolButtonTextUnderIcon,
}
TOOLBAR_ICON_SCALES = {
    "small": 1.0,
    "medium": 1.5,
    "large": 2.0,
}
DEFAULT_TOOLBAR_BUTTON_STYLE = "text_beside"
DEFAULT_TOOLBAR_ICON_SIZE = "small"
TOOLBAR_STYLE_LABELS = (
    ("icon_only", "Icons only"),
    ("text_beside", "Icons and text"),
    ("text_under", "Text under icons"),
)
TOOLBAR_SIZE_LABELS = (
    ("small", "Small icons"),
    ("medium", "Medium icons"),
    ("large", "Large icons"),
)


# ------------------------------------------------------------
# Function: normalizeToolbarButtonStyle
# Purpose: A known toolbar style, or icons-and-text when the
#          saved value is missing or misspelled.
# ------------------------------------------------------------
def normalizeToolbarButtonStyle(value):
    text = str(value or "").strip().lower()
    if text in TOOLBAR_BUTTON_STYLES:
        return text
    return DEFAULT_TOOLBAR_BUTTON_STYLE


# ------------------------------------------------------------
# Function: normalizeToolbarIconSize
# Purpose: A known icon size, or small when the saved value
#          is missing or misspelled.
# ------------------------------------------------------------
def normalizeToolbarIconSize(value):
    text = str(value or "").strip().lower()
    if text in TOOLBAR_ICON_SCALES:
        return text
    return DEFAULT_TOOLBAR_ICON_SIZE


# ------------------------------------------------------------
# Function: toolbarIconPixels
# Purpose: Pixel size for the toolbar icons. `base` is the
#          theme size. Large is twice that.
# ------------------------------------------------------------
def toolbarIconPixels(base, size_id):
    scale = TOOLBAR_ICON_SCALES[normalizeToolbarIconSize(size_id)]
    return max(14, int(round(int(base) * scale)))


# ------------------------------------------------------------
# Class: UpdateCheckWorker
# Purpose: Background Git fetch + APP_VERSION compare (no UI).
# ------------------------------------------------------------
class UpdateCheckWorker(QThread):

    resultReady = pyqtSignal(dict)

    def __init__(self, project_root, local_version, skip_version="", parent=None):
        super().__init__(parent)
        self._project_root = project_root
        self._local_version = local_version
        self._skip_version = skip_version or ""

    def run(self):
        try:
            result = checkRemoteAppVersion(
                self._local_version,
                project_root=self._project_root,
                skip_version=self._skip_version,
            )
        except Exception as exc:
            result = {
                "status": "error",
                "local": self._local_version,
                "remote": "",
                "repo_root": "",
                "message": str(exc),
                "can_publish": False,
            }
        self.resultReady.emit(result)


# ------------------------------------------------------------
# Class: PublishVersionWorker
# Purpose: Background commit (if needed) + non-force git push.
# ------------------------------------------------------------
class PublishVersionWorker(QThread):

    resultReady = pyqtSignal(bool, str, bool)

    def __init__(self, repo_root, auth=None, parent=None):
        super().__init__(parent)
        self._repo_root = repo_root
        self._auth = auth

    def run(self):
        try:
            ok, message, auth_failed = publishLocalVersionToGitHub(
                self._repo_root,
                auth=self._auth,
            )
        except Exception as exc:
            ok, message, auth_failed = False, str(exc), False
        self.resultReady.emit(ok, message, auth_failed)


# ------------------------------------------------------------
# Function: sanitizeWindowGeometry
# Purpose: Clamps size and repositions the window onto a visible
#          screen (frozen builds use %APPDATA% settings that may
#          reference a disconnected monitor).
# ------------------------------------------------------------
def sanitizeWindowGeometry(geo, min_width=MIN_WINDOW_WIDTH):
    defaults = {"x": 100, "y": 100, "width": 1400, "height": 800}
    if not isinstance(geo, dict):
        return dict(defaults)

    min_w, min_h = min_width, MIN_WINDOW_HEIGHT
    try:
        w = int(geo.get("width", defaults["width"]))
        h = int(geo.get("height", defaults["height"]))
        x = int(geo.get("x", defaults["x"]))
        y = int(geo.get("y", defaults["y"]))
    except (TypeError, ValueError):
        return dict(defaults)

    w = max(min_w, min(w, 7680))
    h = max(min_h, min(h, 4320))

    app = QApplication.instance()
    if app is None:
        return {"x": x, "y": y, "width": w, "height": h}

    screens = app.screens()
    if not screens:
        return {"x": defaults["x"], "y": defaults["y"], "width": w, "height": h}

    window_rect = QRect(x, y, w, h)
    if any(window_rect.intersects(s.availableGeometry()) for s in screens):
        return {"x": x, "y": y, "width": w, "height": h}

    primary = app.primaryScreen()
    if primary is None:
        return dict(defaults)

    avail = primary.availableGeometry()
    x = avail.x() + max(0, (avail.width() - w) // 2)
    y = avail.y() + max(0, (avail.height() - h) // 2)
    return {"x": x, "y": y, "width": w, "height": h}


# ============================================================
# Class: FileManagerApp
# Purpose: The main application window. Manages the dual-pane
#          file browser, toolbar, menu bar, keyboard shortcuts,
#          right-click menus, drag-and-drop integration, and
#          settings persistence.
# ============================================================
class LibraryLocationThread(QThread):
    """Probe one requested location independently of a potentially long discovery scan."""

    def __init__(self, library_id, root_id, path, relative, mode, side):
        super().__init__()
        self.key = (library_id, root_id)
        self.root_path = path
        self.path = joinRoot(path, relative)
        self.mode = mode
        self.side = side
        self.check = None
        self.available = False

    def run(self):
        try:
            self.check = checkRoot(self.root_path, *self.key)
            self.available = bool(self.check.path and self.path and os.path.isdir(self.path))
        except (OSError, ValueError):
            self.available = False


class LibraryDiscoveryThread(QThread):
    """Look up root markers and check tagged folders without touching live state."""

    def __init__(self, discover, snapshot, tagged_locations):
        super().__init__()
        self.discover = discover
        self.snapshot = snapshot
        self.tagged_locations = tagged_locations
        self.result = {}
        self.folder_availability = {}
        self.rechecked = set()
        self.error = ""

    def run(self):
        try:
            self.result = self.discover(self.snapshot, self.isInterruptionRequested)
            for root_key, relative in self.tagged_locations:
                if self.isInterruptionRequested():
                    break
                root = self.result.get(root_key)
                if root:
                    path = joinRoot(root.path, relative)
                    self.folder_availability[path] = os.path.isdir(path)
        except Exception as exc:
            self.error = str(exc)

    def cancel(self):
        self.requestInterruption()


class ElidedStatusLabel(QLabel):
    def __init__(self, text="", parent=None):
        super().__init__(parent)
        self._full_text = text
        self._updateElision()

    def setText(self, text):
        self._full_text = text
        self._updateElision()

    def _updateElision(self):
        text = self.fontMetrics().elidedText(self._full_text, Qt.ElideRight, max(0, self.width()))
        super().setText(text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._updateElision()


class FileManagerApp(QMainWindow, FieldEditorMixin):

    # --------------------------------------------------------
    # Method: __init__
    # --------------------------------------------------------
    def __init__(self, settings_manager, parent=None):
        super().__init__(parent)
        self._settings = settings_manager
        self._pane_layout = self._settings.getPaneLayout()
        # Preserve early navigation on startup. Imported profiles replace the tabs.
        self._panes_to_restore = {"left": True, "right": True}
        self._closing = False
        self._library_manager = LibraryManager(settings_manager)
        self._library_worker = None
        self._location_worker = None
        self._library_discovery_started = False
        self._library_folder_availability = {}
        self._library_counts = {}
        self._retired_library_threads = set()
        self._reloading_libraries = False
        self._editor = None
        self._edit_targets = []
        self._follow = QTimer(self, singleShot=True, interval=160)
        self._follow.timeout.connect(self._followSelection)
        self._active_panel = None
        self._clipboard_paths = []
        self._clipboard_mode = None
        self._password_declined = set()
        self._viewer_window = None
        self._drive_space_worker = None
        self._retired_drive_space_threads = set()
        self._drive_space_path = ""
        self._drive_space_closed = False

        self._initWindow()
        self._initStatusBar()
        self._initMenuBar()
        self._initToolBar()
        self._initPanels()
        self._initTransfers()
        self._initBottomBar()
        self._initShortcuts()
        self._syncPaneActions()
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
        self._applyUiMetrics()
        self._updateSidebarCollapse()
        self._updateMirrorTooltips()
        self._state_restore_done = False
        self._post_show_layout_done = False
        self._update_check_worker = None
        self._update_dialog = None
        self._update_check_manual = False
        self._update_check_publish_intent = False
        self._publish_worker = None
        self._publish_pending_result = None
        self._configureScanCache()
        self._refreshThemedIcons()
        self._show_home_path()

    # --------------------------------------------------------
    # Method: _configureScanCache
    # Purpose: Point recursive scan cache at config dir + settings flag.
    # --------------------------------------------------------
    def _configureScanCache(self):
        from scan_cache import configureScanCache, pruneScanCacheOnStartup

        config_dir = os.path.dirname(
            getattr(self._settings, "_settings_path", "") or ""
        ) or None
        enabled = self._settings.getSetting("cache_recursive_scans", True)
        configureScanCache(config_dir, enabled=enabled)
        try:
            pruneScanCacheOnStartup()
        except Exception:
            pass

    # --------------------------------------------------------
    # Method: _show_home_path
    # Purpose: Opens local home folders immediately so the window
    #          is usable before deferred %APPDATA% state restore
    #          (network paths and library scans can block for seconds).
    # --------------------------------------------------------
    def _show_home_path(self):
        home = os.path.expanduser("~")
        for panel in (self._left_panel, self._right_panel):
            if self._paneIsShown(panel.panelSide()) and not panel.currentPath():
                panel.setShowHidden(self._settings.getSetting("show_hidden_files", False))
                panel.navigateTo(home, add_to_history=False)

    # --------------------------------------------------------
    # Method: showEvent
    # Purpose: Ensure the window is visible on-screen, then defer
    #          saved state restore and post-show layout so startup
    #          never blocks before the first paint.
    # --------------------------------------------------------
    def showEvent(self, event):
        super().showEvent(event)
        self._ensureWindowVisibleOnStartup()
        if not self._state_restore_done:
            QTimer.singleShot(100, self._deferredRestoreStateAndLayout)

    # --------------------------------------------------------
    # Method: _ensureWindowVisibleOnStartup
    # Purpose: Correct minimized, hidden, or off-screen geometry
    #          saved in settings (common after monitor changes).
    # --------------------------------------------------------
    def _ensureWindowVisibleOnStartup(self):
        if self.windowState() & Qt.WindowMinimized:
            self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.showNormal()

        frame = self.frameGeometry()
        app = QApplication.instance()
        screens = app.screens() if app is not None else []
        on_screen = (
            any(frame.intersects(s.availableGeometry()) for s in screens)
            if screens
            else True
        )
        if (
            not on_screen
            or frame.width() < 100
            or frame.height() < 100
            or not self.isVisible()
        ):
            geo = sanitizeWindowGeometry({
                "x": frame.x(),
                "y": frame.y(),
                "width": max(frame.width(), self.minimumWidth()),
                "height": max(frame.height(), MIN_WINDOW_HEIGHT),
            }, min_width=self.minimumWidth())
            self.setGeometry(
                geo["x"], geo["y"], geo["width"], geo["height"],
            )
            self._settings.setSetting("window_geometry", geo)

        self.raise_()
        self.activateWindow()

    # --------------------------------------------------------
    # Method: _deferredRestoreStateAndLayout
    # Purpose: Runs saved panel/library restore after the window
    #          is on screen (avoids invisible-window startup hangs).
    # --------------------------------------------------------
    def _deferredRestoreStateAndLayout(self):
        if self._closing or self._state_restore_done:
            return
        self._state_restore_done = True
        self._restoreState()
        notice = self._settings.consumeBookmarkRecoveryNotice()
        if notice:
            self._showStatus(notice, timeout=12000)
        if not self._post_show_layout_done:
            self._post_show_layout_done = True
            self._runPostShowLayout()
        self._maybeScanLibraries()
        if self._settings.getSetting("check_for_updates_on_startup", True):
            QTimer.singleShot(1800, lambda: self._startUpdateCheck(manual=False))

    def _runPostShowLayout(self):
        self._updateSidebarCollapse()
        if not self._sidebar_collapsed:
            self._restoreSidebarWidth()
        self._applyUiMetrics()
        self._left_panel.relayoutColumns()
        self._right_panel.relayoutColumns()

    # --------------------------------------------------------
    # Method: resizeEvent
    # Purpose: Fold the sidebar, slim the center strip, and
    #          shorten the F-key labels when the window is narrow.
    # --------------------------------------------------------
    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not hasattr(self, "_main_splitter"):
            return
        self._updateSidebarCollapse()
        self._applyCenterStripMode()
        self._applyBottomBarLabels()
        self._applyToolbarAppearance()

    # --------------------------------------------------------
    # Method: _initWindow
    # Purpose: Configures window title, geometry, and restores
    #          saved position/size from settings.
    # --------------------------------------------------------
    def _initWindow(self):
        self.setWindowTitle(getWindowTitle())
        min_width = MIN_WINDOW_WIDTH if self._pane_layout == "both" else MIN_SINGLE_PANE_WIDTH
        raw_geo = self._settings.getSetting("window_geometry", {})
        geo = sanitizeWindowGeometry(raw_geo, min_width=min_width)
        if geo != raw_geo:
            self._settings.setSetting("window_geometry", geo)
            self._settings.saveSettings()
        self.setGeometry(
            geo["x"],
            geo["y"],
            geo["width"],
            geo["height"],
        )
        self.setMinimumSize(min_width, MIN_WINDOW_HEIGHT)

    # --------------------------------------------------------
    # Method: _initMenuBar
    # Purpose: Creates the menu bar with File, Edit, View,
    #          Bookmarks, and Help menus. Settings lives under Edit.
    # --------------------------------------------------------
    def _initMenuBar(self):
        menu_bar = self.menuBar()

        # --- File Menu ---
        file_menu = menu_bar.addMenu("&File")

        self._action_new_folder = QAction("New folder\tF8", self)
        self._action_new_folder.setToolTip(
            "New folder\n\n"
            "Create a new folder in the active panel’s current directory. Shortcut: F8."
        )
        self._action_new_folder.triggered.connect(self._onNewFolder)
        file_menu.addAction(self._action_new_folder)

        file_menu.addSeparator()

        self._action_exit = QAction("Exit\tAlt+F4", self)
        self._action_exit.setToolTip("Exit\n\nClose the application. Shortcut: Alt+F4.")
        self._action_exit.triggered.connect(self.close)
        file_menu.addAction(self._action_exit)

        # --- Edit Menu ---
        edit_menu = menu_bar.addMenu("&Edit")

        self._action_cut = QAction("Cut\tCtrl+X", self)
        self._action_cut.setToolTip(
            "Cut\n\n"
            "Remove selected items and place them on the clipboard for moving. Shortcut: Ctrl+X."
        )
        self._action_cut.triggered.connect(self._onCut)
        edit_menu.addAction(self._action_cut)

        self._action_copy_clip = QAction("Copy\tCtrl+C", self)
        self._action_copy_clip.setToolTip(
            "Copy\n\nCopy selected items to the clipboard. Shortcut: Ctrl+C."
        )
        self._action_copy_clip.triggered.connect(self._onCopyToClipboard)
        edit_menu.addAction(self._action_copy_clip)

        self._action_paste = QAction("Paste\tCtrl+V", self)
        self._action_paste.setToolTip(
            "Paste\n\n"
            "Paste into the active panel’s folder: items copied in this app, or files/folders "
            "copied or cut in the system file manager (Explorer, Finder, …). Shortcut: Ctrl+V."
        )
        self._action_paste.triggered.connect(self._onPaste)
        edit_menu.addAction(self._action_paste)

        edit_menu.addSeparator()

        self._action_select_all = QAction("Select All\tCtrl+A", self)
        self._action_select_all.setToolTip(
            "Select all\n\nSelect every item in the active panel. Shortcut: Ctrl+A."
        )
        self._action_select_all.triggered.connect(self._onSelectAll)
        edit_menu.addAction(self._action_select_all)

        edit_menu.addSeparator()

        self._action_rename = QAction("Rename\tF2", self)
        self._action_rename.setToolTip(
            "Rename\n\nRename the selected item. Shortcut: F2."
        )
        self._action_rename.triggered.connect(self._onRename)
        edit_menu.addAction(self._action_rename)

        self._action_batch_rename = QAction("Batch rename…\tCtrl+M", self)
        self._action_batch_rename.setToolTip(
            "Batch rename\n\n"
            "Rename multiple files using patterns and rules. Shortcut: Ctrl+M."
        )
        self._action_batch_rename.triggered.connect(self._onBatchRename)
        edit_menu.addAction(self._action_batch_rename)

        edit_menu.addSeparator()

        self._action_settings = QAction("Settings...", self)
        self._action_settings.setToolTip(
            "Settings\n\n"
            "Theme, font size, interface density, hidden files, delete confirmation, "
            "and default folder paths. Shortcut: Ctrl+,"
        )
        self._action_settings.triggered.connect(self._onOpenSettings)
        edit_menu.addAction(self._action_settings)

        # --- View Menu ---
        view_menu = menu_bar.addMenu("&View")

        self._pane_actions = {}
        for side in ("left", "right"):
            action = QAction(f"Show {side} pane", self)
            action.setCheckable(True)
            action.triggered.connect(lambda checked, pane_side=side: self._togglePane(pane_side, checked))
            view_menu.addAction(action)
            self._pane_actions[side] = action

        self._action_show_sidebar = QAction("Show Bookmarks and Libraries", self)
        self._action_show_sidebar.setToolTip("Expand the sidebar or collapse it to icons. Shortcut: Ctrl+B.")
        self._action_show_sidebar.setCheckable(True)
        self._action_show_sidebar.setShortcut(QKeySequence("Ctrl+B"))
        self._action_show_sidebar.setShortcutContext(Qt.WindowShortcut)
        self._action_show_sidebar.triggered.connect(self._onToggleSidebar)
        view_menu.addAction(self._action_show_sidebar)
        self._workspace_menu = view_menu.addMenu("Workspace")
        view_menu.addSeparator()

        self._action_refresh = QAction("Refresh both panes", self)
        self._action_refresh.setToolTip(
            "Refresh both panels\n\nReload file listings in the left and right panels."
        )
        self._action_refresh.triggered.connect(self._onRefresh)
        view_menu.addAction(self._action_refresh)
        self._action_refresh_pane = QAction("Refresh pane\tF5", self)
        self._action_refresh_pane.triggered.connect(self._onRefreshActivePanel)
        view_menu.addAction(self._action_refresh_pane)

        self._action_view_file = QAction("View\tF3", self)
        self._action_view_file.setToolTip(
            "View\n\n"
            "Open the selected file in the built-in viewer. "
            "N and P move to the next and previous file. Shortcut: F3."
        )
        self._action_view_file.triggered.connect(self._onViewFile)
        view_menu.addAction(self._action_view_file)

        self._action_edit_file = QAction("Edit\tF4", self)
        self._action_edit_file.setToolTip(
            "Edit\n\nOpen the selected file in the system editor. Shortcut: F4."
        )
        self._action_edit_file.triggered.connect(self._onEditFile)
        view_menu.addAction(self._action_edit_file)

        self._action_quick_view = QAction("Quick View\tCtrl+Q", self)
        self._action_quick_view.setToolTip(
            "Quick view\n\n"
            "Show the selected file in the other panel. Shortcut: Ctrl+Q."
        )
        self._action_quick_view.triggered.connect(self._onToggleQuickView)
        view_menu.addAction(self._action_quick_view)

        view_menu.addSeparator()

        self._action_new_tab = QAction("New Tab\tCtrl+T", self)
        self._action_new_tab.setToolTip(
            "New tab\n\nOpen another tab on the current folder. Shortcut: Ctrl+T."
        )
        self._action_new_tab.triggered.connect(self._onNewTab)
        view_menu.addAction(self._action_new_tab)

        self._action_close_tab = QAction("Close Tab\tCtrl+W", self)
        self._action_close_tab.setToolTip(
            "Close tab\n\nClose the current tab. The last tab stays open. Shortcut: Ctrl+W."
        )
        self._action_close_tab.triggered.connect(self._onCloseTab)
        view_menu.addAction(self._action_close_tab)

        self._action_next_tab = QAction("Next Tab\tCtrl+Tab", self)
        self._action_next_tab.setToolTip(
            "Next tab\n\nSwitch to the next tab in the active panel. Shortcut: Ctrl+Tab."
        )
        self._action_next_tab.triggered.connect(self._onNextTab)
        view_menu.addAction(self._action_next_tab)

        self._action_previous_tab = QAction("Previous Tab\tCtrl+Shift+Tab", self)
        self._action_previous_tab.setToolTip(
            "Previous tab\n\nSwitch to the previous tab in the active panel. "
            "Shortcut: Ctrl+Shift+Tab."
        )
        self._action_previous_tab.triggered.connect(self._onPreviousTab)
        view_menu.addAction(self._action_previous_tab)

        view_menu.addSeparator()

        self._action_show_hidden = QAction("Show Hidden Files", self)
        self._action_show_hidden.setToolTip(
            "Show hidden files\n\nToggle display of hidden and system items."
        )
        self._action_show_hidden.setCheckable(True)
        self._action_show_hidden.setChecked(
            self._settings.getSetting("show_hidden_files", False)
        )
        self._action_show_hidden.triggered.connect(self._onToggleHidden)
        view_menu.addAction(self._action_show_hidden)

        view_menu.addSeparator()

        self._action_settings_view = QAction("Settings...", self)
        self._action_settings_view.setToolTip(self._action_settings.toolTip())
        self._action_settings_view.triggered.connect(self._onOpenSettings)
        view_menu.addAction(self._action_settings_view)

        view_menu.addSeparator()
        self._action_swap_panes = QAction("Swap Pane Paths\tCtrl+Shift+S", self)
        self._action_swap_panes.setToolTip(
            "Swap pane paths\n\n"
            "Exchange the left and right folder paths. Shortcut: Ctrl+Shift+S."
        )
        self._action_swap_panes.triggered.connect(self._onSwapPanels)
        view_menu.addAction(self._action_swap_panes)

        view_menu.addSeparator()
        self._action_mirror = QAction("Mirror\tCtrl+Shift+M", self)
        self._action_mirror.triggered.connect(self._onMirrorToOther)
        view_menu.addAction(self._action_mirror)

        # --- Bookmarks Menu ---
        self._bookmarks_menu = menu_bar.addMenu("&Bookmarks")
        self._rebuildBookmarksMenu()

        # --- Libraries Menu ---
        libraries_menu = menu_bar.addMenu("&Libraries")

        self._action_add_library = QAction("New Library...", self)
        self._action_add_library.setToolTip(
            "New library\n\nCreate a library. Roots and fields belong to it."
        )
        self._action_add_library.triggered.connect(self._onAddLibrary)
        libraries_menu.addAction(self._action_add_library)

        self._action_add_library_root = QAction("Add Root...", self)
        self._action_add_library_root.setToolTip(
            "Add root\n\nAdd a folder to the active library."
        )
        self._action_add_library_root.triggered.connect(self._onAddRoot)
        libraries_menu.addAction(self._action_add_library_root)

        self._action_edit_fields = QAction("Edit Fields...", self)
        self._action_edit_fields.setToolTip(
            "Edit fields\n\nSet field values on the folder in the active panel."
        )
        self._action_edit_fields.triggered.connect(self._onEditCurrentFolderFields)
        libraries_menu.addAction(self._action_edit_fields)

        libraries_menu.addSeparator()

        self._action_scan_libraries = QAction("Scan Library Roots", self)
        self._action_scan_libraries.setToolTip(
            "Scan library roots\n\nLook for roots that moved to a new folder or drive."
        )
        self._action_scan_libraries.triggered.connect(self._onScanLibraries)
        libraries_menu.addAction(self._action_scan_libraries)

        self._action_import_library = QAction("Import Library...", self)
        self._action_import_library.setToolTip(
            "Import library\n\nLoad a library file and find its roots on this computer."
        )
        self._action_import_library.triggered.connect(self._onImportLibrary)
        libraries_menu.addAction(self._action_import_library)

        self._action_export_library = QAction("Export Library...", self)
        self._action_export_library.setToolTip(
            "Export library\n\nSave the active library to a file."
        )
        self._action_export_library.triggered.connect(self._onExportLibrary)
        libraries_menu.addAction(self._action_export_library)

        # --- Help Menu ---
        help_menu = menu_bar.addMenu("&Help")
        commands_action = QAction("Commands and shortcuts…", self)
        commands_action.triggered.connect(self._showCommands)
        help_menu.addAction(commands_action)
        help_menu.addSeparator()
        self._action_check_updates = QAction("Check for Updates...", self)
        self._action_check_updates.setToolTip(
            "Compare the running app, local source and GitHub. Rebuild locally or download an update."
        )
        self._action_check_updates.triggered.connect(
            lambda: self._startUpdateCheck(manual=True)
        )
        help_menu.addAction(self._action_check_updates)
        self._action_publish_version = QAction("Publish Version to GitHub...", self)
        self._action_publish_version.setToolTip(
            "Publish version to GitHub\n\n"
            "If the local source is newer than GitHub, commit (if needed) "
            "and push with a normal (non-force) push. Asks for credentials when required."
        )
        self._action_publish_version.triggered.connect(self._onPublishVersionToGitHub)
        help_menu.addAction(self._action_publish_version)
        help_menu.addSeparator()
        self._action_about = QAction("About", self)
        self._action_about.setToolTip(
            "About\n\nShow the application name, version, and credits."
        )
        self._action_about.triggered.connect(self._onAbout)
        help_menu.addAction(self._action_about)

    # --------------------------------------------------------
    # Method: _initToolBar
    # Purpose: Creates the main toolbar with action buttons.
    # --------------------------------------------------------
    def _initToolBar(self):
        self._toolbar = QToolBar("Main Toolbar", self)
        self._toolbar.setObjectName("main-toolbar")
        self._toolbar.setMovable(True)
        self.addToolBar(self._toolbar)
        toolbar = self._toolbar
        self._toolbar_more = QToolButton(toolbar)
        self._toolbar_more.setText("⋯")
        self._toolbar_more.setAccessibleName("More toolbar actions")
        self._toolbar_more.setToolTip("More toolbar actions")
        self._toolbar_more.setPopupMode(QToolButton.InstantPopup)
        self._toolbar_more.setFocusPolicy(Qt.StrongFocus)
        self._toolbar_more_menu = QMenu(self._toolbar_more)
        self._toolbar_more.setMenu(self._toolbar_more_menu)
        toolbar.addWidget(self._toolbar_more)

        self._tb_batch_rename = QAction("Batch rename…", self)
        self._tb_batch_rename.setToolTip(
            "Batch rename\n\n"
            "Rename multiple files in the current folder. Shortcut: Ctrl+M."
        )
        self._tb_batch_rename.triggered.connect(self._onBatchRename)
        self._toolbar_more_menu.addAction(self._tb_batch_rename)

        self._tb_bookmark = QAction("Bookmark folder", self)
        self._tb_bookmark.setToolTip(
            "Bookmark folder\n\n"
            "Save the active panel’s path as a bookmark. Shortcut: Ctrl+Shift+B."
        )
        self._tb_bookmark.triggered.connect(self._onAddBookmark)
        self._toolbar_more_menu.insertAction(self._tb_batch_rename, self._tb_bookmark)

        self._tb_open_explorer = QAction("Open in file manager", self)
        self._tb_open_explorer.setToolTip(
            "Open in file manager\n\n"
            "Open the active panel’s folder in the system file manager."
        )
        self._tb_open_explorer.triggered.connect(self._onOpenActivePathInExplorer)
        self._toolbar_more_menu.addAction(self._tb_open_explorer)

        self._tb_transfers = QAction("Transfers", self)
        self._tb_transfers.setIcon(self.style().standardIcon(self.style().SP_FileDialogDetailedView))
        self._tb_transfers.triggered.connect(self._showTransfersDetails)
        toolbar.addAction(self._tb_transfers)
        self._tb_transfers.setVisible(False)
        # A separate menu action remains visible when the toolbar action is hidden.
        self._more_transfers = QAction("Transfers", self)
        self._more_transfers.triggered.connect(self._showTransfersDetails)
        self._toolbar_more_menu.addAction(self._more_transfers)

        self._tb_refresh = QAction("Refresh both panes", self)
        self._tb_refresh.setToolTip(
            "Refresh both panels\n\n"
            "Reload both panels. F5 refreshes only the active panel."
        )
        self._tb_refresh.triggered.connect(self._onRefresh)
        toolbar.addAction(self._tb_refresh)

        self._tb_settings = QAction("Settings", self)
        self._tb_settings.setToolTip(
            "Settings\n\n"
            "Theme, icon set, font size, interface density (Compact/Normal/Comfortable), and more. "
            "Shortcut: Ctrl+,"
        )
        self._tb_settings.triggered.connect(self._onOpenSettings)
        toolbar.addAction(self._tb_settings)

    # --------------------------------------------------------
    # Method: _applyUiMetrics
    # Purpose: Apply toolbar icon size, bottom bar height, and panel metrics.
    # --------------------------------------------------------
    def _applyUiMetrics(self):
        font_size = int(self._settings.getSetting("font_size", 10))
        ui_scale = normalize_ui_scale(self._settings.getSetting("ui_scale", 100))
        metrics = getUiMetrics(font_size, ui_scale)
        self._applyToolbarAppearance(metrics)
        if hasattr(self, "_bottom_bar"):
            self._bottom_bar.setFixedHeight(metrics["bottom_bar_height"])
        if hasattr(self, "_sidebar_rail"):
            self._sidebar_rail.applyUiMetrics(metrics)
            self._syncSidebarHostSize()
        self._applyCenterStripMode()
        self._applyTabAddButtons()
        self._applyBottomBarLabels()
        self._left_panel.applyUiMetrics(metrics)
        self._right_panel.applyUiMetrics(metrics)

    # --------------------------------------------------------
    # Method: _applyToolbarAppearance
    # Purpose: Icon size and whether the toolbar shows text.
    #          The center strip and panel buttons keep their own style.
    # --------------------------------------------------------
    def _applyToolbarAppearance(self, metrics=None):
        if not hasattr(self, "_toolbar"):
            return
        if metrics is None:
            font_size = int(self._settings.getSetting("font_size", 10))
            ui_scale = normalize_ui_scale(self._settings.getSetting("ui_scale", 100))
            metrics = getUiMetrics(font_size, ui_scale)
        size_id = normalizeToolbarIconSize(
            self._settings.getSetting("toolbar_icon_size", DEFAULT_TOOLBAR_ICON_SIZE)
        )
        pixels = toolbarIconPixels(metrics["toolbar_icon"], size_id)
        self._toolbar.setIconSize(QSize(pixels, pixels))
        style_id = normalizeToolbarButtonStyle(
            self._settings.getSetting("toolbar_button_style", DEFAULT_TOOLBAR_BUTTON_STYLE)
        )
        style = TOOLBAR_BUTTON_STYLES[style_id]
        self._toolbar.setToolButtonStyle(style)
        buttons = [self._toolbar.widgetForAction(action) for action in self._toolbar.actions()]
        required = sum(button.sizeHint().width() for button in buttons if button is not None)
        if self.width() > 1 and required + 24 > self.width():
            self._toolbar.setToolButtonStyle(Qt.ToolButtonIconOnly)

    # --------------------------------------------------------
    # Method: createPopupMenu
    # Purpose: The toolbar right-click menu. The window still
    #          lists the toolbar itself, then icon size and
    #          whether the buttons show text.
    # --------------------------------------------------------
    def createPopupMenu(self):
        menu = super().createPopupMenu()
        if menu is None:
            menu = QMenu(self)
        self._addToolbarAppearanceMenu(menu)
        return menu

    # --------------------------------------------------------
    # Method: _addToolbarAppearanceMenu
    # Purpose: Checkable choices for the main toolbar. The
    #          current choice is the one that is checked.
    # --------------------------------------------------------
    def _addToolbarAppearanceMenu(self, menu):
        menu.addSeparator()
        style = normalizeToolbarButtonStyle(
            self._settings.getSetting("toolbar_button_style", DEFAULT_TOOLBAR_BUTTON_STYLE)
        )
        size = normalizeToolbarIconSize(
            self._settings.getSetting("toolbar_icon_size", DEFAULT_TOOLBAR_ICON_SIZE)
        )
        style_group = QActionGroup(menu)
        style_group.setExclusive(True)
        for key, label in TOOLBAR_STYLE_LABELS:
            action = QAction(label, menu)
            action.setCheckable(True)
            action.setChecked(key == style)
            style_group.addAction(action)
            action.triggered.connect(
                lambda checked, chosen=key: self._setToolbarButtonStyle(chosen) if checked else None
            )
            menu.addAction(action)
        menu.addSeparator()
        size_group = QActionGroup(menu)
        size_group.setExclusive(True)
        for key, label in TOOLBAR_SIZE_LABELS:
            action = QAction(label, menu)
            action.setCheckable(True)
            action.setChecked(key == size)
            size_group.addAction(action)
            action.triggered.connect(
                lambda checked, chosen=key: self._setToolbarIconSize(chosen) if checked else None
            )
            menu.addAction(action)

    # --------------------------------------------------------
    # Method: _setToolbarButtonStyle
    # Purpose: Save icons-only, icons-and-text, or text-under
    #          and apply it immediately.
    # --------------------------------------------------------
    def _setToolbarButtonStyle(self, style):
        self._settings.setSetting(
            "toolbar_button_style", normalizeToolbarButtonStyle(style)
        )
        self._settings.saveSettings()
        self._applyToolbarAppearance()

    # --------------------------------------------------------
    # Method: _setToolbarIconSize
    # Purpose: Save small, medium, or large and apply it immediately.
    # --------------------------------------------------------
    def _setToolbarIconSize(self, size):
        self._settings.setSetting(
            "toolbar_icon_size", normalizeToolbarIconSize(size)
        )
        self._settings.saveSettings()
        self._applyToolbarAppearance()

    # --------------------------------------------------------
    # Method: _layoutScale
    # Purpose: The same scale theme.getUiMetrics uses, so
    #          width cut-offs follow font size and density.
    # --------------------------------------------------------
    def _layoutScale(self):
        font_size = int(self._settings.getSetting("font_size", 10))
        ui_scale = normalize_ui_scale(self._settings.getSetting("ui_scale", 100))
        return float(getUiMetrics(font_size, ui_scale).get("layout_scale", 1.0))

    # --------------------------------------------------------
    # Method: _applyCenterStripMode
    # Purpose: The middle column is only as wide as the square
    #          buttons. Names stay in the tooltips.
    # --------------------------------------------------------
    def _applyCenterStripMode(self):
        if not hasattr(self, "_center_buttons"):
            return
        font_size = int(self._settings.getSetting("font_size", 10))
        ui_scale = normalize_ui_scale(self._settings.getSetting("ui_scale", 100))
        metrics = getUiMetrics(font_size, ui_scale)
        self._applyCenterButtonSize(metrics)
        width = max(
            metrics["center_panel_width"],
            metrics["center_button_size"] + 8,
        )
        for button in (self._btn_copy_dir, self._btn_move_dir):
            button.setToolButtonStyle(Qt.ToolButtonIconOnly)
        self._center_buttons.setFixedWidth(width)
        if hasattr(self, "_workspace"):
            self._workspace.docks["tools"].setFixedWidth(width)

    # --------------------------------------------------------
    # Method: _applyBottomBarLabels
    # Purpose: Use "F2" instead of "F2 Rename" when the full
    #          labels do not fit. Tooltips keep the long names.
    # --------------------------------------------------------
    def _applyBottomBarLabels(self):
        specs = getattr(self, "_bottom_button_specs", None)
        if not specs or not hasattr(self, "_bottom_bar"):
            return
        full = [full_text for _btn, full_text, _short in specs]
        use_short = self.width() > 1 and not self._bottomLabelsFit(full)
        for btn, full_text, short_text in specs:
            text = short_text if use_short else full_text
            if btn.text() != text:
                btn.setText(text)

    # --------------------------------------------------------
    # Method: _bottomLabelsFit
    # Purpose: True when the widest full F-key label fits one
    #          equal slot of the bottom bar.
    # --------------------------------------------------------
    def _bottomLabelsFit(self, texts):
        count = len(texts)
        if count <= 0:
            return True
        available = self._bottom_bar.width() if hasattr(self, "_bottom_bar") else 0
        if available <= 1:
            available = self.width() - 24
        if available <= 1:
            return True
        font_size = int(self._settings.getSetting("font_size", 10))
        ui_scale = normalize_ui_scale(self._settings.getSetting("ui_scale", 100))
        metrics = getUiMetrics(font_size, ui_scale)
        margins = 12
        spacing = 4 * (count - 1)
        slot = (available - margins - spacing) / count
        pad = metrics["bottom_btn_pad_h"] * 2 + 8
        widest = max(self._bottom_bar.fontMetrics().horizontalAdvance(text) for text in texts)
        return widest + pad <= slot

    # --------------------------------------------------------
    # Method: _windowIsNarrowForSidebar
    # Purpose: True when the window is below the auto-collapse
    #          cut-off. An unknown width counts as wide.
    # --------------------------------------------------------
    def _windowIsNarrowForSidebar(self):
        if self.width() <= 1:
            return False
        return self.width() < scaled(SIDEBAR_AUTO_COLLAPSE_WIDTH, self._layoutScale())

    # --------------------------------------------------------
    # Method: _sidebarShouldCollapse
    # Purpose: Collapse when the user hid it, or when the window
    #          is narrow and they have not opened it since.
    # --------------------------------------------------------
    def _sidebarShouldCollapse(self):
        narrow = self._windowIsNarrowForSidebar()
        if not narrow:
            self._sidebar_opened_while_narrow = False
        if self._sidebar_user_hidden:
            return True
        if narrow and not self._sidebar_opened_while_narrow:
            return True
        return False

    # --------------------------------------------------------
    # Method: _updateSidebarCollapse
    # Purpose: Apply the sidebar rule for the current width.
    # --------------------------------------------------------
    def _updateSidebarCollapse(self):
        if not hasattr(self, "_sidebar_host"):
            return
        self._setSidebarCollapsed(self._sidebarShouldCollapse())

    # --------------------------------------------------------
    # Method: _setSidebarCollapsed
    # Purpose: Swap the sidebar for the icon rail, or bring
    #          the sidebar back at its last width.
    # --------------------------------------------------------
    def _setSidebarCollapsed(self, collapsed):
        collapsed = bool(collapsed)
        if not hasattr(self, "_sidebar_host"):
            return
        if getattr(self, "_workspace", None) and self._workspace.split:
            return
        if self._sidebar_collapse_guard:
            return
        if collapsed == self._sidebar_collapsed and self._sidebar_collapse_ready:
            self._syncSidebarAction()
            return
        self._sidebar_collapse_guard = True
        self._sidebar_collapsed = collapsed
        try:
            if collapsed:
                self._sidebar_tabs.setMinimumWidth(0)
                self._sidebar_tabs.hide()
                self._sidebar_rail.show()
                rail_w = max(1, self._sidebar_rail.width())
                self._sidebar_host.setMinimumWidth(rail_w)
                self._sidebar_host.setMaximumWidth(rail_w)
                total = sum(self._main_splitter.sizes()) or (rail_w + 800)
                self._main_splitter.setSizes([rail_w, max(1, total - rail_w)])
            else:
                self._sidebar_rail.hide()
                self._sidebar_tabs.setMinimumWidth(200)
                self._sidebar_tabs.show()
                self._sidebar_host.setMinimumWidth(200)
                self._sidebar_host.setMaximumWidth(16777215)
                self._restoreSidebarWidth()
        finally:
            self._sidebar_collapse_guard = False
            self._sidebar_collapse_ready = True
        self._syncSidebarAction()
        self._maybeScanLibraries()

    def _restoreSidebarWidth(self):
        width = self._sidebar_expanded_width
        total = sum(self._main_splitter.sizes()) or self.width()
        self._main_splitter.setSizes([width, max(1, total - width)])

    def _onSidebarSplitterMoved(self, position, _index):
        if not self._sidebar_collapsed:
            self._sidebar_expanded_width = max(200, position)

    def _restoreSidebarState(self):
        state = self._settings.getSidebarState()
        self._libraries_panel.restoreExpansion(state.get("expanded_fields", {}))
        self._sidebar_user_hidden = state.get("hidden") is True
        self._sidebar_opened_while_narrow = False
        width = self._settings.getState("bookmarks_panel_width")
        self._sidebar_expanded_width = width if type(width) is int and width >= 200 else 260
        with QSignalBlocker(self._sidebar_tabs):
            self._sidebar_tabs.setCurrentIndex(1 if state.get("current_tab") == "libraries" else 0)
        self._updateSidebarCollapse()
        if not self._sidebar_collapsed:
            self._restoreSidebarWidth()

    def _onSidebarTabChanged(self, _index):
        self._saveSidebarState(write=True)
        self._maybeScanLibraries()

    def _showSidebarTabMenu(self, pos):
        tab_bar = self._sidebar_tabs.tabBar()
        menu = QMenu(self)
        menu.addAction("Collapse sidebar", lambda: self._onToggleSidebar(False))
        menu.exec_(tab_bar.mapToGlobal(pos))
        menu.deleteLater()

    # --------------------------------------------------------
    # Method: _syncSidebarHostSize
    # Purpose: Keep the collapsed host the same width as the rail
    #          after icon size changes.
    # --------------------------------------------------------
    def _syncSidebarHostSize(self):
        if not getattr(self, "_sidebar_collapsed", False):
            return
        rail_w = max(1, self._sidebar_rail.width())
        self._sidebar_host.setMinimumWidth(rail_w)
        self._sidebar_host.setMaximumWidth(rail_w)

    # --------------------------------------------------------
    # Method: _syncSidebarAction
    # Purpose: Keep View -> Show Sidebar matched to the sidebar.
    # --------------------------------------------------------
    def _syncSidebarAction(self):
        action = getattr(self, "_action_show_sidebar", None)
        if action is None:
            return
        visible = not self._sidebar_collapsed
        if action.isChecked() == visible:
            return
        action.blockSignals(True)
        action.setChecked(visible)
        action.blockSignals(False)

    # --------------------------------------------------------
    # Method: _onToggleSidebar
    # Purpose: View menu and Ctrl+B. An explicit hide is saved.
    #          Opening it while the window is narrow keeps it
    #          open until the window is wide again.
    # --------------------------------------------------------
    def _onToggleSidebar(self, checked):
        self._workspace.restoreResults()
        if self._workspace.split:
            for key in ("tree", "filters", "results", "bookmarks"):
                self._workspace.docks[key].setVisible(checked)
            if checked:
                self._workspace.reveal("filters")
            return
        self._sidebar_user_hidden = not bool(checked)
        if checked and self._windowIsNarrowForSidebar():
            self._sidebar_opened_while_narrow = True
        if not checked:
            self._sidebar_opened_while_narrow = False
        self._updateSidebarCollapse()
        self._saveSidebarState(write=True)

    # --------------------------------------------------------
    # Method: _onSidebarRailRequested
    # Purpose: A rail button opens the sidebar on that tab.
    # --------------------------------------------------------
    def _onSidebarRailRequested(self, index):
        if 0 <= index < self._sidebar_tabs.count():
            with QSignalBlocker(self._sidebar_tabs):
                self._sidebar_tabs.setCurrentIndex(index)
        self._onToggleSidebar(True)
        self._maybeScanLibraries()

    # --------------------------------------------------------
    # Method: _persistSidebarVisibility
    # Purpose: Remember an explicit show or hide. Auto-collapse
    #          does not call this.
    # --------------------------------------------------------
    def _saveSidebarState(self, write=False):
        library_id = self._libraries_panel.selectedLibraryId()
        previous = self._settings.getSidebarState()
        if not self._library_discovery_started and not library_id:
            library_id = previous.get("active_library_id", "")
        current = "libraries" if self._sidebar_tabs.currentWidget() is self._libraries_panel else "bookmarks"
        self._settings.setSidebarState({
            "current_tab": current,
            "hidden": bool(getattr(self, "_sidebar_user_hidden", False)),
            "active_library_id": library_id,
            "workspace": self._workspace.snapshot(),
            "custom": self._workspace.custom,
            "expanded_fields": self._libraries_panel.expansionState(),
        })
        self._settings.setState("bookmarks_panel_width", self._sidebar_expanded_width)
        if write:
            self._warnIfSaveFailed(self._settings.saveState())

    # --------------------------------------------------------
    # Method: _adjustUiScale
    # Purpose: Step Interface density (85/100/115) and refresh UI live.
    # --------------------------------------------------------
    def _adjustUiScale(self, direction):
        current = normalize_ui_scale(self._settings.getSetting("ui_scale", 100))
        new_scale = step_ui_scale(current, direction)
        if new_scale == current:
            return False

        self._settings.setSetting("ui_scale", new_scale)
        app = QApplication.instance()
        applyTheme(
            app,
            self._settings.getSetting("theme_mode", "dark"),
            int(self._settings.getSetting("font_size", 10)),
            new_scale,
        )
        self._applyUiMetrics()
        self._left_panel.relayoutColumns()
        self._right_panel.relayoutColumns()
        self._refreshThemedIcons()
        self._settings.saveSettings()
        self._showStatus(f"Interface density: {ui_scale_label(new_scale)}")
        return True

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Wheel and self._wheelTargetsMainWindow(obj):
            mods = QApplication.keyboardModifiers()
            if mods & Qt.ControlModifier:
                delta = event.angleDelta().y()
                if delta == 0:
                    delta = event.angleDelta().x()
                if delta != 0:
                    direction = 1 if delta > 0 else -1
                    if self._adjustUiScale(direction):
                        return True
        return super().eventFilter(obj, event)

    # --------------------------------------------------------
    # Method: _wheelTargetsMainWindow
    # Purpose: Ctrl+wheel density zoom applies only to widgets in
    #          this window, never inside dialogs or popups.
    # --------------------------------------------------------
    def _wheelTargetsMainWindow(self, obj):
        if QApplication.activeModalWidget() is not None:
            return False
        if not isinstance(obj, QWidget):
            return False
        return obj.window() is self

    # --------------------------------------------------------
    # Method: _initPanels
    # Purpose: Creates the layout: bookmarks pane | dual file panes
    #          with a center column of Copy/Move/Swap/Mirror buttons.
    #          Each panel slot is a QStackedWidget that can show the
    #          file panel or quick view.
    # --------------------------------------------------------
    def _initPanels(self):
        central = QWidget()
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(4, 4, 4, 0)
        main_layout.setSpacing(0)

        self._left_panel = FilePanel("left", self, settings_manager=self._settings)
        self._right_panel = FilePanel("right", self, settings_manager=self._settings)

        self._left_stack = QStackedWidget()
        self._left_stack.addWidget(self._left_panel)

        self._right_stack = QStackedWidget()
        self._right_stack.addWidget(self._right_panel)

        self._left_quick_view = FileViewerWidget()
        self._right_quick_view = FileViewerWidget()
        self._left_stack.addWidget(self._left_quick_view)
        self._right_stack.addWidget(self._right_quick_view)

        self._left_tabs = PanelTabBar(self._left_panel)
        self._right_tabs = PanelTabBar(self._right_panel)
        self._left_tabs.tabInteracted.connect(lambda: self._setActivePanel(self._left_panel))
        self._right_tabs.tabInteracted.connect(lambda: self._setActivePanel(self._right_panel))
        self._left_tabs.tabDisplayed.connect(
            lambda: self._showFilePanel("left")
        )
        self._right_tabs.tabDisplayed.connect(
            lambda: self._showFilePanel("right")
        )
        self._left_tabs.newTabRequested.connect(
            lambda: self._onNewTabFor("left")
        )
        self._right_tabs.newTabRequested.connect(
            lambda: self._onNewTabFor("right")
        )
        self._left_tabs.openInExplorerRequested.connect(self._openFolderInExplorer)
        self._right_tabs.openInExplorerRequested.connect(self._openFolderInExplorer)
        self._left_tabs.openInTerminalRequested.connect(self._openFolderInTerminal)
        self._right_tabs.openInTerminalRequested.connect(self._openFolderInTerminal)
        self._left_panel.setStateSnapshot(lambda: self._savePanelTabs("left"))
        self._right_panel.setStateSnapshot(lambda: self._savePanelTabs("right"))

        self._center_buttons = self._buildCenterButtons()

        self._pane_restore_buttons = {}
        self._pane_hosts = {
            "left": self._panelSideHost(self._left_tabs, self._left_stack, "left"),
            "right": self._panelSideHost(self._right_tabs, self._right_stack, "right"),
        }
        self._bookmarks_panel = BookmarksPanel(self._settings, self)
        self._bookmarks_panel.setCurrentPathProvider(self._getActivePanelPath)
        self._bookmarks_panel.bookmarkActivated.connect(self._onBookmarkPanelActivated)
        self._bookmarks_panel.structureChanged.connect(self._onBookmarksStructureChanged)
        self._bookmarks_panel.addCurrentFolderRequested.connect(self._onAddBookmark)

        self._libraries_panel = LibrariesPanel(self)
        self._libraries_panel.locationRequested.connect(self._openLibraryLocation)
        self._libraries_panel.confirmRequested.connect(self._confirmLibraryRoot)
        self._libraries_panel.markerRequested.connect(partial(self._confirmLibraryRoot, shared=True))
        self._libraries_panel.addLibraryRequested.connect(self._onAddLibrary)
        self._libraries_panel.addRootRequested.connect(self._onAddRoot)
        self._libraries_panel.scanLibrariesRequested.connect(self._onScanLibraries)
        self._libraries_panel.importLibraryRequested.connect(self._onImportLibrary)
        self._libraries_panel.exportLibraryRequested.connect(self._onExportLibrary)
        self._libraries_panel.renameLibraryRequested.connect(self._onRenameLibrary)
        self._libraries_panel.deleteLibraryRequested.connect(self._onDeleteLibrary)
        self._libraries_panel.renameRootRequested.connect(self._onRenameRoot)
        self._libraries_panel.locateRootRequested.connect(self._onLocateRoot)
        self._libraries_panel.removeRootRequested.connect(self._onRemoveRoot)
        self._libraries_panel.editFieldsRequested.connect(self._onEditFolderFields)
        self._libraries_panel.createFieldRequested.connect(self._onCreateField)
        self._libraries_panel.renameFieldRequested.connect(self._onRenameField)
        self._libraries_panel.deleteFieldRequested.connect(self._onDeleteField)
        self._libraries_panel.activeLibraryChanged.connect(self._onActiveLibraryChanged)

        self._sidebar_tabs = QTabWidget(self)
        self._sidebar_tabs.setObjectName("sidebarTabs")
        self._sidebar_tabs.addTab(self._bookmarks_panel, "Bookmarks")
        self._sidebar_tabs.addTab(self._libraries_panel, "Libraries")
        self._sidebar_tabs.setTabToolTip(
            0,
            "Bookmarks\n\nQuick access to saved folder and file shortcuts.",
        )
        self._sidebar_tabs.setTabToolTip(
            1,
            "Libraries\n\nFields and matching folders for the active library.",
        )
        sidebar_tab_bar = self._sidebar_tabs.tabBar()
        sidebar_tab_bar.setElideMode(Qt.ElideNone)
        sidebar_tab_bar.setExpanding(False)
        sidebar_tab_bar.setUsesScrollButtons(True)
        sidebar_tab_bar.setContextMenuPolicy(Qt.CustomContextMenu)
        sidebar_tab_bar.customContextMenuRequested.connect(self._showSidebarTabMenu)
        collapse_button = QToolButton(self._sidebar_tabs)
        collapse_button.setText("‹")
        collapse_button.setToolTip("Collapse sidebar (Ctrl+B)")
        collapse_button.setAccessibleName("Collapse sidebar")
        collapse_button.setAutoRaise(True)
        collapse_button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        collapse_button.clicked.connect(lambda: self._onToggleSidebar(False))
        self._sidebar_tabs.setCornerWidget(collapse_button, Qt.TopRightCorner)
        self._sidebar_tabs.currentChanged.connect(self._onSidebarTabChanged)
        self._sidebar_tabs.setMinimumWidth(200)

        self._sidebar_rail = SidebarRail(self)
        self._sidebar_rail.tabRequested.connect(self._onSidebarRailRequested)
        self._sidebar_rail.hide()

        self._sidebar_host = QWidget()
        sidebar_host_layout = QHBoxLayout(self._sidebar_host)
        sidebar_host_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_host_layout.setSpacing(0)
        sidebar_host_layout.addWidget(self._sidebar_rail)
        sidebar_host_layout.addWidget(self._sidebar_tabs, 1)

        self._sidebar_collapsed = False
        self._sidebar_collapse_ready = True
        self._sidebar_collapse_guard = False
        self._sidebar_user_hidden = False
        self._sidebar_opened_while_narrow = False
        self._sidebar_expanded_width = 260

        self._main_splitter = QSplitter(Qt.Horizontal)
        self._main_splitter.addWidget(self._sidebar_host)
        self._workspace = Workspace(self)
        self._main_splitter.addWidget(self._workspace)

        # Keep the rail and at least one usable file pane.
        self._main_splitter.setCollapsible(0, False)
        self._main_splitter.setCollapsible(1, False)

        self._main_splitter.splitterMoved.connect(self._onSidebarSplitterMoved)

        self._workspace_pages = QStackedWidget()
        self._workspace_pages.addWidget(self._main_splitter)
        main_layout.addWidget(self._workspace_pages, 1)

        self.setCentralWidget(central)

        self._left_panel.activated.connect(lambda: self._setActivePanel(self._left_panel))
        self._right_panel.activated.connect(lambda: self._setActivePanel(self._right_panel))
        self._left_panel.tableView().clicked.connect(lambda: self._setActivePanel(self._left_panel))
        self._right_panel.tableView().clicked.connect(lambda: self._setActivePanel(self._right_panel))
        self._left_panel._grid.clicked.connect(lambda: self._setActivePanel(self._left_panel))
        self._right_panel._grid.clicked.connect(lambda: self._setActivePanel(self._right_panel))

        self._left_panel.fileDoubleClicked.connect(self._onFileOpen)
        self._right_panel.fileDoubleClicked.connect(self._onFileOpen)

        self._left_panel.filesDropped.connect(self._onDroppedFiles)
        self._right_panel.filesDropped.connect(self._onDroppedFiles)

        self._left_panel.pathCopied.connect(
            lambda p: self._showStatus(f"Copied path: {p}")
        )
        self._right_panel.pathCopied.connect(
            lambda p: self._showStatus(f"Copied path: {p}")
        )

        self._left_panel.folderCreated.connect(self._onFolderCreatedFromPanel)
        self._right_panel.folderCreated.connect(self._onFolderCreatedFromPanel)

        self._left_panel.renameStateChanged.connect(self._updateActionAvailability)
        self._right_panel.renameStateChanged.connect(self._updateActionAvailability)
        self._left_panel.selectionChanged.connect(self._updateActionAvailability)
        self._right_panel.selectionChanged.connect(self._updateActionAvailability)
        self._left_panel.pathChanged.connect(self._updateActionAvailability)
        self._right_panel.pathChanged.connect(self._updateActionAvailability)
        self._left_panel.selectionChanged.connect(self._onStatusSelectionChanged)
        self._right_panel.selectionChanged.connect(self._onStatusSelectionChanged)
        self._left_panel.listingFinished.connect(self._onPanelListingFinished)
        self._right_panel.listingFinished.connect(self._onPanelListingFinished)
        self._left_panel.pathChanged.connect(self._onActivePanelPathChanged)
        self._right_panel.pathChanged.connect(self._onActivePanelPathChanged)
        self._left_panel.selectionChanged.connect(
            lambda: self._refreshQuickView(self._left_panel)
        )
        self._right_panel.selectionChanged.connect(
            lambda: self._refreshQuickView(self._right_panel)
        )
        self._left_panel.pathChanged.connect(lambda: self._refreshQuickView(self._left_panel))
        self._right_panel.pathChanged.connect(lambda: self._refreshQuickView(self._right_panel))

        self._left_panel.dateModifiedFormatChanged.connect(self._onDateModifiedFormatChanged)
        self._right_panel.dateModifiedFormatChanged.connect(self._onDateModifiedFormatChanged)
        self._left_panel.favoriteRequested.connect(
            lambda: self._onAddBookmark(self._left_panel)
        )
        self._right_panel.favoriteRequested.connect(
            lambda: self._onAddBookmark(self._right_panel)
        )

        self._left_panel.tableView().setContextMenuPolicy(Qt.CustomContextMenu)
        self._left_panel.tableView().customContextMenuRequested.connect(
            lambda pos: self._showContextMenu(self._left_panel, pos)
        )
        self._right_panel.tableView().setContextMenuPolicy(Qt.CustomContextMenu)
        self._right_panel.tableView().customContextMenuRequested.connect(
            lambda pos: self._showContextMenu(self._right_panel, pos)
        )
        for panel in (self._left_panel, self._right_panel):
            panel._grid.setContextMenuPolicy(Qt.CustomContextMenu)
            panel._grid.customContextMenuRequested.connect(
                lambda pos, current=panel: self._showContextMenu(current, pos)
            )

        self._applyPaneLayout(self._pane_layout, restore=False)
        self._restoreSidebarState()
        self._workspace.load(self._settings.getSidebarState())
        self._libraries_panel.selectionRequested.connect(self._scheduleFollow)
        self._libraries_panel.manageRequested.connect(self._manageValues)
        for panel in (self._left_panel, self._right_panel):
            panel.selectionChanged.connect(partial(self._fileSelection, panel))
            for view in (panel.tableView(), panel._grid):
                view.clicked.connect(lambda index, source=panel: self._fileSelection(source))
            panel.pathChanged.connect(lambda path, source=panel: self._fileSelection(source))

    # --------------------------------------------------------
    # Method: _panelSideHost
    # Purpose: Tab strip above the file / library / quick-view stack,
    #          with a "+" button at the right of that strip.
    # Input: tabs (PanelTabBar), stack (QStackedWidget), side (str)
    # Output: QWidget - The column for one panel.
    # --------------------------------------------------------
    def _panelSideHost(self, tabs, stack, side):
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        tab_row = QWidget()
        tab_row.setObjectName("panelTabRow")
        row = QHBoxLayout(tab_row)
        row.setContentsMargins(4, 0, 4, 0)
        row.setSpacing(0)
        # The bar itself fills the strip, so a double-click on the
        # empty part lands on PanelTabBar rather than a spacer.
        tabs.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        row.addWidget(tabs, 1)

        visibility_action = QAction(self)
        visibility_action.triggered.connect(
            lambda checked, pane_side=side: self._togglePane(
                pane_side, self._pane_layout != "both"
            )
        )
        tabs.paneVisibilityAction = visibility_action

        restore_button = QToolButton(tab_row)
        restore_button.setObjectName("showBothPanesButton")
        restore_button.setText("◫")
        restore_button.setAccessibleName("Show both panes")
        restore_button.setToolTip("Show both panes")
        restore_button.setAutoRaise(True)
        restore_button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        restore_button.setFocusPolicy(Qt.TabFocus)
        restore_button.clicked.connect(lambda: self._setPaneLayout("both"))
        row.addWidget(restore_button, 0, Qt.AlignVCenter)
        self._pane_restore_buttons[side] = restore_button

        add_button = QToolButton(tab_row)
        add_button.setObjectName("panelTabAddButton")
        add_button.setText("+")
        add_button.setAccessibleName("New tab")
        add_button.setToolTip(
            "New tab (Ctrl+T)\n\n"
            "Open another tab on this panel's current folder."
        )
        add_button.setAutoRaise(True)
        add_button.setFocusPolicy(Qt.NoFocus)
        add_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        add_button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        add_button.clicked.connect(
            lambda checked, panel_side=side: self._onNewTabFor(panel_side)
        )
        row.addWidget(add_button, 0, Qt.AlignVCenter)
        if side == "right":
            self._right_tab_add = add_button
        else:
            self._left_tab_add = add_button

        layout.addWidget(tab_row)
        layout.addWidget(stack, 1)
        return host

    # --------------------------------------------------------
    # Method: _applyTabAddButtons
    # Purpose: The "+" matches the tab height and is square, so
    #          it lines up with the folder tabs beside it.
    # --------------------------------------------------------
    def _applyTabAddButtons(self):
        pairs = (
            (getattr(self, "_left_tabs", None), getattr(self, "_left_tab_add", None)),
            (getattr(self, "_right_tabs", None), getattr(self, "_right_tab_add", None)),
        )
        for tabs, button in pairs:
            if tabs is None or button is None or tabs.count() < 1:
                continue
            height = tabs.tabSizeHint(0).height()
            if height < 16:
                height = max(16, tabs.sizeHint().height())
            button.setFixedSize(height, height)
            side = "left" if tabs is self._left_tabs else "right"
            self._pane_restore_buttons[side].setFixedSize(height, height)

    def _showFilePanel(self, side):
        panel, _, stack, viewer = self._paneWidgets(side)
        if stack.currentWidget() is viewer:
            viewer.clear()
            stack.setCurrentWidget(panel)
        self._updateActionAvailability()

    def _savePanelTabs(self, side):
        if not self._snapshotPane(side):
            return
        self._settings.saveState()

    def _snapshotPane(self, side):
        panel, tabs, _, _ = self._paneWidgets(side)
        if side in self._panes_to_restore:
            if not self._panes_to_restore[side] or not self._panelUsedSinceStartup(panel, tabs):
                return False
        self._settings.setPanelState(side, tabs.exportState())
        return True

    def _paneWidgets(self, side):
        if side == "right":
            return self._right_panel, self._right_tabs, self._right_stack, self._right_quick_view
        return self._left_panel, self._left_tabs, self._left_stack, self._left_quick_view

    def _paneIsShown(self, side):
        return self._pane_layout in ("both", side)

    def _togglePane(self, side, show):
        if show:
            self._setPaneLayout("both")
        elif self._pane_layout == "both":
            self._setPaneLayout("right" if side == "left" else "left")
        else:
            self._syncPaneActions()

    def _setPaneLayout(self, layout):
        self._workspace.restoreResults()
        if layout == self._pane_layout:
            return
        self._applyPaneLayout(layout)
        self._settings.setPaneLayout(layout)
        self._saveSidebarState(write=True)

    def _applyPaneLayout(self, layout, *, restore=True):
        previous_layout = self._pane_layout
        self._pane_layout = layout
        both = layout == "both"
        if not both:
            for side in ("left", "right"):
                self._showFilePanel(side)
        for side, host in self._pane_hosts.items():
            shown = self._paneIsShown(side)
            panel, tabs, _, _ = self._paneWidgets(side)
            if not shown and self._viewer_window is not None:
                self._viewer_window.closeForPanel(panel)
            self._workspace.docks[side].setVisible(shown)
            host.setVisible(shown)
            panel.setPaneHidden(not shown, resume_refresh=side not in self._panes_to_restore)
            self._pane_restore_buttons[side].setVisible(not both)
            tabs.paneVisibilityAction.setText("Hide this pane" if both else "Show both panes")
            if restore and shown and previous_layout not in ("both", side):
                self._restorePane(side)
        self._workspace.docks["tools"].setVisible(both)
        self._center_buttons.setVisible(both)
        self.setMinimumWidth(MIN_WINDOW_WIDTH if both else MIN_SINGLE_PANE_WIDTH)
        if self._active_panel is None or not self._paneIsShown(self._active_panel.panelSide()):
            panel = self._right_panel if layout == "right" else self._left_panel
            self._setActivePanel(panel)
            panel.activeItemView().setFocus(Qt.OtherFocusReason)
        self._syncPaneActions()
        self._updateActionAvailability()

    def _bothExposed(self):
        return self._pane_layout == "both" and (
            not self.isVisible() or all(self._workspace.exposed(s) for s in ("left", "right")))

    def _syncPaneActions(self):
        both = self._bothExposed()
        for side, action in self._pane_actions.items():
            shown = self._paneIsShown(side)
            with QSignalBlocker(action):
                action.setChecked(shown)
            action.setEnabled(self._pane_layout == "both" or not shown)
        for action in (self._action_quick_view, self._action_swap_panes, self._action_mirror):
            action.setEnabled(both)
        for action in getattr(self, "_two_pane_shortcuts", ()):
            action.setEnabled(both)
        if self._workspace._maxState is None:
            self._libraries_panel.setOtherPaneAvailable(both)
        self._center_buttons.setEnabled(both)
        if self._workspace.split:
            with QSignalBlocker(self._action_show_sidebar):
                self._action_show_sidebar.setChecked(any(not self._workspace.docks[k].isHidden()
                    for k in ("tree", "filters", "results", "bookmarks")))
        if hasattr(self, "_bottom_button_specs"):
            self._bottom_button_specs[4][0].setToolTip(self._transferCommandName("Copy or extract") + " (F6)")
            self._bottom_button_specs[5][0].setToolTip(self._transferCommandName("Move") + " (F7)")
        for command in getattr(self, "_commands", ()):
            if command["id"] in ("copy", "move", "copystruct", "movestruct"):
                command["scope"] = "Selection → other pane" if both else "Selection → folder"

    def _tabsForActive(self):
        if self._active_panel is self._right_panel:
            return self._right_tabs
        return self._left_tabs

    # --------------------------------------------------------
    # Method: _buildCenterButtons
    # Purpose: Creates the vertical column of directional
    #          copy/move buttons that sits between the panels.
    #          Arrows update dynamically based on active panel.
    # --------------------------------------------------------
    # --------------------------------------------------------
    # Method: _makeCenterButton
    # Purpose: One square button for the strip between the
    #          panels. Every action uses this, so Copy, Move,
    #          Special, Swap, and Mirror stay the same size.
    # --------------------------------------------------------
    def _makeCenterButton(self, tooltip):
        button = QToolButton()
        button.setObjectName("centerActionButton")
        button.setFocusPolicy(Qt.NoFocus)
        button.setAutoRaise(False)
        button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        button.setToolTip(tooltip)
        button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        return button

    # --------------------------------------------------------
    # Method: _addCenterGroup
    # Purpose: One square button, then a small gap before the
    #          next action. The name is the tooltip.
    # --------------------------------------------------------
    def _addCenterGroup(self, layout, button):
        layout.addWidget(button, 0, Qt.AlignHCenter)
        layout.addSpacing(8)

    # --------------------------------------------------------
    # Method: _applyCenterButtonSize
    # Purpose: Keep every center button the metric square, so
    #          font size and density change them together.
    # --------------------------------------------------------
    def _applyCenterButtonSize(self, metrics):
        buttons = getattr(self, "_center_action_buttons", None)
        if not buttons or not metrics:
            return
        size = int(metrics["center_button_size"])
        icon = max(16, size - 8)
        for button in buttons:
            button.setFixedSize(size, size)
            button.setIconSize(QSize(icon, icon))

    def _buildCenterButtons(self):
        frame = QFrame()
        frame.setObjectName("centerPanel")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(2, 4, 2, 4)
        layout.setSpacing(2)

        layout.addStretch(1)

        self._btn_copy_dir = self._makeCenterButton(
            "Copy to other panel\n\n"
            "Copy selected items from the active panel to the opposite panel. Shortcut: F6."
        )
        self._btn_copy_dir.clicked.connect(self._onCopyToOther)
        self._addCenterGroup(layout, self._btn_copy_dir)

        self._btn_move_dir = self._makeCenterButton(
            "Move to other panel\n\n"
            "Move selected items from the active panel to the opposite panel. Shortcut: F7."
        )
        self._btn_move_dir.clicked.connect(self._onMoveToOther)
        self._addCenterGroup(layout, self._btn_move_dir)

        self._btn_special = self._makeCenterButton(
            "Special transfers\n\n"
            "Copy or move while keeping folder structure relative to the "
            "active panel’s current folder (search root). Also copy relative "
            "or full paths to the clipboard."
        )
        self._btn_special.setPopupMode(QToolButton.InstantPopup)
        special_menu = QMenu(self._btn_special)
        act_copy_struct = special_menu.addAction("Copy keeping structure")
        act_copy_struct.setToolTip(
            "Copy selected items to the other panel, recreating paths under "
            "the active panel’s current folder."
        )
        act_copy_struct.triggered.connect(self._onSpecialCopyKeepStructure)
        act_move_struct = special_menu.addAction("Move keeping structure")
        act_move_struct.setToolTip(
            "Move selected items to the other panel, recreating paths under "
            "the active panel’s current folder."
        )
        act_move_struct.triggered.connect(self._onSpecialMoveKeepStructure)
        special_menu.addSeparator()
        act_rel_paths = special_menu.addAction("Copy relative paths")
        act_rel_paths.setToolTip(
            "Copy selected paths relative to the active panel’s current folder."
        )
        act_rel_paths.triggered.connect(self._onSpecialCopyRelativePaths)
        act_full_paths = special_menu.addAction("Copy full paths")
        act_full_paths.setToolTip("Copy absolute paths of the selection.")
        act_full_paths.triggered.connect(self._onSpecialCopyFullPaths)
        special_menu.addSeparator()
        act_compare = special_menu.addAction("Compare with other panel…")
        act_compare.setToolTip(
            "Compare the selected item with the matching path (or selection) "
            "on the other panel: size, file counts, and modified time."
        )
        act_compare.triggered.connect(lambda: self._onCompareWithOtherPanel())
        self._special_actions = (act_copy_struct, act_move_struct, act_rel_paths, act_full_paths, act_compare)
        self._btn_special.setMenu(special_menu)
        self._addCenterGroup(layout, self._btn_special)

        self._btn_swap = self._makeCenterButton(
            "Swap panes\n\n"
            "Exchange the left and right folder paths. Shortcut: Ctrl+Shift+S."
        )
        self._btn_swap.setText("\u21C4")
        self._btn_swap.clicked.connect(self._onSwapPanels)
        self._addCenterGroup(layout, self._btn_swap)

        self._btn_mirror = self._makeCenterButton("")
        self._btn_mirror.setText("\u21C9")
        self._btn_mirror.clicked.connect(self._onMirrorToOther)
        self._addCenterGroup(layout, self._btn_mirror)

        self._center_action_buttons = (
            self._btn_copy_dir,
            self._btn_move_dir,
            self._btn_special,
            self._btn_swap,
            self._btn_mirror,
        )

        layout.addStretch(1)

        self._updateDirectionButtons()
        return frame

    # --------------------------------------------------------
    # Method: _updateDirectionButtons
    # Purpose: Updates arrow direction on center buttons based
    #          on which panel is currently active.
    # --------------------------------------------------------
    def _updateDirectionButtons(self):
        to_right = self._active_panel == self._left_panel
        other = "right" if to_right else "left"
        arrow = "→" if to_right else "←"
        flow = "Left → Right" if to_right else "Right → Left"
        if hasattr(self, "_workspace") and self._bothExposed() and self._active_panel:
            target = self._workspace.docks[other]
            source = self._workspace.docks[self._active_panel.panelSide()]
            delta = target.mapToGlobal(target.rect().center()) - source.mapToGlobal(source.rect().center())
            if abs(delta.y()) > abs(delta.x()):
                arrow = "↓" if delta.y() > 0 else "↑"
            else:
                arrow = "→" if delta.x() > 0 else "←"
            flow = self._paneWidgets(other)[0].currentPath() or flow
        verb = "Extract" if self._active_panel and self._active_panel.isInArchive() else "Copy"
        self._setCenterIcon(self._btn_copy_dir, "copy", arrow)
        self._setCenterIcon(self._btn_move_dir, "move", arrow)
        from PyQt5.QtGui import QPainter, QPen, QColor, QIcon
        for button in (self._btn_copy_dir, self._btn_move_dir):
            pixmap = button.icon().pixmap(24, 24)
            if not pixmap.isNull():
                painter = QPainter(pixmap)
                painter.setPen(QPen(QColor("#ffffff"), 2))
                painter.drawText(pixmap.rect(), Qt.AlignBottom | Qt.AlignRight, arrow)
                painter.end()
                button.setIcon(QIcon(pixmap))
        self._btn_copy_dir.setAccessibleName(f"{verb} to {other} pane")
        self._btn_move_dir.setAccessibleName(f"Move to {other} pane")
        self._btn_special.setAccessibleName("Special transfers")
        self._btn_swap.setAccessibleName("Swap panes")
        self._btn_mirror.setAccessibleName("Mirror panes")
        self._btn_copy_dir.setToolTip(
            f"{verb} to {other} pane\n\n"
            f"{verb} selected items to the {other} panel. Flow: {flow}. Shortcut: F6."
        )
        self._btn_move_dir.setToolTip(
            "Move to other panel\n\n"
            f"Move selected items to the {other} panel. Flow: {flow}. Shortcut: F7."
        )
        if hasattr(self, "_btn_special"):
            self._setCenterIcon(self._btn_special, "special", arrow)
            self._btn_special.setToolTip(
                "Special transfers\n\n"
                f"Copy or move keeping structure to the {other} panel "
                f"(Flow: {flow}), or copy relative/full paths to the clipboard."
            )
        self._setCenterIcon(self._btn_swap, "swap", "\u21C4")
        self._setCenterIcon(self._btn_mirror, "mirror", "\u21C9")
        self._btn_copy_dir.setText(f"{verb} to {other} {arrow}")
        self._btn_move_dir.setText(f"Move to {other} {arrow}")
        self._applyCenterStripMode()

    # --------------------------------------------------------
    # Method: _setCenterIcon
    # Purpose: Draw the action icon, flipped when the arrow
    #          points left. The text arrow remains if the
    #          sheet did not load.
    # --------------------------------------------------------
    def _setCenterIcon(self, button, action_id, fallback):
        from action_icons import iconForAction

        point_left = fallback == "←"
        directional = action_id in ("copy", "move", "special")
        icon = iconForAction(action_id, mirrored=directional and point_left)
        if icon.isNull():
            button.setText(fallback)
            return
        button.setIcon(icon)
        button.setText("")
        button.setToolButtonStyle(Qt.ToolButtonIconOnly)

    # --------------------------------------------------------
    # Method: _initTransfers
    # Purpose: Non-blocking file transfer queue with a compact
    #          bottom row and optional details popup.
    # --------------------------------------------------------
    def _initTransfers(self):
        self._transfer_review = None
        self._transfer_queue = FileOperationQueue(self)
        self._transfer_queue.setParentWindow(self)
        self._transfers_details = None

        self._transfers_bar = TransfersBar(self)
        self._transfers_bar.cancelButton().clicked.connect(
            self._transfer_queue.cancelActive
        )
        self._transfers_bar.detailsRequested.connect(self._showTransfersDetails)

        self._transfer_queue.taskAdded.connect(self._onTransferTaskAdded)
        self._transfer_queue.taskUpdated.connect(self._onTransferTaskUpdated)
        self._transfer_queue.taskFinished.connect(self._onTransferTaskFinished)
        self._transfer_queue.queueIdle.connect(self._onTransferQueueIdle)

        self.centralWidget().layout().addWidget(self._transfers_bar)

    def _transferDetails(self):
        if self._transfers_details is None:
            self._transfers_details = TransfersDetailsDialog(
                self._transfer_queue, self
            )
        return self._transfers_details

    def _showTransfersDetails(self):
        if self._transfers_details is not None:
            self._transfers_details._rebuildRows()
        dialog = self._transferDetails()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _onTransferTaskAdded(self, task):
        self._transfers_bar.updateFromQueue(self._transfer_queue)
        self._tb_transfers.setVisible(self._transfer_queue.hasActiveWork() or bool(self._transfer_queue.issueCount()))
        if self._transfers_details is not None and self._transfers_details.isVisible():
            self._transfers_details.onTaskAdded(task)

    def _onTransferTaskUpdated(self, task):
        self._transfers_bar.updateFromQueue(self._transfer_queue)
        self._tb_transfers.setVisible(self._transfer_queue.hasActiveWork() or bool(self._transfer_queue.issueCount()))
        if self._transfers_details is not None and self._transfers_details.isVisible():
            self._transfers_details.onTaskUpdated(task)

    def _onTransferTaskFinished(self, task, success, message):
        self._transfers_bar.updateFromQueue(self._transfer_queue)
        self._tb_transfers.setVisible(self._transfer_queue.hasActiveWork() or bool(self._transfer_queue.issueCount()))
        if self._transfers_details is not None and self._transfers_details.isVisible():
            self._transfers_details.onTaskFinished(task, success, message)
        if getattr(task, 'transfer_result', None) is not None:
            # Individual paths may have moved, failed, or been renamed. Refresh
            # actual filesystem state instead of assuming every source moved.
            self._refreshBothPanels()
            self._showStatus(message, timeout=0 if task.issues else 5000)
            if task.issues and task.operation in ('copy', 'move') and not self._closing:
                self._transferDetails()._showIssues(task.id)
            return
        if not success:
            self._refreshBothPanels()
            if (
                getattr(task, "operation", "") == "extract"
                and isPasswordError(message)
                and getattr(task, "archive_path", "")
            ):
                if self._promptArchivePassword(task.archive_path):
                    self._showStatus("Password saved. Run the extract again.")
                    return
            cancelled = "cancel" in (message or "").lower()
            operation = getattr(task, "operation", "")
            if not cancelled and operation in (
                FileOperationWorker.OPERATION_COPY,
                FileOperationWorker.OPERATION_MOVE,
                FileOperationWorker.OPERATION_DELETE,
            ):
                self._showTransferFailure(operation, message)
                self._showStatus(message, timeout=0)
                return
            self._showStatus(message)
            return
        for panel in (self._left_panel, self._right_panel):
            result = panel.applyTransferResult(task)
            if result == "fallback":
                panel.refresh(force_rescan=True)
        self._showStatus(message)

    # --------------------------------------------------------
    # Method: _showTransferFailure
    # Purpose: Keep a failed copy, move, or delete on screen.
    #          The status line is one row and used to vanish.
    # --------------------------------------------------------
    def _showTransferFailure(self, operation, message):
        titles = {
            FileOperationWorker.OPERATION_COPY: "Copy failed",
            FileOperationWorker.OPERATION_MOVE: "Move failed",
            FileOperationWorker.OPERATION_DELETE: "Delete failed",
        }
        title = titles.get(operation, "Transfer failed")
        detail = message or "The operation failed."
        hint = explainFileError(detail)
        if hint:
            detail = f"{hint}\n\n{detail}"
        QMessageBox.warning(self, title, detail)

    def _onTransferQueueIdle(self):
        self._transfers_bar.updateFromQueue(self._transfer_queue)
        self._tb_transfers.setVisible(self._transfer_queue.hasActiveWork() or bool(self._transfer_queue.issueCount()))

    def _clearClipboard(self):
        self._clipboard_paths = []
        self._clipboard_mode = None
        clipboard = QApplication.clipboard()
        mime = clipboard.mimeData()
        if mime is not None and mime.hasUrls():
            clipboard.clear()

    def _clearClipboardIfUnchanged(self, original_paths):
        """Do not clear newer clipboard content after a background move."""
        def normalized(paths):
            return [os.path.normcase(os.path.normpath(path)) for path in paths]

        original = normalized(original_paths)
        if self._clipboard_mode == 'cut' and normalized(self._clipboard_paths) == original:
            self._clipboard_paths = []
            self._clipboard_mode = None
        clipboard = QApplication.clipboard()
        mime = clipboard.mimeData()
        if mime and mime.hasUrls():
            paths = [url.toLocalFile() for url in mime.urls() if url.isLocalFile()]
            if normalized(paths) == original and getClipboardDropEffect() == 'move':
                clipboard.clear()

    # --------------------------------------------------------
    # Method: _initBottomBar
    # Purpose: Creates the Total Commander-style bottom button
    #          bar with F-key shortcuts.
    # --------------------------------------------------------
    def _initBottomBar(self):
        self._bottom_bar = QFrame()
        self._bottom_bar.setObjectName("bottomBar")

        layout = QHBoxLayout(self._bottom_bar)
        layout.setContentsMargins(6, 2, 6, 2)
        layout.setSpacing(4)

        button_defs = [
            (
                "F2 Rename",
                self._onRename,
                "Rename\n\nRename the selected item in the active panel. Shortcut: F2.",
            ),
            (
                "F3 View",
                self._onViewFile,
                "View\n\nOpen the selected file in the built-in viewer. Shortcut: F3.",
            ),
            (
                "F4 Edit",
                self._onEditFile,
                "Edit\n\nOpen the selected file in the system editor. Shortcut: F4.",
            ),
            (
                "F5 Refresh pane",
                self._onRefreshActivePanel,
                "Refresh pane\n\nReload the listing for the active pane. Shortcut: F5.",
            ),
            (
                "F6 Copy",
                self._onCopyToOther,
                "Copy\n\nCopy selected items to the opposite panel. Shortcut: F6.",
            ),
            (
                "F7 Move",
                self._onMoveToOther,
                "Move\n\nMove selected items to the opposite panel. Shortcut: F7.",
            ),
            (
                "F8 New folder",
                self._onNewFolder,
                "New folder\n\nCreate a folder in the active panel. Shortcut: F8.",
            ),
            (
                "F9 Delete",
                self._onDelete,
                "Delete\n\nDelete selected items. Shortcut: F9.",
            ),
        ]

        self._bottom_button_specs = []
        for text, callback, tip in button_defs:
            btn = QPushButton(text)
            btn.setToolTip(tip)
            btn.setAccessibleName(tip.split("\n", 1)[0])
            btn.clicked.connect(callback)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            short = text.split(" ", 1)[0]
            self._bottom_button_specs.append((btn, text, short))
            layout.addWidget(btn, 1)

        self.centralWidget().layout().addWidget(self._bottom_bar)
        self._updateActionAvailability()

    # --------------------------------------------------------
    # Method: _initStatusBar
    # --------------------------------------------------------
    def _initStatusBar(self):
        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)
        self._status_info = ElidedStatusLabel("Ready")
        self._status_info.setObjectName("statusLabel")
        self._status_info.setMinimumWidth(0)
        self._status_info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._status_bar.addWidget(self._status_info, 1)

        self._drive_space_label = QLabel("")
        self._drive_space_label.setObjectName("statusLabel")
        self._status_bar.addPermanentWidget(self._drive_space_label)

    # --------------------------------------------------------
    # Method: _initShortcuts
    # Purpose: Registers all keyboard shortcuts.
    # --------------------------------------------------------
    def _initShortcuts(self):
        # Each entry owns both its displayed shortcuts and its dispatch target.
        specs = [
            ("rename", "Rename", "Selection", self._onRename, ["F2"], []),
            ("view", "View", "Active pane", self._onViewFile, ["F3"], []),
            ("edit", "Edit", "Selection", self._onEditFile, ["F4"], []),
            ("refresh", "Refresh pane", "Active pane", self._onRefreshActivePanel, ["F5"], []),
            ("copy", "Copy to other pane", "Selection → other pane", self._onCopyToOther, ["F6"], []),
            ("move", "Move to other pane", "Selection → other pane", self._onMoveToOther, ["F7"], []),
            ("new", "New folder", "Active pane", self._onNewFolder, ["F8"], []),
            ("delete", "Delete", "Selection", self._onDelete, ["F9", "Delete"], []),
            ("open", "Open selected item", "Selection", self._openSelectedItem, ["Return"], []),
            ("up", "Go to parent folder", "Active pane", self._onBackspace, ["Backspace"], []),
            ("address", "Edit path", "Active pane", self._onFocusAddressBar, ["Ctrl+L"], []),
            ("ancestors", "Show path ancestors", "Active pane", self._onBreadcrumbAncestors, ["Alt+Down"], []),
            ("switch", "Switch pane", "Both panes", self._onSwitchPanel, ["Tab"], []),
            ("select", "Select all", "Active pane", self._onSelectAll, ["Ctrl+A"], []),
            ("bookmark", "Bookmark folder", "Active pane", self._onAddBookmark, ["Ctrl+Shift+B"], []),
            ("cut", "Cut", "Selection", self._onCut, ["Ctrl+X"], []),
            ("clipboard", "Copy to clipboard", "Selection", self._onCopyToClipboard, ["Ctrl+C"], []),
            ("paste", "Paste", "Active pane", self._onPaste, ["Ctrl+V"], []),
            ("batch", "Batch rename…", "Active pane", self._onBatchRename, ["Ctrl+M"], []),
            ("swap", "Swap pane paths", "Both panes", self._onSwapPanels, ["Ctrl+Shift+S"], ["swap panes", "swap panels"]),
            ("mirror", "Mirror panes", "Both panes", self._onMirrorToOther, ["Ctrl+Shift+M"], []),
            ("quick", "Quick view", "Both panes", self._onToggleQuickView, ["Ctrl+Q"], []),
            ("newtab", "New tab", "Active pane", self._onNewTab, ["Ctrl+T"], []),
            ("closetab", "Close tab", "Active pane", self._onCloseTab, ["Ctrl+W"], []),
            ("nexttab", "Next tab", "Active pane", self._onNextTab, ["Ctrl+Tab"], []),
            ("prevtab", "Previous tab", "Active pane", self._onPreviousTab, ["Ctrl+Shift+Tab"], []),
            ("settings", "Settings", "Application", self._onOpenSettings, ["Ctrl+,"], []),
            ("commands", "Commands and shortcuts…", "Application", self._showCommands, ["Ctrl+Shift+P"], []),
            ("sidebar", "Show Bookmarks and Libraries", "Application", self._action_show_sidebar.trigger, [], ["sidebar", "show bookmarks", "show libraries"]),
            ("hidden", "Show hidden files", "Both panes", self._action_show_hidden.trigger, [], ["dotfiles"]),
            ("refreshboth", "Refresh both panes", "Both panes", self._onRefresh, [], []),
            ("fullpaths", "Copy full paths", "Selection", self._onSpecialCopyFullPaths, [], ["copy full path", "copy absolute path"]),
            ("relpaths", "Copy relative paths", "Selection", self._onSpecialCopyRelativePaths, [], []),
            ("folderpath", "Copy current folder path", "Active pane", lambda: self._active_panel._copyPathToClipboard(), [], []),
            ("copystruct", "Copy keeping structure", "Selection → other pane", self._onSpecialCopyKeepStructure, [], []),
            ("movestruct", "Move keeping structure", "Selection → other pane", self._onSpecialMoveKeepStructure, [], []),
            ("compare", "Compare with other pane…", "Selection → other pane", self._onCompareWithOtherPanel, [], []),
            ("filter", "Filter settings", "Active pane", lambda: self._active_panel._onOpenFilterOptions(), [], []),
            ("clearfilter", "Clear filter", "Active pane", lambda: self._active_panel.clearFilter(), [], []),
            ("columns", "Reset column layout", "Active pane", lambda: self._active_panel.resetColumnLayout(), [], []),
            ("filemanager", "Open in file manager", "Active pane", self._onOpenActivePathInExplorer, [], []),
            ("transfers", "Transfers", "Application", self._showTransfersDetails, [], []),
            ("about", "About", "Application", self._onAbout, [], []),
        ]
        for side, action in self._pane_actions.items():
            specs.append((side + "pane", action.text(), "Application", action.trigger, [], [f"hide {side} pane"]))
        self._commands = []
        self._two_pane_shortcuts = []
        for ident, name, scope, callback, keys, aliases in specs:
            sequences = [QKeySequence(key) for key in keys]
            command = dict(id=ident, name=lambda text=name: text, scope=scope,
                           callback=callback, keys=sequences, aliases=aliases)
            if ident == "copy":
                command["name"] = self._copyCommandName
                command["aliases"] = ["copy to other pane", "extract"]
            if ident == "move":
                command["name"] = lambda: self._transferCommandName("Move")
            if ident == "hidden":
                command["checked"] = self._action_show_hidden.isChecked
            if ident == "sidebar":
                command["keys"] = [self._action_show_sidebar.shortcut()]
                command["checked"] = self._action_show_sidebar.isChecked
            if ident in ("leftpane", "rightpane"):
                command["checked"] = self._pane_actions[ident[:-4]].isChecked
            self._commands.append(command)
            for sequence in sequences:
                action = QAction(self)
                action.setShortcut(sequence)
                action.triggered.connect(self._onEnterPressed if ident == "open" else callback)
                if scope == "Application":
                    action.setShortcutContext(Qt.WindowShortcut)
                    self.addAction(action)
                else:
                    action.setShortcutContext(Qt.WidgetWithChildrenShortcut)
                    for host in self._pane_hosts.values():
                        host.addAction(action)
                if ident in ("switch", "swap", "mirror", "quick"):
                    self._two_pane_shortcuts.append(action)

    def _copyCommandName(self):
        verb = "Extract" if self._active_panel and self._active_panel.isInArchive() else "Copy"
        return self._transferCommandName(verb)

    def _transferCommandName(self, verb):
        return f"{verb} to other pane" if self._bothExposed() else f"{verb} to folder…"

    def _commandUnavailable(self, command):
        ident = command["id"]
        panel = self._active_panel
        if not self._bothExposed():
            if ident in ("switch", "swap", "mirror", "quick", "compare"):
                return "Show both file panes to use this command"
            if ident == self._pane_layout + "pane":
                return "At least one file pane must stay visible"
        if command["scope"] == "Application":
            return ""
        if panel is None:
            return "No active pane"
        if self.isVisible() and not self._workspace.exposed(panel.panelSide()):
            return "Show the active file pane first"
        state = self._actionAvailability()
        stack = self._left_stack if panel is self._left_panel else self._right_stack
        if command["scope"] in ("Active pane", "Selection", "Selection → other pane", "Selection → folder") and stack.currentWidget() is not panel:
            return "Switch back to the file pane"
        key = {"copystruct": "copy", "movestruct": "move", "fullpaths": "paths",
               "relpaths": "paths"}.get(ident, ident)
        if ident in ("copystruct", "movestruct") and panel.isInArchive():
            return "The archive is read-only"
        other = self._getInactivePanel()
        if key in ("copy", "move") and other is not None and other.isInArchive():
            return "The destination archive is read-only"
        if key in state and not state[key]:
            if key in ("rename", "compare"):
                return "Select one item in a writable pane"
            return "This command is unavailable for the current selection or pane"
        if ident == "open" and len(panel.selectedEntries()) != 1:
            return "Select one item"
        if ident == "closetab" and self._tabsForActive().count() <= 1:
            return "The last tab stays open"
        if ident == "paste" and (panel.isInArchive() or not self._hasPasteSource()):
            return "No files to paste into this pane"
        if ident in ("cut", "clipboard") and not panel.selectedEntries():
            return "Select an item"
        if ident == "cut" and panel.isInArchive():
            return "The archive is read-only"
        if ident == "batch" and (panel.isInArchive() or not panel.proxyModel().rowCount()):
            return "No items available to rename"
        if ident == "clearfilter" and not panel._hasActiveFilter():
            return "No active filter"
        return ""

    def _showCommands(self):
        panel = self._active_panel
        if panel is None or panel.isRenaming():
            return
        focus = QApplication.focusWidget()
        dialog = CommandDialog(self._commands, self._commandUnavailable, self)
        accepted = dialog.exec_() == QDialog.Accepted
        command = dialog.chosen
        self._setActivePanel(panel)
        if focus and focus.isVisible() and focus.isEnabled():
            focus.setFocus()
        else:
            self._active_panel.activeItemView().setFocus()
        if accepted and command:
            command["callback"]()
        dialog.deleteLater()

    # --------------------------------------------------------
    # Method: _panelUsedSinceStartup
    # Purpose: True when the user opened another folder in this
    #          panel before the deferred state restore ran.
    # --------------------------------------------------------
    @staticmethod
    def _panelUsedSinceStartup(panel, tabs):
        if tabs.count() > 1:
            return True
        home = os.path.expanduser("~")
        current = panel.currentPath()
        if not current:
            return False
        return os.path.normcase(os.path.normpath(current)) != os.path.normcase(
            os.path.normpath(home)
        )

    # --------------------------------------------------------
    # Method: _restoreState
    # Purpose: Loads saved panel paths from state.json and
    #          navigates both panels to their last location.
    # --------------------------------------------------------
    def _restoreState(self):
        for side in ("left", "right"):
            if self._paneIsShown(side):
                self._restorePane(side)

    def _restorePane(self, side):
        if side not in self._panes_to_restore:
            return
        panel, tabs, _, _ = self._paneWidgets(side)
        keep_startup_path = self._panes_to_restore.pop(side)
        if keep_startup_path and self._panelUsedSinceStartup(panel, tabs):
            return

        state = self._settings.getPanelState(side)
        active = activeTabRecord(state)
        # Set listing options before loading the saved tab.
        panel.sourceModel().setShowHidden(self._settings.getSetting("show_hidden_files", False), reload=False)
        tabs.importState(state)
        if not isNavigablePath(active.get("current_path")):
            default_path = self._settings.getSetting(f"default_{side}_path", "")
            fallback = default_path if isNavigablePath(default_path) else os.path.expanduser("~")
            panel.navigateTo(fallback)
        fallback_widths = self._settings.getSetting("column_widths", {})
        if fallback_widths and not active.get("column_widths"):
            panel.applyColumnWidths(fallback_widths)

    # --------------------------------------------------------
    # Active Panel Management
    # --------------------------------------------------------
    def _setActivePanel(self, panel):
        if not self._paneIsShown(panel.panelSide()):
            return
        if self._active_panel == panel:
            return
        if self._active_panel:
            self._active_panel.setActive(False)
        self._active_panel = panel
        panel.setActive(True)
        if getattr(self, "_status_message_persistent", False):
            self._status_message_active = False
            self._status_message_persistent = False
        for tabs, pane in ((self._left_tabs, self._left_panel), (self._right_tabs, self._right_panel)):
            tabs.setProperty("paneActive", pane is panel)
            tabs.style().unpolish(tabs)
            tabs.style().polish(tabs)
            tabs.update()
        self._updateStatusBar()
        self._refreshDriveSpace()
        if hasattr(self, "_btn_copy_dir"):
            self._updateDirectionButtons()
        self._updateActionAvailability()

    def _actionAvailability(self):
        panel = self._active_panel
        if panel is None:
            return dict.fromkeys(("copy", "move", "rename", "delete", "edit", "view", "new", "paths", "compare"), False)
        stack = self._left_stack if panel is self._left_panel else self._right_stack
        ready = (stack.currentWidget() is panel and not panel.isRenaming()
                 and self._workspace.exposed(panel.panelSide()))
        entries = panel.selectedEntries()
        archive = panel.isInArchive()
        other = self._getInactivePanel()
        destination_ok = other is None or bool(other.currentPath()) and not other.isInArchive()
        copy = ready and bool(entries) and destination_ok
        if archive:
            copy = copy and bool(find7zExecutable())
        return {"copy": copy, "move": copy and not archive,
                "rename": ready and len(entries) == 1 and not archive,
                "delete": ready and bool(entries) and not archive,
                "edit": ready and any(not e["is_dir"] and not e.get("in_archive") for e in entries) and not archive,
                "view": ready, "new": ready and not archive,
                "paths": ready and bool(entries),
                "compare": other is not None and ready and len(entries) == 1 and not archive}

    def _updateActionAvailability(self, *args):
        if not hasattr(self, "_bottom_button_specs") or not self._active_panel:
            return
        state = self._actionAvailability()
        for button, key in zip((item[0] for item in self._bottom_button_specs),
                               ("rename", "view", "edit", "view", "copy", "move", "new", "delete")):
            button.setEnabled(state[key])
        self._btn_copy_dir.setEnabled(state["copy"])
        self._btn_move_dir.setEnabled(state["move"])
        for action, key in zip(self._special_actions, ("copy", "move", "paths", "paths", "compare")):
            action.setEnabled(state[key])

    def _getInactivePanel(self):
        if not self._bothExposed():
            return None
        if self._active_panel == self._left_panel:
            return self._right_panel
        return self._left_panel

    # --------------------------------------------------------
    # Method: _activePanelReady
    # Purpose: True when the active file panel is on screen. While
    #          quick view covers it, file actions would hit a hidden
    #          selection, so they are refused instead.
    # --------------------------------------------------------
    def _activePanelReady(self):
        if not self._active_panel or not self._paneIsShown(self._active_panel.panelSide()):
            return False
        if self.isVisible() and not self._workspace.exposed(self._active_panel.panelSide()):
            return False
        stack = self._left_stack if self._active_panel == self._left_panel else self._right_stack
        if stack.currentWidget() is not self._active_panel:
            self._showStatus("Switch back to the file panel to work with files.")
            return False
        return True

    # --------------------------------------------------------
    # Swap pane paths: left <-> right
    # --------------------------------------------------------
    def _onSwapPanels(self):
        if not self._bothExposed():
            return
        left_path = self._left_panel.currentPath()
        right_path = self._right_panel.currentPath()
        if not left_path or not right_path:
            return
        self._left_panel.navigateTo(right_path)
        self._right_panel.navigateTo(left_path)
        self._showStatus("Panes swapped.")

    # --------------------------------------------------------
    # Archives: browse is read-only. Extract and compress go
    # through the same transfer queue as copy and move.
    # --------------------------------------------------------
    def _require7z(self):
        if find7zExecutable():
            return True
        QMessageBox.information(self, "Archives", missing7zHint())
        return False

    def _promptArchivePassword(self, archive_path):
        """Ask once. Cancel is remembered until a later extract asks again."""
        if not archive_path:
            return False
        name = os.path.basename(archive_path)
        text, ok = QInputDialog.getText(
            self,
            "Password",
            f"Password for {name}:",
            QLineEdit.Password,
        )
        key = os.path.normcase(os.path.normpath(archive_path))
        if not ok:
            self._password_declined.add(key)
            return False
        setArchivePassword(archive_path, text)
        self._password_declined.discard(key)
        return True

    def _offerArchivePassword(self, panel):
        """After a listing, ask when the archive itself is encrypted
        or a member is marked encrypted. A cancelled prompt is not repeated
        until an extract fails."""
        current = panel.currentPath() or ""
        split = splitArchivePath(current)
        if not split:
            return
        archive_path = split[0]
        error = panel.sourceModel().loadError()
        failed = isPasswordError(error)
        encrypted_member = False
        if not failed and not getArchivePassword(archive_path):
            model = panel.sourceModel()
            for row in range(model.rowCount()):
                entry = model.entryAt(row)
                if entry and entry.get("encrypted"):
                    encrypted_member = True
                    break
        if not failed and not encrypted_member:
            return
        key = os.path.normcase(os.path.normpath(archive_path))
        if not failed and key in self._password_declined:
            return
        if not self._promptArchivePassword(archive_path):
            return
        if failed:
            panel.refresh(force_rescan=True)

    def _queueExtract(self, archive_path, destination, members, on_success=None):
        if not archive_path or not destination:
            self._showStatus("No destination folder.")
            return
        if splitArchivePath(destination):
            self._showStatus("Archive is read-only.")
            return
        if not self._require7z():
            return
        self._transfer_queue.enqueueExtract(
            archive_path,
            destination,
            members=members,
            password=getArchivePassword(archive_path),
            on_success=on_success,
        )
        if members:
            self._showStatus(f"Extract queued ({len(members)} item(s)).")
        else:
            self._showStatus("Extract queued.")

    def _extractMembers(self, paths, destination):
        """Extract panel paths that point inside one archive."""
        if not destination or splitArchivePath(destination):
            self._showStatus("Archive is read-only.")
            return
        if not os.path.isdir(destination):
            self._showStatus("No destination folder.")
            return
        groups = {}
        for path in paths:
            split = splitArchivePath(path)
            if not split or not split[1]:
                continue
            groups.setdefault(split[0], []).append(split[1])
        if not groups:
            self._showStatus("Nothing to extract.")
            return
        if len(groups) > 1:
            self._showStatus("Select items from one archive at a time.")
            return
        archive_path, members = next(iter(groups.items()))
        self._queueExtract(archive_path, destination, members)

    def _extractArchiveTo(self, archive_path, destination):
        if not isArchiveFile(archive_path):
            self._showStatus("Not an archive.")
            return
        self._queueExtract(archive_path, destination, None)

    def _onExtractArchiveToOther(self, archive_path):
        other = self._getInactivePanel()
        if other is not None:
            destination = other.currentPath()
            if destination and not other.isInArchive():
                self._extractArchiveTo(archive_path, destination)
            return
        source = os.path.dirname(archive_path)
        source_side = self._activePanelSideName()
        destination = self._chooseTransferFolder("Extract", source)
        if destination and self._reviewTransfer(
            "Extract", [archive_path], destination, source, source_side, chosen_folder=True,
        ):
            self._extractArchiveTo(archive_path, destination)

    def _openArchiveMember(self, entry):
        archive_path = entry.get("archive_path") or ""
        member = (entry.get("member") or "").replace("\\", "/")
        if not archive_path or not member:
            self._showStatus("Nothing to open.")
            return
        if entry.get("encrypted") and not getArchivePassword(archive_path):
            if not self._promptArchivePassword(archive_path):
                self._showStatus("Archive is encrypted.")
                return
        dest = os.path.join(archiveCacheDir(), "open-" + uuid.uuid4().hex[:12])
        base_name = os.path.basename(member)

        def _open_extracted():
            extracted = os.path.join(dest, base_name)
            if not os.path.exists(extracted):
                self._showStatus("Could not open the extracted file.")
                return
            try:
                QDesktopServices.openUrl(QUrl.fromLocalFile(extracted))
            except Exception as exc:
                QMessageBox.warning(self, "Error", f"Could not open file:\n{exc}")

        self._queueExtract(archive_path, dest, [member], on_success=_open_extracted)

    def _onCompress(self):
        if not self._activePanelReady():
            return
        if self._active_panel.isInArchive():
            self._showStatus("Archive is read-only.")
            return
        paths = self._active_panel.selectedPaths()
        if not paths:
            self._showStatus("No files selected.")
            return
        if not self._require7z():
            return
        other = self._getInactivePanel()
        dialog = CompressDialog(
            paths,
            self._active_panel.currentPath(),
            other.currentPath() if other else "",
            self,
        )
        if dialog.exec_() != QDialog.Accepted:
            return
        chosen = dialog.values()
        target = chosen["archive_path"]
        self._transfer_queue.enqueueCompress(
            paths,
            target,
            chosen["format"],
            chosen["level"],
            password=chosen.get("password") or "",
            base_dir=chosen.get("base_dir") or self._active_panel.currentPath(),
            replace_existing=chosen.get("replace", False),
            expected_destination=chosen.get("replace_signature"),
        )
        self._showStatus(f"Compress queued ({len(paths)} item(s)).")

    # --------------------------------------------------------
    # File Operation Handlers
    # --------------------------------------------------------
    def _onCopyToOther(self):
        self._transferSelected("Copy")

    def _onMoveToOther(self):
        self._transferSelected("Move")

    def _chooseTransferFolder(self, operation, start):
        return QFileDialog.getExistingDirectory(self, f"{operation} to folder", start)

    def _transferSelected(self, operation, *, keep_structure=False):
        if not self._activePanelReady() or self._active_panel.isRenaming():
            return
        if self._transfer_review is not None:
            self._transfer_review.raise_()
            return
        panel = self._active_panel
        archive = panel.isInArchive()
        if archive and (operation == "Move" or keep_structure):
            self._showStatus("Archive is read-only.")
            return

        relative_paths = None
        if keep_structure:
            specs, error = panel.selectedTransferSpecs()
            if error:
                self._showStatus(error)
                if "outside" in error.lower():
                    QMessageBox.warning(self, f"{operation} keeping structure", error)
                return
            paths = [item["full_path"] for item in specs]
            relative_paths = [item["relative_path"] for item in specs]
        else:
            paths = list(panel.selectedPaths())
        if not paths:
            self._showStatus("No files selected.")
            return

        source = panel.currentPath() or ""
        source_side = panel.panelSide().capitalize()
        search_root = panel.sourceModel().isRecursive()
        other = self._getInactivePanel()
        operation = "Extract" if archive else operation
        chosen_folder = other is None
        if chosen_folder:
            start = source
            if archive:
                split = splitArchivePath(source)
                if not split:
                    self._showStatus("Archive is missing.")
                    return
                start = os.path.dirname(split[0])
            destination = self._chooseTransferFolder(operation, start)
            if not destination:
                return
        else:
            destination = other.currentPath()
            if not destination:
                self._showStatus("No destination folder.")
                return
            if other.isInArchive():
                self._showStatus("Archive is read-only.")
                return

        if (chosen_folder or not archive) and not self._reviewTransfer(
            operation, paths, destination, source, source_side, relative_paths,
            search_root=search_root, chosen_folder=chosen_folder,
        ):
            return
        if archive:
            self._extractMembers(paths, destination)
            return
        enqueue = self._transfer_queue.enqueueCopy if operation == "Copy" else self._transfer_queue.enqueueMove
        enqueue(paths, destination, relative_paths=relative_paths)
        label = f"{operation} (structure)" if keep_structure else operation
        self._showStatus(f"{label} queued ({len(paths)} item(s)).")

    def _reviewTransfer(self, operation, paths, destination, source, source_side,
                        relative_paths=None, *, search_root=False, chosen_folder=False):
        dialog = TransferReviewDialog(
            operation, paths, source, destination, source_side, relative_paths, self,
            search_root=search_root, chosen_folder=chosen_folder,
        )
        self._transfer_review = dialog
        try:
            return dialog.exec_() == QDialog.Accepted
        finally:
            self._transfer_review = None
            dialog.deleteLater()

    def _onSpecialCopyKeepStructure(self):
        self._transferSelected("Copy", keep_structure=True)

    def _onSpecialMoveKeepStructure(self):
        self._transferSelected("Move", keep_structure=True)

    def _onSpecialCopyRelativePaths(self):
        if not self._active_panel:
            return
        specs, err = self._active_panel.selectedTransferSpecs()
        if err or not specs:
            self._showStatus(err or "No files selected.")
            return
        text = "\n".join(s["relative_path"] for s in specs)
        QApplication.clipboard().setText(text)
        self._showStatus(f"Copied {len(specs)} relative path(s).")

    def _onSpecialCopyFullPaths(self):
        if not self._active_panel:
            return
        paths = self._active_panel.selectedPaths()
        if not paths:
            self._showStatus("No files selected.")
            return
        QApplication.clipboard().setText("\n".join(paths))
        self._showStatus(f"Copied {len(paths)} full path(s).")

    # --------------------------------------------------------
    # Method: _onCompareWithOtherPanel
    # Purpose: Open side-by-side compare for active selection vs
    #          counterpart under the other panel (or its selection).
    # --------------------------------------------------------
    def _onCompareWithOtherPanel(self, panel=None):
        from compare_paths_dialog import ComparePathsDialog

        if not self._bothExposed():
            return
        active = panel or self._active_panel
        if not active:
            return
        self._setActivePanel(active)
        entries = active.selectedEntries()
        if not entries:
            self._showStatus("Select an item to compare.")
            return
        if len(entries) > 1:
            self._showStatus("Select a single item to compare.")
            return

        entry = entries[0]
        left_path = entry.get("full_path") or ""
        other = self._getInactivePanel()
        other_root = other.currentPath() if other else ""
        right_path = ""

        # Prefer same relative path under the other panel's root.
        rel = ""
        if active.sourceModel().isRecursive():
            rel = (entry.get("name") or "").replace("/", os.sep).strip()
        if not rel:
            try:
                root = active.currentPath() or ""
                if root and left_path:
                    rel = os.path.relpath(left_path, root).replace("/", os.sep)
                    if rel.startswith(".." + os.sep) or rel == "..":
                        rel = ""
            except ValueError:
                rel = ""
        if other_root and rel and rel not in (".", ""):
            parts = [p for p in rel.split(os.sep) if p and p != "."]
            if parts and ".." not in parts:
                right_path = os.path.normpath(os.path.join(other_root, *parts))

        # Fall back to other panel's single selection.
        if not right_path or not os.path.lexists(right_path):
            other_entries = other.selectedEntries() if other else []
            if len(other_entries) == 1:
                right_path = other_entries[0].get("full_path") or right_path

        if not right_path:
            QMessageBox.information(
                self,
                "Compare with other panel",
                "Could not resolve a counterpart on the other panel.\n\n"
                "Open the matching folder on the other side (same relative path "
                "under that panel’s root), or select one item there to compare.",
            )
            return

        dlg = ComparePathsDialog(
            left_path,
            right_path,
            left_title="Active panel",
            right_title="Other panel",
            parent=self,
        )
        dlg.exec_()

    def _onDelete(self):
        if not self._activePanelReady() or self._active_panel.isRenaming():
            return
        if self._active_panel.isInArchive():
            self._showStatus("Archive is read-only.")
            return
        paths = self._active_panel.selectedPaths()
        if not paths:
            self._showStatus("No files selected.")
            return

        confirm = self._settings.getSetting("confirm_delete", True)
        if confirm:
            names = "\n".join(os.path.basename(p) for p in paths[:10])
            if len(paths) > 10:
                names += f"\n... and {len(paths) - 10} more"
            reply = QMessageBox.question(
                self,
                "Confirm Delete",
                f"Are you sure you want to delete {len(paths)} item(s)?\n\n{names}",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                self._showStatus("Delete cancelled.")
                return

        self._transfer_queue.enqueueDelete(paths)
        self._showStatus(f"Delete queued ({len(paths)} item(s)).")

    def _onRename(self):
        if not self._activePanelReady():
            return
        if self._active_panel.isInArchive():
            self._showStatus("Archive is read-only.")
            return
        if self._active_panel.isRenaming():
            return
        self._active_panel.startRename()

    def _onFolderCreatedFromPanel(self, folder_name):
        self._showStatus(f"Created folder: {folder_name}")

    def _onNewFolder(self):
        if not self._activePanelReady():
            return
        if self._active_panel.isInArchive():
            self._showStatus("Archive is read-only.")
            return
        self._active_panel.createNewFolder()

    # --------------------------------------------------------
    # Batch rename…: Opens the multi-rename dialog.
    # If files are selected, operates on selection only.
    # Otherwise operates on the rows currently visible in the panel.
    # --------------------------------------------------------
    def _onBatchRename(self):
        if not self._activePanelReady():
            return
        if self._active_panel.isInArchive():
            self._showStatus("Archive is read-only.")
            return
        current_dir = self._active_panel.currentPath()
        if not current_dir:
            return

        entries = self._active_panel.selectedEntries()
        if not entries:
            proxy = self._active_panel.proxyModel()
            model = self._active_panel.sourceModel()
            entries = []
            for row in range(proxy.rowCount()):
                source_index = proxy.mapToSource(proxy.index(row, 0))
                entry = model.entryAt(source_index.row())
                if entry is not None:
                    entries.append(entry)

        if not entries:
            self._showStatus("No files to rename.")
            return

        dialog = BatchRenameDialog(entries, current_dir, self)
        if dialog.exec_() == QDialog.Accepted:
            self._refreshBothPanels()
            self._showStatus(f"Batch rename complete.")

    # --------------------------------------------------------
    # F5: Refresh active panel only (Explorer-style)
    # --------------------------------------------------------
    def _onRefreshActivePanel(self):
        if not self._active_panel:
            return
        self._active_panel.refresh()
        self._showStatus("Refreshed.")

    # --------------------------------------------------------
    # Enter Key: The address bar opens the typed path. While
    # renaming, Enter commits the name. Otherwise Enter opens
    # the selected file or folder.
    # --------------------------------------------------------
    def _onEnterPressed(self):
        if not self._active_panel:
            return
        focus = QApplication.focusWidget()
        for panel in (self._left_panel, self._right_panel):
            if focus is panel.pathEdit():
                panel.commitPath()
                return
        if self._active_panel.isRenaming():
            self._active_panel.commitRename()
            return
        self._openSelectedItem()

    def _openSelectedItem(self):
        if not self._activePanelReady():
            return
        entries = self._active_panel.selectedEntries()
        if len(entries) == 1:
            entry = entries[0]
            if entry["is_dir"]:
                self._active_panel.navigateTo(entry["full_path"])
            elif isArchiveFile(entry.get("full_path")) and not entry.get("in_archive"):
                if find7zExecutable():
                    self._active_panel.navigateTo(entry["full_path"])
                else:
                    self._onFileOpen(entry)
            else:
                self._onFileOpen(entry)

    # --------------------------------------------------------
    # Open file with system default application
    # --------------------------------------------------------
    def _onFileOpen(self, entry):
        if entry.get("in_archive"):
            self._openArchiveMember(entry)
            return
        path = entry.get("full_path") or ""
        if isArchiveFile(path) and not find7zExecutable():
            QMessageBox.information(self, "Archives", missing7zHint())
        try:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Could not open file:\n{e}")

    # --------------------------------------------------------
    # Method: _onViewFile
    # Purpose: F3. Open the built-in viewer for the selected file.
    # --------------------------------------------------------
    def _onViewFile(self):
        if not self._activePanelReady():
            return
        entry = self._active_panel.primaryFileEntry()
        if (
            entry
            and entry.get("in_archive")
            and entry.get("encrypted")
            and not getArchivePassword(entry.get("archive_path") or "")
        ):
            if not self._promptArchivePassword(entry.get("archive_path") or ""):
                self._showStatus("Archive is encrypted.")
                return
        if self._viewer_window is None:
            self._viewer_window = FileViewerWindow(self)
        self._viewer_window.viewPanelFile(self._active_panel)

    # --------------------------------------------------------
    # Method: _onEditFile
    # Purpose: F4. Open the selected file in the system editor.
    # --------------------------------------------------------
    def _onEditFile(self):
        if not self._activePanelReady():
            return
        entry = self._active_panel.primaryFileEntry()
        if entry is None:
            self._showStatus("Select a file to edit.")
            return
        if entry.get("in_archive") or pathInsideArchive(entry.get("full_path")):
            self._showStatus("Archive is read-only. Extract the file first.")
            return
        ok, message = openInSystemEditor(entry["full_path"])
        if not ok:
            QMessageBox.warning(self, "Edit", message or "Could not open the editor.")

    # --------------------------------------------------------
    # Method: _onToggleQuickView
    # Purpose: Ctrl+Q. Show the active panel's file in the
    #          other panel, or hide quick view if it is on.
    # --------------------------------------------------------
    def _onToggleQuickView(self):
        other = self._getInactivePanel()
        if self._active_panel is None or other is None:
            return
        left_on = self._left_stack.currentWidget() is self._left_quick_view
        right_on = self._right_stack.currentWidget() is self._right_quick_view
        if left_on or right_on:
            self._showFilePanel("left" if left_on else "right")
            self._showStatus("Quick view off.")
            return

        stack = self._left_stack if other is self._left_panel else self._right_stack
        viewer = self._left_quick_view if other is self._left_panel else self._right_quick_view
        stack.setCurrentWidget(viewer)
        self._refreshQuickView(self._active_panel)
        self._updateActionAvailability()
        self._showStatus("Quick view on. Ctrl+Q hides it.")

    # --------------------------------------------------------
    # Method: _onNewTabFor
    # Purpose: Open another tab on one panel and make that panel
    #          active. The file list is shown first, so the click
    #          still works while quick view or a library is up.
    # Input: side (str) - "left" or "right".
    # --------------------------------------------------------
    def _onNewTabFor(self, side):
        if side == "right":
            panel = self._right_panel
            tabs = self._right_tabs
        else:
            side = "left"
            panel = self._left_panel
            tabs = self._left_tabs
        self._showFilePanel(side)
        self._setActivePanel(panel)
        tabs.newTab()

    # --------------------------------------------------------
    # Method: _onNewTab
    # Purpose: Ctrl+T. Another tab on the active panel's folder.
    # --------------------------------------------------------
    def _onNewTab(self):
        if self._active_panel is self._right_panel:
            side = "right"
        elif self._active_panel is self._left_panel:
            side = "left"
        else:
            return
        self._onNewTabFor(side)

    def _onCloseTab(self):
        if not self._activePanelReady():
            return
        if not self._tabsForActive().closeTab():
            self._showStatus("The last tab stays open.")

    def _onNextTab(self):
        if not self._active_panel:
            return
        self._tabsForActive().selectRelative(1)

    def _onPreviousTab(self):
        if not self._active_panel:
            return
        self._tabsForActive().selectRelative(-1)

    def _openInNewTab(self, panel, path):
        tabs = self._left_tabs if panel is self._left_panel else self._right_tabs
        side = "left" if panel is self._left_panel else "right"
        self._showFilePanel(side)
        if not tabs.openInNewTab(path):
            self._showStatus("That folder cannot be opened.")
            return False
        self._setActivePanel(panel)
        self._showStatus(f"Opened in a new tab: {path}")
        return True

    # --------------------------------------------------------
    # Method: _refreshQuickView
    # Purpose: If the other panel is showing quick view, update
    #          it to the source panel's selected file.
    # --------------------------------------------------------
    def _refreshQuickView(self, source_panel):
        if source_panel is self._left_panel:
            viewer = self._right_quick_view
            stack = self._right_stack
        else:
            viewer = self._left_quick_view
            stack = self._left_stack
        if stack.currentWidget() is not viewer:
            return
        entry = source_panel.primaryFileEntry()
        if entry is None:
            viewer.clear("Select a file to preview.")
            return
        viewer.showPath(entry["full_path"])

    # --------------------------------------------------------
    # Navigation
    # --------------------------------------------------------
    def _onBackspace(self):
        if not self._activePanelReady() or self._active_panel.isRenaming():
            return
        self._active_panel.goUp()

    def _onFocusAddressBar(self):
        if self._active_panel:
            self._active_panel.editPath()

    def _onBreadcrumbAncestors(self):
        if self._active_panel:
            self._active_panel.showAncestorMenu()

    def _onSwitchPanel(self):
        other = self._getInactivePanel()
        if other is not None:
            self._showFilePanel(other.panelSide())
            self._setActivePanel(other)
            other.activeItemView().setFocus()

    # --------------------------------------------------------
    # Clipboard Operations
    # --------------------------------------------------------
    def _onCut(self):
        if not self._activePanelReady():
            return
        if self._active_panel.isInArchive():
            self._showStatus("Archive is read-only.")
            return
        self._clipboard_paths = self._active_panel.selectedPaths()
        self._clipboard_mode = "cut"
        if self._clipboard_paths:
            self._syncNativeFileClipboard()
            self._showStatus(f"Cut {len(self._clipboard_paths)} item(s)")

    def _onCopyToClipboard(self):
        if not self._activePanelReady():
            return
        if self._active_panel.isInArchive():
            self._showStatus("Archive is read-only. Use Extract to copy files out.")
            return
        self._clipboard_paths = self._active_panel.selectedPaths()
        self._clipboard_mode = "copy"
        if self._clipboard_paths:
            self._syncNativeFileClipboard()
            self._showStatus(f"Copied {len(self._clipboard_paths)} item(s) to clipboard")

    def _pathsFromOsClipboard(self):
        """
        Return (paths, mode) from the OS file clipboard (local file URLs).
        mode is 'copy' or 'cut' (Windows Explorer cut sets move → 'cut').
        Returns ([], None) if the clipboard has no usable file paths.
        """
        md = QApplication.clipboard().mimeData()
        if not md or not md.hasUrls():
            return [], None
        paths = []
        for u in md.urls():
            if u.isLocalFile():
                p = os.path.normpath(u.toLocalFile())
                if p and os.path.exists(p):
                    paths.append(p)
        if not paths:
            return [], None
        seen = set()
        uniq = []
        for p in paths:
            if p not in seen:
                seen.add(p)
                uniq.append(p)
        paths = uniq

        mode = "copy"
        eff = getClipboardDropEffect()
        if eff == "move":
            mode = "cut"
        return paths, mode

    def _hasPasteSource(self):
        if self._clipboard_paths:
            return True
        paths, _ = self._pathsFromOsClipboard()
        return bool(paths)

    def _onPaste(self):
        if not self._activePanelReady():
            return
        if self._active_panel.isInArchive():
            self._showStatus("Archive is read-only.")
            return

        dest = self._active_panel.currentPath()
        if not dest:
            return

        os_paths, os_mode = self._pathsFromOsClipboard()
        if os_paths:
            if os_mode == "cut":
                self._transfer_queue.enqueueMove(
                    os_paths,
                    dest,
                    on_success=lambda paths=tuple(os_paths): self._clearClipboardIfUnchanged(paths),
                    clear_clipboard_on_success=True,
                )
                self._showStatus(f"Move queued ({len(os_paths)} item(s)).")
            else:
                self._transfer_queue.enqueueCopy(os_paths, dest)
                self._showStatus(f"Copy queued ({len(os_paths)} item(s)).")
            return

        self._clipboard_paths = [p for p in self._clipboard_paths if os.path.exists(p)]
        if not self._clipboard_paths:
            self._showStatus("Nothing to paste.")
            return

        if self._clipboard_mode == "copy":
            self._transfer_queue.enqueueCopy(self._clipboard_paths, dest)
            self._showStatus(f"Copy queued ({len(self._clipboard_paths)} item(s)).")
        elif self._clipboard_mode == "cut":
            self._transfer_queue.enqueueMove(
                self._clipboard_paths,
                dest,
                on_success=lambda paths=tuple(self._clipboard_paths): self._clearClipboardIfUnchanged(paths),
                clear_clipboard_on_success=True,
            )
            self._showStatus(f"Move queued ({len(self._clipboard_paths)} item(s)).")
        else:
            return

    # --------------------------------------------------------
    # Method: _syncNativeFileClipboard
    # Purpose: Mirrors the app clipboard to the Windows shell
    #          clipboard so files can be pasted into Explorer.
    # --------------------------------------------------------
    def _syncNativeFileClipboard(self):
        if not self._clipboard_paths or self._clipboard_mode not in ("copy", "cut"):
            return False
        return setFileClipboard(self._clipboard_paths, self._clipboard_mode)

    # --------------------------------------------------------
    # Select All
    # --------------------------------------------------------
    def _onSelectAll(self):
        if self._active_panel:
            self._active_panel.activeItemView().selectAll()

    # --------------------------------------------------------
    # View
    # --------------------------------------------------------
    def _onRefresh(self):
        self._left_panel.refresh(force_rescan=True)
        self._right_panel.refresh(force_rescan=True)
        self._showStatus("Refreshed.")

    def _onToggleHidden(self, checked):
        self._settings.setSetting("show_hidden_files", checked)
        self._left_panel.setShowHidden(checked)
        self._right_panel.setShowHidden(checked)

    def _onOpenSettings(self):
        if not self._finishEditing():
            return
        dialog = SettingsDialog(
            self._settings,
            self,
            on_theme_preview=self._previewTheme,
        )
        dialog.profileImported.connect(self._onSettingsProfileImported)
        if dialog.exec_() != QDialog.Accepted:
            return

        values = dialog.values()
        for key, value in values.items():
            self._settings.setSetting(key, value)

        self._applySettingsValues(values)
        saved = self._settings.saveSettings()
        self._updateMirrorTooltips()
        if self._warnIfSaveFailed(saved):
            self._showStatus("Settings saved.")

    # --------------------------------------------------------
    # Method: _previewTheme
    # Purpose: Paint a theme while the theme list is open.
    #          Font size and density stay as they are saved.
    # --------------------------------------------------------
    def _previewTheme(self, theme_id):
        app = QApplication.instance()
        applyTheme(
            app,
            theme_id,
            int(self._settings.getSetting("font_size", 10)),
            self._settings.getSetting("ui_scale", 100),
        )
        self._applyUiMetrics()
        self._refreshThemedIcons()

    # --------------------------------------------------------
    # Method: _applySettingsValues
    # Purpose: Apply display and file-list settings from a values dict.
    # --------------------------------------------------------
    def _applySettingsValues(self, values):
        self._action_show_hidden.setChecked(values["show_hidden_files"])
        date_format = resolve_date_modified_format_key(
            values.get(
                "date_modified_format",
                self._settings.getSetting("date_modified_format", DEFAULT_DATE_MODIFIED_FORMAT),
            )
        )
        for panel in (self._left_panel, self._right_panel):
            if panel._source_model.showHiddenFiles() != values["show_hidden_files"]:
                panel.setShowHidden(values["show_hidden_files"])
            panel.applyDateModifiedFormat(date_format, persist=False)

        if "cache_recursive_scans" in values:
            from scan_cache import setScanCacheEnabled

            setScanCacheEnabled(bool(values["cache_recursive_scans"]))

        auto_refresh = bool(self._settings.getSetting("auto_refresh_panels", True))
        self._left_panel.setAutoRefreshEnabled(auto_refresh)
        self._right_panel.setAutoRefreshEnabled(auto_refresh)

        app = QApplication.instance()
        applyTheme(
            app,
            values["theme_mode"],
            int(values["font_size"]),
            values["ui_scale"],
        )
        self._applyUiMetrics()
        self._left_panel.relayoutColumns()
        self._right_panel.relayoutColumns()
        self._refreshThemedIcons()

    # --------------------------------------------------------
    # Method: _refreshThemedIcons
    # Purpose: Folders take the accent of the theme just applied.
    #          File-type pictures stay as drawn on the sheet.
    # --------------------------------------------------------
    def _refreshThemedIcons(self):
        from action_icons import applyThemeIconColors, setIconSet
        from file_icons import applyThemeAccent

        setIconSet(self._settings.getSetting("action_icon_set", "tile"))
        accent_changed = applyThemeAccent()
        applyThemeIconColors()
        self._applyToolbarIcons()
        if hasattr(self, "_sidebar_rail"):
            self._sidebar_rail.refreshIcons()
        self._updateDirectionButtons()
        if hasattr(self, "_left_panel"):
            self._left_panel.applyActionIcons()
            self._right_panel.applyActionIcons()
        if not accent_changed:
            return
        self._left_panel.refreshItemIcons()
        self._right_panel.refreshItemIcons()
        if hasattr(self, "_bookmarks_panel"):
            self._bookmarks_panel.refreshIcons()

    # --------------------------------------------------------
    # Method: _applyToolbarIcons
    # Purpose: Put the chosen action-icon set on the toolbar.
    #          Copy and Move point toward the other panel.
    # --------------------------------------------------------
    def _applyToolbarIcons(self):
        from action_icons import iconForAction

        point_left = self._active_panel is self._right_panel
        mapping = (
            (getattr(self, "_tb_batch_rename", None), "batch_rename", False),
            (getattr(self, "_tb_bookmark", None), "bookmark", False),
            (getattr(self, "_tb_open_explorer", None), "reveal", False),
            (getattr(self, "_tb_refresh", None), "refresh", False),
            (getattr(self, "_tb_settings", None), "settings", False),
        )
        for action, action_id, directional in mapping:
            if action is None:
                continue
            icon = iconForAction(action_id, mirrored=directional and point_left)
            if not icon.isNull():
                action.setIcon(icon)

    # --------------------------------------------------------
    # Method: _onSettingsProfileImported
    # Purpose: Refresh UI after Import from the Settings dialog.
    # --------------------------------------------------------
    def _onSettingsProfileImported(self):
        values = {
            "theme_mode": self._settings.getSetting("theme_mode", "dark"),
            "font_size": int(self._settings.getSetting("font_size", 10)),
            "ui_scale": self._settings.getSetting("ui_scale", 100),
            "show_hidden_files": self._settings.getSetting("show_hidden_files", False),
        }
        self._panes_to_restore.update(left=False, right=False)
        self._applyPaneLayout(self._settings.getPaneLayout(), restore=False)
        self._applySettingsValues(values)
        self._restoreState()
        self._bookmarks_panel.loadStructure()
        self._rebuildBookmarksMenu()
        self._resetLibraryDiscovery()
        self._library_manager.initializeValues()
        self._workspace.load(self._settings.getSidebarState())
        self._restoreSidebarState()
        self._maybeScanLibraries()
        if not self._library_discovery_started:
            self._reloadLibrariesPanel(self._settings.getSidebarState().get("active_library_id", ""))
        self._updateMirrorTooltips()
        self._showStatus("Profile imported.")

    # --------------------------------------------------------
    # Bookmarks
    # --------------------------------------------------------
    def _getActivePanelPath(self):
        if self._active_panel:
            return self._active_panel.currentPath()
        return ""

    def _onAddBookmark(self, panel=None):
        # The shortcut is a QAction, so triggered passes a bool.
        if not isinstance(panel, FilePanel):
            panel = None
        target = panel if panel is not None else self._active_panel
        if target is None:
            return
        path = target.currentPath()
        if not path:
            return

        default_name = os.path.basename(path) or path
        name, ok = QInputDialog.getText(
            self, "Add Bookmark", "Bookmark name:", text=default_name
        )
        if ok and name.strip():
            self._settings.addBookmark(name.strip(), path, kind="folder")
            self._bookmarks_panel.loadStructure()
            self._rebuildBookmarksMenu()
            self._showStatus(f"Bookmarked: {name.strip()}")

    def _onAddFileBookmark(self, entry):
        """Add the selected file as a bookmark (double-click in bookmarks pane will run it)."""
        path = entry.get("full_path")
        if not path or not os.path.isfile(path):
            return
        default_name = entry.get("name", os.path.basename(path))
        name, ok = QInputDialog.getText(
            self, "Add File Bookmark", "Bookmark name:", text=default_name
        )
        if ok and name.strip():
            self._settings.addBookmark(name.strip(), path, kind="file")
            self._bookmarks_panel.loadStructure()
            self._rebuildBookmarksMenu()
            self._showStatus(f"Bookmarked: {name.strip()}")

    def _rebuildBookmarksMenu(self):
        self._bookmarks_menu.clear()

        add_action = QAction("Add Current Folder...", self)
        add_action.setToolTip(
            "Add bookmark\n\n"
            "Save the active panel’s current folder as a named bookmark."
        )
        add_action.triggered.connect(self._onAddBookmark)
        self._bookmarks_menu.addAction(add_action)

        self._bookmarks_menu.addSeparator()

        export_action = QAction("Export Bookmarks...", self)
        export_action.setToolTip(
            "Export bookmarks\n\n"
            "Save the bookmark list to a JSON file you can keep or copy to another computer."
        )
        export_action.triggered.connect(self._onExportBookmarks)
        self._bookmarks_menu.addAction(export_action)

        import_action = QAction("Import Bookmarks...", self)
        import_action.setToolTip(
            "Import bookmarks\n\n"
            "Replace the list or merge bookmarks from a JSON file."
        )
        import_action.triggered.connect(self._onImportBookmarks)
        self._bookmarks_menu.addAction(import_action)

        self._bookmarks_menu.addSeparator()

        bookmarks = self._settings.getBookmarks()
        if not bookmarks:
            empty_action = QAction("(no bookmarks)", self)
            empty_action.setToolTip(
                "No bookmarks\n\nUse “Add Current Folder…” to create your first bookmark."
            )
            empty_action.setEnabled(False)
            self._bookmarks_menu.addAction(empty_action)
        else:
            for bm in bookmarks:
                bm_name = bm.get("name", "")
                bm_path = bm.get("path", "")
                action = QAction(f"{bm_name}  \u2192  {bm_path}", self)
                action.setToolTip(
                    "Go to bookmark\n\n"
                    f"Open this path: {bm_path}"
                )
                action.setData(bm_path)
                action.triggered.connect(self._onBookmarkClicked)
                self._bookmarks_menu.addAction(action)

            self._bookmarks_menu.addSeparator()
            manage_action = QAction("Remove a Bookmark...", self)
            manage_action.setToolTip(
                "Remove bookmark\n\nChoose a bookmark to delete from the list."
            )
            manage_action.triggered.connect(self._onRemoveBookmark)
            self._bookmarks_menu.addAction(manage_action)

    def _onBookmarkClicked(self):
        action = self.sender()
        if not action:
            return
        path = action.data()
        if not path:
            return
        if os.path.isfile(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        elif os.path.isdir(path) and self._active_panel:
            self._active_panel.navigateTo(path)

    def _onBookmarkPanelActivated(self, path):
        """Navigate the active pane to the clicked bookmark path."""
        if self._active_panel and path and os.path.isdir(path):
            self._active_panel.navigateTo(path)

    def _onBookmarksStructureChanged(self, structure):
        """Persist bookmarks structure when user reorders or edits in the panel."""
        self._settings.setBookmarksStructure(structure, user_edit=True)
        self._rebuildBookmarksMenu()

    def _onExportBookmarks(self):
        if hasattr(self, "_bookmarks_panel"):
            self._bookmarks_panel.exportBookmarksInteractive()

    def _onImportBookmarks(self):
        if hasattr(self, "_bookmarks_panel"):
            self._bookmarks_panel.importBookmarksInteractive()

    def _onRemoveBookmark(self):
        bookmarks = self._settings.getBookmarks()
        if not bookmarks:
            return

        names = [f"{bm['name']} -> {bm['path']}" for bm in bookmarks]
        from PyQt5.QtWidgets import QInputDialog
        item, ok = QInputDialog.getItem(
            self, "Remove Bookmark", "Select bookmark to remove:", names, 0, False
        )
        if ok and item:
            idx = names.index(item)
            self._settings.removeBookmark(bookmarks[idx]["path"])
            self._bookmarks_panel.loadStructure()
            self._rebuildBookmarksMenu()
            self._showStatus("Bookmark removed.")

    # --------------------------------------------------------
    # Libraries / Fields
    # --------------------------------------------------------
    def _reloadLibrariesPanel(self, selected_library_id=None):
        if self._reloading_libraries:
            return
        self._reloading_libraries = True
        try:
            if selected_library_id is None:
                selected_library_id = (
                    self._libraries_panel.selectedLibraryId()
                    or self._settings.getSidebarState().get("active_library_id", "")
                )
            libraries = self._library_manager.displayLibraries()
            known = {library.get("id", "") for library in libraries}
            if selected_library_id not in known:
                selected_library_id = libraries[0].get("id", "") if libraries else ""
            folders = []
            fields = []
            suggestions = {}
            self._library_counts = {}
            if selected_library_id:
                folders = self._library_manager.findFolders(
                    selected_library_id, folder_availability=self._library_folder_availability,
                )
                fields = self._library_manager.getFields(selected_library_id)
                suggestions, self._library_counts = self._library_manager.valueIndex(selected_library_id)
            self._libraries_panel.setData(
                libraries, folders, fields, suggestions, selected_library_id, self._library_counts
            )
        finally:
            self._reloading_libraries = False

    def _onActiveLibraryChanged(self, library_id):
        if self._reloading_libraries:
            self._saveSidebarState(write=True)
            return
        if not self._finishEditing():
            self._reloadLibrariesPanel()
            return
        self._cancelLocation()
        self._reloadLibrariesPanel(library_id)

    def _maybeScanLibraries(self):
        if (
            not self._closing
            and not self._library_discovery_started
            and (self._workspace.exposed("results")
                 or (self._workspace.split and any(self._workspace.exposed(key) for key in ("tree", "filters")))
                 or (not self._workspace.split and self._sidebar_tabs.isVisible()
                     and not self._sidebar_collapsed and self._sidebar_tabs.currentIndex() == 1))
        ):
            self._onScanLibraries()

    def _onScanLibraries(self):
        if self._closing or self._library_worker is not None:
            return
        selected_library = None
        if not self._library_discovery_started:
            selected_library = self._settings.getSidebarState().get("active_library_id", "")
        self._library_discovery_started = True
        self._reloadLibrariesPanel(selected_library)
        snapshot = copy.deepcopy(self._library_manager.getLibraries())
        if not any(library.get("roots") for library in snapshot):
            return
        tagged_locations = [
            ((record.get("library_id", ""), record.get("root_id", "")), record.get("relative_path", ""))
            for record in self._library_manager.getFolderTags().values()
            if isinstance(record, dict)
        ]
        thread = LibraryDiscoveryThread(self._library_manager.discoverLibraryRoots, snapshot, tagged_locations)
        self._library_worker = thread
        thread.finished.connect(self._onLibraryDiscoveryFinished)
        self._libraries_panel.setScanning(True)
        thread.start()

    def _onLibraryDiscoveryFinished(self):
        thread = self.sender()
        if thread is None or thread is not self._library_worker:
            return
        self._library_worker = None
        self._libraries_panel.setScanning(False)
        thread.deleteLater()
        if thread.error:
            self._showStatus(f"Library scan failed: {thread.error}")
            return
        # A direct click or confirmation is more recent than the scan it interrupted.
        for library in thread.snapshot:
            library["roots"] = [root for root in library["roots"]
                                if (library["id"], root["id"]) not in thread.rechecked]
        self._library_manager.applyLibraryDiscovery(thread.snapshot, thread.result)
        for key, relative in thread.tagged_locations:
            if key in thread.rechecked or key not in thread.result:
                continue
            path = joinRoot(thread.result[key].path, relative)
            if path in thread.folder_availability:
                self._library_folder_availability[path] = thread.folder_availability[path]
        self._reloadLibrariesPanel()
        offline = sum(not r.get("is_available") for lib in self._library_manager.getLibraries()
                      for r in lib.get("roots", []))
        unverified = sum(r["connection"] in ("unverified", "conflict")
                         for lib in self._library_manager.displayLibraries() for r in lib["roots"])
        self._showStatus(f"Library scan finished. {offline} offline, {unverified} unverified."
                         if offline or unverified else "Library roots scanned.")

    def _resetLibraryDiscovery(self):
        self._cancelLocation()
        thread, self._library_worker = self._library_worker, None
        retireThread(thread, self._retired_library_threads)
        self._library_discovery_started = False
        self._library_folder_availability = {}
        self._libraries_panel.setScanning(False)

    def _libraryRoot(self, library_id, root_id):
        library = self._libraryById(library_id) or {}
        return next((r for r in library.get("roots", []) if r["id"] == root_id), None)

    def _cancelLocation(self):
        worker, self._location_worker = self._location_worker, None
        retireThread(worker, self._retired_library_threads)

    def _openLibraryLocation(self, library_id, root_id, relative, mode):
        self._cancelLocation()
        root = self._libraryRoot(library_id, root_id)
        if not root or not root.get("path"):
            self._showStatus("No saved path. Choose Locate root to connect this folder.")
            return
        if mode == "other":
            self._workspace.restoreResults()
        panel = self._getInactivePanel() if mode == "other" else self._active_panel
        if panel is None:
            self._showStatus("Show both file panes to open in the other pane.")
            return
        worker = LibraryLocationThread(library_id, root_id, root["path"], relative, mode, panel.panelSide())
        self._location_worker = worker
        self._showStatus(f"Checking {worker.path}…")
        worker.finished.connect(self._locationChecked)
        worker.start()

    def _locationChecked(self):
        worker = self.sender()
        if worker is None or worker is not self._location_worker or self._closing:
            return
        self._location_worker = None
        worker.deleteLater()
        root = self._libraryRoot(*worker.key)
        if not root or root.get("path") != worker.root_path or not worker.check:
            self._showStatus("Location changed or unavailable. Select the folder again.")
            return
        if self._library_worker:
            self._library_worker.rechecked.add(worker.key)
        path = worker.path
        changed = (root.get("marker_state") != worker.check.state or
                   self._library_folder_availability.get(path, True) != worker.available)
        self._library_folder_availability[path] = worker.available
        if changed:
            snapshot = [{"id": worker.key[0], "roots": [root]}]
            self._library_manager.applyLibraryDiscovery(snapshot, {worker.key: worker.check})
            self._reloadLibrariesPanel()
        if not worker.available:
            reason = "Folder missing or inaccessible" if worker.check.path else "Root offline"
            self._showStatus(f"{reason}. Retry or locate the root. {path or worker.root_path}")
            return
        if not self._paneIsShown(worker.side):
            self._showStatus("The destination pane was hidden. Select a folder again.")
            return
        panel = self._paneWidgets(worker.side)[0]
        self._workspace.reveal(worker.side)
        self._showFilePanel(worker.side)
        if worker.mode == "tab":
            if not self._openInNewTab(panel, path):
                return
        elif normalizePath(panel.currentPath()) != normalizePath(path) and not panel.navigateTo(path):
            self._showStatus(f"Could not open {path}")
            return
        if worker.check.state == "conflict":
            self._showStatus(f"Marker belongs to a different root. Fields are locked. {path}")
        elif self._library_manager.connection(worker.key[0], self._libraryRoot(*worker.key)) == "unverified":
            self._showStatus(f"Unverified root. Confirm its location to edit fields. {path}")
        else:
            self._showStatus(f"Opened library folder: {path}")

    def _confirmLibraryRoot(self, library_id, root_id, *, shared=False, path=None):
        root = self._libraryRoot(library_id, root_id)
        if not root:
            return False
        path = path or root.get("path")
        title = "Create shared marker" if shared else "Confirm location"
        prompt = ("Create .tcc_library_root.json here so other computers can identify this root?"
                  if shared else "Use this folder for Library fields on this computer? No shared files will change.")
        if not path or QMessageBox.question(
                self, title, f"{prompt}\n\n{root['name']}\n{path}",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return False
        if not self._library_manager.confirmRoot(library_id, root_id, path, shared=shared):
            QMessageBox.warning(self, title, "Could not confirm this location. Check access, duplicate paths "
                                "and conflicting markers. Existing markers cannot be replaced.")
            return False
        self._cancelLocation()
        if self._library_worker:
            self._library_worker.rechecked.add((library_id, root_id))
        self._reloadLibrariesPanel()
        self._showStatus("Shared marker created." if shared else "Location confirmed on this computer.")
        return True

    def _activeFolderCandidate(self):
        if not self._active_panel:
            return ""
        entries = self._active_panel.selectedEntries()
        if len(entries) == 1 and entries[0]["is_dir"]:
            return entries[0]["full_path"]
        current = self._active_panel.currentPath()
        return current if current and os.path.isdir(current) else ""

    def _libraryById(self, library_id):
        for library in self._library_manager.getLibraries():
            if library.get("id") == library_id:
                return library
        return None

    def _requireLibrary(self):
        libraries = self._library_manager.getLibraries()
        if libraries:
            return libraries
        answer = QMessageBox.question(
            self,
            "Library",
            "Create a library first.\n\nCreate one now?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if answer != QMessageBox.Yes:
            return []
        self._onAddLibrary()
        return self._library_manager.getLibraries()

    def _onAddLibrary(self):
        if not self._finishEditing():
            return
        name = askText(self, "New Library", "Library name:", "")
        if not name:
            return
        library = self._library_manager.createLibrary(name)
        if library is None:
            QMessageBox.warning(self, "Library", "Could not create that library.")
            return
        self._reloadLibrariesPanel(library["id"])
        self._saveSidebarState(write=True)
        self._showStatus(f"Created library: {library.get('name', '')}")

    def _onAddRoot(self, folder_path=""):
        if not self._finishEditing():
            return
        if not isinstance(folder_path, str):
            folder_path = ""
        libraries = self._requireLibrary()
        if not libraries:
            return
        if not folder_path:
            folder_path = self._activeFolderCandidate()
        dialog = LibraryRootDialog(
            libraries,
            initial_root_path=folder_path,
            initial_library_id=self._libraries_panel.selectedLibraryId(),
            parent=self,
        )
        if dialog.exec_() != QDialog.Accepted:
            return
        values = dialog.values()
        root_path = values.get("root_path", "").strip()
        if not root_path or not os.path.isdir(root_path):
            QMessageBox.warning(self, "Library", "Choose a valid root folder.")
            return
        result = self._library_manager.addRoot(
            values.get("library_id", ""),
            root_path,
            root_name=values.get("root_name", ""),
            local_only=True,
        )
        if result is None:
            QMessageBox.warning(self, "Library", "Could not add that root.")
            return
        self._reloadLibrariesPanel(result["library"]["id"])
        if result["root"].get("marker_state") == "conflict":
            QMessageBox.warning(self, "Library", "This marker belongs to another root. You can browse the "
                                "folder, but editing is blocked until you locate the correct root.")
        self._showStatus(
            f"Added root to {result['library'].get('name', 'Library')}: {result['root'].get('path', '')}"
        )

    def _onRenameLibrary(self, library_id):
        library = self._libraryById(library_id)
        if library is None:
            return
        name = askText(self, "Rename Library", "Library name:", library.get("name", ""))
        if not name:
            return
        if self._library_manager.renameLibrary(library_id, name) is None:
            QMessageBox.warning(self, "Library", "Could not rename that library.")
            return
        self._reloadLibrariesPanel(library_id)
        self._showStatus("Library renamed.")

    def _onDeleteLibrary(self, library_id):
        if not self._finishEditing():
            return
        library = self._libraryById(library_id)
        if library is None:
            return
        answer = QMessageBox.question(
            self,
            "Delete library",
            f'Delete library "{library.get("name", "")}"?\n\n'
            "Its roots and field values are removed from this app. Folders on disk stay.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        if not self._library_manager.deleteLibrary(library_id):
            QMessageBox.warning(self, "Library", "Could not save this change. Your records have been kept.")
            return
        self._reloadLibrariesPanel()
        self._saveSidebarState(write=True)
        self._showStatus("Library deleted.")

    def _onRenameRoot(self, library_id, root_id):
        library = self._libraryById(library_id) or {}
        root = next((item for item in library.get("roots", []) if item.get("id") == root_id), None)
        if root is None:
            return
        name = askText(self, "Rename Root", "Root name:", root.get("name", ""))
        if not name:
            return
        if self._library_manager.renameRoot(library_id, root_id, name) is None:
            QMessageBox.warning(self, "Library", "Could not rename that root.")
            return
        self._reloadLibrariesPanel(library_id)

    def _onLocateRoot(self, library_id, root_id):
        if not self._finishEditing():
            return
        library = self._libraryById(library_id) or {}
        root = next((item for item in library.get("roots", []) if item.get("id") == root_id), None)
        start = ""
        if root is not None:
            start = root.get("path") or root.get("last_seen_path") or ""
        chosen = QFileDialog.getExistingDirectory(self, "Locate root", start)
        if not chosen:
            return
        if self._confirmLibraryRoot(library_id, root_id, path=chosen):
            self._onScanLibraries()

    def _onRemoveRoot(self, library_id, root_id):
        if not self._finishEditing():
            return
        library = self._libraryById(library_id) or {}
        root = next((item for item in library.get("roots", []) if item.get("id") == root_id), None)
        name = root.get("name", "Root") if root else "Root"
        answer = QMessageBox.question(
            self,
            "Remove root",
            f'Remove root "{name}" from this library?\n\n'
            f'{self._recordCount(library_id, root_id=root_id)} folder records will be removed. Folders stay on disk.',
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        if not self._library_manager.removeRoot(library_id, root_id):
            QMessageBox.warning(self, "Library", "Could not save this change. Your records have been kept.")
            return
        self._reloadLibrariesPanel(library_id)
        self._showStatus("Root removed from the library.")

    def _onCreateField(self):
        if not self._finishEditing():
            return
        library_id = self._libraries_panel.selectedLibraryId()
        if not library_id:
            QMessageBox.information(self, "Field", "Select a library first.")
            return
        name = askText(self, "New Field", "Field name:", "")
        if not name:
            return
        field = self._library_manager.createField(library_id, name)
        if field is None:
            QMessageBox.warning(self, "Field", "Could not create that field.")
            return
        self._reloadLibrariesPanel(library_id)
        self._showStatus(f"Field added: {field.get('name', '')}")

    def _onRenameField(self, field_id):
        if not self._finishEditing():
            return
        library_id = self._libraries_panel.selectedLibraryId()
        field = next(
            (item for item in self._library_manager.getFields(library_id) if item.get("id") == field_id),
            None,
        )
        if field is None:
            return
        name = askText(self, "Rename Field", "Field name:", field.get("name", ""))
        if not name:
            return
        renamed = self._library_manager.renameField(library_id, field_id, name)
        if renamed is None:
            QMessageBox.warning(self, "Field", "That name is empty or already used.")
            return
        self._reloadLibrariesPanel(library_id)

    def _onDeleteField(self, field_id):
        if not self._finishEditing():
            return
        library_id = self._libraries_panel.selectedLibraryId()
        field = next(
            (item for item in self._library_manager.getFields(library_id) if item.get("id") == field_id),
            None,
        )
        if field is None:
            return
        answer = QMessageBox.question(
            self,
            "Delete field",
            f'Delete field "{field.get("name", "")}"?\n\n'
            f"Values will be removed from {self._recordCount(library_id, field_id=field_id)} folders.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        if not self._library_manager.deleteField(library_id, field_id):
            QMessageBox.warning(self, "Library", "Could not save this change. Your records have been kept.")
            return
        self._reloadLibrariesPanel(library_id)
        self._showStatus("Field deleted.")

    def _onExportLibrary(self, library_id=""):
        if not library_id:
            library_id = self._libraries_panel.selectedLibraryId()
        library = self._libraryById(library_id)
        if library is None:
            QMessageBox.information(self, "Export library", "Select a library first.")
            return
        default_name = f"{library.get('name', 'library')}.tcclib.json"
        path, _selected_filter = QFileDialog.getSaveFileName(
            self,
            "Export library",
            default_name,
            "Library (*.tcclib.json);;JSON (*.json)",
        )
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".tcclib.json"
        if not self._library_manager.exportLibrary(library_id, path):
            QMessageBox.warning(self, "Export library", "Could not write that file.")
            return
        self._showStatus(f"Exported library to {path}")

    def _onImportLibrary(self):
        if not self._finishEditing():
            return
        path, _selected_filter = QFileDialog.getOpenFileName(
            self,
            "Import library",
            "",
            "Library (*.tcclib.json *.json);;All files (*.*)",
        )
        if not path:
            return
        result = self._library_manager.importLibrary(path, refresh=False)
        if result is None:
            QMessageBox.warning(self, "Import library", "That file is not a library export.")
            return
        if result.get("conflict"):
            answer = QMessageBox.question(
                self,
                "Import library",
                f'"{result.get("name", "Library")}" is already on this computer.\n\n'
                "Replace it with the file?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
            result = self._library_manager.importLibrary(path, replace=True, refresh=False)
            if result is None or result.get("conflict"):
                QMessageBox.warning(self, "Import library", "Could not import that library.")
                return
        library = result.get("library") or {}
        self._reloadLibrariesPanel(library.get("id", ""))
        self._saveSidebarState(write=True)
        self._resetLibraryDiscovery()
        self._onScanLibraries()
        self._showStatus(f"Imported {library.get('name', 'library')}.")

    # --------------------------------------------------------
    # Mirror: Sync folder between panels (direction from Settings)
    # --------------------------------------------------------
    def _updateMirrorTooltips(self):
        tip = self._mirrorToolTipText()
        self._action_mirror.setToolTip(tip)
        if hasattr(self, "_btn_mirror"):
            self._btn_mirror.setToolTip(tip)

    def _mirrorToolTipText(self):
        mode = self._settings.getSetting("mirror_mode", "to_other")
        if mode == "to_active":
            body = (
                "Navigate the active panel to the inactive panel’s folder "
                "(Edit → Settings → Mirror: active follows inactive)."
            )
        else:
            body = (
                "Navigate the inactive panel to the active panel’s folder "
                "(Edit → Settings → Mirror: inactive follows active)."
            )
        return f"Mirror\n\n{body}\nShortcut: Ctrl+Shift+M."

    def _onMirrorToOther(self):
        if not self._active_panel:
            return
        mode = self._settings.getSetting("mirror_mode", "to_other")
        inactive = self._getInactivePanel()
        if inactive is None:
            return
        active = self._active_panel
        if mode == "to_active":
            source, target = inactive, active
            err = "Inactive panel has no folder to mirror."
            ok_msg = "Mirrored to active panel: {path}"
        else:
            source, target = active, inactive
            err = "Active panel has no folder to mirror."
            ok_msg = "Mirrored to other panel: {path}"
        path = source.currentPath()
        if not path or not os.path.isdir(path):
            self._showStatus(err)
            return
        target.navigateTo(path)
        self._showStatus(ok_msg.format(path=path))

    # --------------------------------------------------------
    # Right-Click Context Menu
    # --------------------------------------------------------
    def _showContextMenu(self, panel, pos):
        menu = self._buildContextMenu(panel, pos)
        menu.exec_(panel.activeItemView().viewport().mapToGlobal(pos))

    def _buildContextMenu(self, panel, pos):
        self._setActivePanel(panel)
        table = panel.activeItemView()
        index = table.indexAt(pos)

        # Right-click on a row selects it when it is not already part of
        # the selection (so Open / Explorer / Terminal target that item).
        if index.isValid():
            sm = table.selectionModel()
            if sm is not None and not sm.isSelected(index):
                sm.setCurrentIndex(index.sibling(index.row(), 0), QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)

        menu = QMenu(self)

        entries = panel.selectedEntries() if index.isValid() else []
        has_selection = len(entries) > 0
        single_selection = len(entries) == 1
        in_archive = panel.isInArchive()

        file_entries = [e for e in entries if not e["is_dir"]]

        if single_selection:
            entry = entries[0]
            if entry["is_dir"]:
                open_label = "Open"
                open_tip = (
                    "Open\n\n"
                    "Open this folder in the current panel."
                )
            else:
                open_label = "Open File"
                open_tip = (
                    "Open file\n\n"
                    "Open this file with its default application."
                )
            open_action = menu.addAction(open_label)
            open_action.setToolTip(open_tip)
            open_action.triggered.connect(lambda: self._onContextOpen(entry))

            if (
                not entry["is_dir"]
                and not in_archive
                and isArchiveFile(entry.get("full_path"))
            ):
                archive_path = entry["full_path"]
                stem = archiveDisplayStem(archive_path)
                here = os.path.dirname(archive_path) or panel.currentPath()
                into_folder = os.path.join(here, stem) if here else stem
                open_inside = menu.addAction("Open in Panel")
                open_inside.setToolTip(
                    "Open in panel\n\nBrowse this archive like a folder."
                )
                open_inside.triggered.connect(
                    lambda checked, path=archive_path, target=panel: target.navigateTo(path)
                )

                extract_here = menu.addAction("Extract Here")
                extract_here.setToolTip(
                    "Extract here\n\nUnpack this archive into the current folder."
                )
                extract_here.triggered.connect(
                    lambda checked, path=archive_path, dest=here: self._extractArchiveTo(path, dest)
                )

                extract_sub = menu.addAction(f"Extract to {stem}/")
                extract_sub.setToolTip(
                    "Extract to folder\n\nCreate a folder named after the archive and unpack into it."
                )
                extract_sub.triggered.connect(
                    lambda checked, path=archive_path, dest=into_folder: self._extractArchiveTo(path, dest)
                )

                extract_other = menu.addAction(self._transferCommandName("Extract"))
                other = self._getInactivePanel()
                extract_other.setEnabled(other is None or bool(other.currentPath()) and not other.isInArchive())
                extract_other.triggered.connect(
                    lambda checked, path=archive_path: self._onExtractArchiveToOther(path)
                )

            if entry["is_dir"]:
                folder_path = entry["full_path"]

                def _open_folder_in_new_tab(checked=False, path=folder_path, target=panel):
                    self._openInNewTab(target, path)

                new_tab_action = menu.addAction("Open in New Tab")
                new_tab_action.setToolTip(
                    "Open in new tab\n\nOpen this folder in another tab on this panel."
                )
                new_tab_action.triggered.connect(_open_folder_in_new_tab)

            if not entry["is_dir"]:
                view_action = menu.addAction("View\tF3")
                view_action.setToolTip(
                    "View\n\nOpen this file in the built-in viewer. Shortcut: F3."
                )
                view_action.triggered.connect(self._onViewFile)
                edit_action = menu.addAction("Edit\tF4")
                edit_action.setToolTip(
                    "Edit\n\nOpen this file in the system editor. Shortcut: F4."
                )
                edit_action.triggered.connect(self._onEditFile)

            if not in_archive:
                reveal_action = menu.addAction("Show in file manager")
                reveal_action.setToolTip(
                    "Show in file manager\n\n"
                    "Show this item in the system file manager "
                    "(selects the file or folder in Explorer)."
                )
                reveal_action.triggered.connect(
                    lambda: self._onRevealInFileExplorer(entry)
                )

                terminal_action = menu.addAction("Open Folder in Terminal")
                terminal_action.setToolTip(
                    "Open folder in Terminal\n\n"
                    "Open a Command Prompt / terminal window in the folder "
                    "that contains this item (or in the folder itself)."
                )
                terminal_action.triggered.connect(
                    lambda: self._onOpenFolderInTerminal(entry)
                )

        if file_entries and not in_archive:
            open_with_action = menu.addAction("Open With...")
            open_with_tip = (
                "Open with\n\n"
                "Choose another application to open this file (Windows “Open with” dialog)."
            )
            if len(file_entries) > 1:
                open_with_tip += (
                    "\n\nWhen several files are selected, the dialog opens for the "
                    "first selected file."
                )
            open_with_action.setToolTip(open_with_tip)
            open_with_action.triggered.connect(
                lambda: self._onOpenWith(file_entries)
            )

        if single_selection or file_entries:
            menu.addSeparator()

        if has_selection and not in_archive:
            cut_action = menu.addAction("Cut\tCtrl+X")
            cut_action.setToolTip(
                "Cut\n\n"
                "Remove selected items and place them on the clipboard. Shortcut: Ctrl+X."
            )
            cut_action.triggered.connect(self._onCut)

            copy_action = menu.addAction("Copy\tCtrl+C")
            copy_action.setToolTip(
                "Copy\n\nCopy selected items to the clipboard. Shortcut: Ctrl+C."
            )
            copy_action.triggered.connect(self._onCopyToClipboard)

        if not in_archive:
            paste_action = menu.addAction("Paste\tCtrl+V")
            paste_action.setToolTip(
                "Paste\n\n"
                "Paste items from this app’s clipboard, or files/folders copied or cut in "
                "Explorer / Finder. Shortcut: Ctrl+V."
            )
            paste_action.triggered.connect(self._onPaste)
            paste_action.setEnabled(self._hasPasteSource())

        menu.addSeparator()

        availability = self._actionAvailability()
        if has_selection:
            copy_other_action = menu.addAction(self._copyCommandName() + "\tF6")
            copy_other_action.setEnabled(availability["copy"])
            copy_other_action.triggered.connect(self._onCopyToOther)

        if has_selection and not in_archive:
            move_other_action = menu.addAction(self._transferCommandName("Move") + "\tF7")
            move_other_action.setEnabled(availability["move"])
            move_other_action.triggered.connect(self._onMoveToOther)

            copy_struct_action = menu.addAction("Copy Keeping Structure…")
            copy_struct_action.setToolTip(
                "Copy keeping structure\n\n"
                "Copy items and recreate their paths relative to this pane’s folder."
            )
            copy_struct_action.setEnabled(availability["copy"])
            copy_struct_action.triggered.connect(self._onSpecialCopyKeepStructure)

            move_struct_action = menu.addAction("Move Keeping Structure…")
            move_struct_action.setToolTip(
                "Move keeping structure\n\n"
                "Move items and recreate their paths relative to this pane’s folder."
            )
            move_struct_action.setEnabled(availability["move"])
            move_struct_action.triggered.connect(self._onSpecialMoveKeepStructure)

            compare_action = menu.addAction("Compare with Other Panel…")
            compare_action.setEnabled(availability["compare"])
            compare_action.setToolTip(
                "Compare with other panel\n\n"
                "Compare this item’s path, size, and file counts with the other panel."
            )
            compare_action.triggered.connect(
                lambda: self._onCompareWithOtherPanel(panel)
            )

            menu.addSeparator()

        if single_selection and not in_archive:
            rename_action = menu.addAction("Rename\tF2")
            rename_action.setToolTip(
                "Rename\n\nRename the selected item. Shortcut: F2."
            )
            rename_action.triggered.connect(self._onRename)

        if has_selection and not in_archive:
            delete_action = menu.addAction("Delete\tF9")
            delete_action.setToolTip(
                "Delete\n\nDelete selected items. Shortcut: F9."
            )
            delete_action.triggered.connect(self._onDelete)

        if not in_archive:
            menu.addSeparator()

            new_folder_action = menu.addAction("New folder\tF8")
            new_folder_action.setToolTip(
                "New folder\n\nCreate a folder in the current directory. Shortcut: F8."
            )
            new_folder_action.triggered.connect(self._onNewFolder)

            batch_rename_action = menu.addAction("Batch rename…\tCtrl+M")
            batch_rename_action.setToolTip(
                "Batch rename\n\nRename multiple files using patterns. Shortcut: Ctrl+M."
            )
            batch_rename_action.triggered.connect(self._onBatchRename)
            batch_rename_action.setVisible(has_selection)

        if has_selection and not in_archive:
            compress_action = menu.addAction("Compress...")
            compress_action.setToolTip(
                "Compress\n\n"
                "Create a zip, 7z, tar, tar.gz, or tar.xz archive from the selection."
            )
            compress_action.triggered.connect(self._onCompress)

        menu.addSeparator()

        if single_selection:
            copy_path_action = menu.addAction("Copy Path to Clipboard")
            copy_path_action.setToolTip(
                "Copy path\n\nCopy the full path of this item as text."
            )
            copy_path_action.triggered.connect(
                lambda: self._copyPathToClipboard(entries[0]["full_path"])
            )

        if single_selection and entries[0]["is_dir"] and not in_archive:
            add_to_library_action = menu.addAction("Add As Library Root...")
            add_to_library_action.setToolTip(
                "Add as library root\n\nAdd this folder as a root of a library."
            )
            add_to_library_action.triggered.connect(
                lambda: self._onAddRoot(entries[0]["full_path"])
            )

        folder_paths = [entry["full_path"] for entry in entries if entry.get("is_dir")]
        if folder_paths and not in_archive:
            folder_count = len(folder_paths)
            edit_label = (
                "Edit Fields..."
                if folder_count == 1
                else f"Edit Fields ({folder_count} folders)..."
            )
            edit_fields_action = menu.addAction(edit_label)
            edit_fields_action.setToolTip(
                "Edit fields\n\n"
                "Set field values for the selected folders in the active library. "
                "Only values shared by every folder are shown."
            )
            chosen_folders = list(folder_paths)
            edit_fields_action.triggered.connect(
                lambda: self._onEditFolderFields(chosen_folders)
            )

        if not has_selection and not in_archive:
            terminal_here_action = menu.addAction("Open Terminal Here")
            terminal_here_action.setToolTip(
                "Open terminal here\n\n"
                "Open the default terminal in this panel's current folder."
            )
            terminal_here_action.triggered.connect(
                lambda: self._onOpenFolderInTerminal(
                    {"full_path": panel.currentPath(), "is_dir": True}
                )
            )

        if not in_archive:
            bookmark_action = menu.addAction("Bookmark This Folder")
            bookmark_action.setToolTip(
                "Bookmark folder\n\nSave the current folder as a bookmark."
            )
            bookmark_action.triggered.connect(self._onAddBookmark)

        if single_selection and not entries[0]["is_dir"] and not in_archive:
            bookmark_file_action = menu.addAction("Bookmark This File")
            bookmark_file_action.setToolTip(
                "Bookmark file\n\nSave this file path as a bookmark (double-click opens it)."
            )
            bookmark_file_action.triggered.connect(
                lambda: self._onAddFileBookmark(entries[0])
            )

        if single_selection and not in_archive:
            menu.addSeparator()
            props_action = menu.addAction("Properties")
            props_action.setToolTip(
                "Properties\n\n"
                "Open a tabbed dialog: General (location, size, dates), Details (MIME, permissions), "
                "and checksums for files."
            )
            props_action.triggered.connect(lambda: self._showProperties(entries[0]))

        if not index.isValid():
            copy_folder = menu.addAction("Copy current folder path")
            copy_folder.triggered.connect(lambda: self._copyPathToClipboard(panel.currentPath()))
            open_folder = menu.addAction("Open in file manager")
            open_folder.triggered.connect(lambda: self._openFolderInExplorer(panel.currentPath()))
        actions = [action for action in menu.actions() if not action.isSeparator() and action.isVisible()]
        def group(action):
            title = action.text().lower()
            if title.startswith(("open file", "open\t", "open in panel", "open in new tab", "open with", "view\t", "edit\t", "rename\t")) or title == "open":
                return 0
            if title.startswith(("cut\t", "copy\t", "paste\t")):
                return 1
            if title.startswith(("copy to ", "move to ", "extract", "copy keeping", "move keeping", "compare", "compress")):
                return 2
            if title.startswith("copy path") or title.startswith("copy current"):
                return 3
            if title.startswith(("show in file manager", "open in file manager", "open folder in terminal", "open terminal")):
                return 4
            if title.startswith("delete\t"):
                return 6
            return 5
        for action in list(menu.actions()):
            menu.removeAction(action)
        for number in range(7):
            group_actions = [action for action in actions if group(action) == number]
            if group_actions and menu.actions():
                menu.addSeparator()
            if number == 0:
                group_actions.sort(key=lambda action: 0 if action.text().lower().startswith("open\t") or action.text().lower() in ("open", "open file") else 1 if action.text().lower().startswith("rename\t") else 2)
            for action in group_actions:
                menu.addAction(action)
        return menu

    def _onContextOpen(self, entry):
        if entry["is_dir"]:
            self._active_panel.navigateTo(entry["full_path"])
        else:
            self._onFileOpen(entry)

    # --------------------------------------------------------
    # Method: _onRevealInFileExplorer
    # Purpose: Show the selected file or folder in the OS file
    #          manager (Explorer “/select”, Finder “-R”, etc.).
    # --------------------------------------------------------
    def _onRevealInFileExplorer(self, entry):
        path = entry.get("full_path") or ""
        if not path or not os.path.exists(path):
            QMessageBox.warning(
                self,
                "Show in file manager",
                "The selected item no longer exists.",
            )
            return
        path = os.path.normpath(path)
        try:
            system = platform.system()
            if system == "Windows":
                # /select, highlights the item; works for files and folders.
                subprocess.Popen(["explorer", "/select,", path])
            elif system == "Darwin":
                subprocess.Popen(["open", "-R", path])
            else:
                folder = path if entry.get("is_dir") else os.path.dirname(path)
                if folder and os.path.isdir(folder):
                    QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
                else:
                    raise OSError(f"Folder not found: {folder}")
            self._showStatus(f"Opened in File Explorer: {path}")
        except Exception as e:
            QMessageBox.warning(
                self,
                "Show in file manager",
                f"Could not open in the file explorer:\n{e}",
            )

    # --------------------------------------------------------
    # Method: _onOpenFolderInTerminal
    # Purpose: Open a terminal / Command Prompt in the item’s
    #          folder (parent for files, the folder itself for dirs).
    # --------------------------------------------------------
    def _onOpenFolderInTerminal(self, entry):
        path = entry.get("full_path") or ""
        if entry.get("is_dir"):
            folder = path
        else:
            folder = os.path.dirname(path) if path else ""
        folder = os.path.normpath(folder) if folder else ""
        if not folder or not os.path.isdir(folder):
            QMessageBox.warning(
                self,
                "Open Folder in Terminal",
                "Could not resolve a folder for this item.",
            )
            return
        try:
            openTerminalAt(folder)
            self._showStatus(f"Opened terminal in: {folder}")
        except Exception as e:
            QMessageBox.warning(
                self,
                "Open Folder in Terminal",
                f"Could not open a terminal:\n{e}",
            )

    def _onDateModifiedFormatChanged(self, format_key):
        sender = self.sender()
        for panel in (self._left_panel, self._right_panel):
            if panel is not sender:
                panel.applyDateModifiedFormat(format_key, persist=False)

    def _onOpenWith(self, entries):
        if platform.system() != "Windows":
            QMessageBox.information(
                self,
                "Open With",
                "The “Open with” dialog is only available on Windows.",
            )
            return
        if not entries:
            return
        path = os.path.normpath(os.path.abspath(entries[0]["full_path"]))
        if not os.path.isfile(path):
            QMessageBox.warning(self, "Open With", f"Not a file:\n{path}")
            return
        try:
            subprocess.Popen(["rundll32", "shell32.dll,OpenAs_RunDLL", path])
        except Exception as e:
            QMessageBox.warning(self, "Open With", str(e))

    def _copyPathToClipboard(self, path):
        clipboard = QApplication.clipboard()
        clipboard.setText(path)
        self._showStatus(f"Copied path: {path}")

    # --------------------------------------------------------
    # Method: _onOpenActivePathInExplorer
    # Purpose: Opens the active panel path in the system file
    #          explorer for quick handoff to native workflows.
    # --------------------------------------------------------
    def _onOpenActivePathInExplorer(self):
        if not self._active_panel:
            return
        self._openFolderInExplorer(self._active_panel.currentPath())

    # --------------------------------------------------------
    # Method: _openFolderInExplorer
    # Purpose: Open one folder in the system file manager.
    #          A tab's right-click menu passes that tab's path.
    # --------------------------------------------------------
    def _openFolderInExplorer(self, path):
        if not path or not os.path.isdir(path):
            self._showStatus("No folder to open.")
            return

        try:
            if platform.system() == "Windows":
                subprocess.Popen(["explorer", os.path.normpath(path)])
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(path))
            self._showStatus(f"Opened in explorer: {path}")
        except Exception as e:
            QMessageBox.warning(
                self,
                "Error",
                f"Could not open the folder in the file explorer:\n{e}",
            )

    # --------------------------------------------------------
    # Method: _openFolderInTerminal
    # Purpose: Open the default terminal in one folder.
    #          A tab's right-click menu passes that tab's path.
    # --------------------------------------------------------
    def _openFolderInTerminal(self, path):
        self._onOpenFolderInTerminal({"full_path": path or "", "is_dir": True})

    # --------------------------------------------------------
    # Properties Dialog
    # --------------------------------------------------------
    def _showProperties(self, entry):
        showFileProperties(entry, self)

    # --------------------------------------------------------
    # Drag-and-Drop from Panel
    # --------------------------------------------------------
    def _onDroppedFiles(self, file_paths, drop_target, is_copy):
        if splitArchivePath(drop_target):
            self._showStatus("Archive is read-only.")
            return
        inner = [path for path in file_paths if pathInsideArchive(path)]
        if inner:
            if len(inner) != len(file_paths):
                self._showStatus("Extract archive items on their own, not mixed with other files.")
                return
            if not is_copy:
                self._showStatus("Archive is read-only, so the items will be extracted.")
            self._extractMembers(inner, drop_target)
            return
        if is_copy:
            self._transfer_queue.enqueueCopy(file_paths, drop_target)
            self._showStatus(f"Copy queued ({len(file_paths)} item(s)).")
        else:
            self._transfer_queue.enqueueMove(file_paths, drop_target)
            self._showStatus(f"Move queued ({len(file_paths)} item(s)).")

    # --------------------------------------------------------
    # About Dialog
    # --------------------------------------------------------
    def _onAbout(self):
        QMessageBox.about(self, f"About {APP_NAME}", self.aboutText())

    @staticmethod
    def aboutText():
        return (
            f"{APP_NAME}\n"
            f"Version {APP_VERSION}\n\n"
            "A modern dual-pane file manager.\n\n"
            "Built with Python + PyQt5\n"
            "Dark theme inspired by Catppuccin Mocha"
        )

    # --------------------------------------------------------
    # Updates (Git remote APP_VERSION → pull + rebuild / publish)
    # --------------------------------------------------------
    def _startUpdateCheck(self, manual=False, publish_intent=False):
        if self._closing or self._update_dialog is not None:
            return
        if self._update_check_worker is not None and self._update_check_worker.isRunning():
            if manual or publish_intent:
                self._showStatus("Update check already running…")
            return

        self._update_check_manual = bool(manual) or bool(publish_intent)
        self._update_check_publish_intent = bool(publish_intent)
        if self._update_check_manual:
            self._showStatus(
                "Checking GitHub to publish…"
                if publish_intent
                else "Checking local source and GitHub…"
            )

        skip = ""
        if not self._update_check_manual:
            skip = self._settings.getSetting("skip_update_version", "") or ""

        project_root = getattr(self._settings, "_project_root", None)
        if self._update_check_worker is not None:
            self._update_check_worker.deleteLater()
        worker = UpdateCheckWorker(
            project_root,
            APP_VERSION,
            skip_version=skip,
            parent=self,
        )
        worker.resultReady.connect(self._onUpdateCheckResult)
        self._update_check_worker = worker
        worker.start()

    def _onPublishVersionToGitHub(self):
        self._startUpdateCheck(manual=True, publish_intent=True)

    def _onUpdateCheckResult(self, result):
        if self._closing:
            return
        manual = self._update_check_manual
        publish_intent = self._update_check_publish_intent
        self._update_check_publish_intent = False
        status = result.get("status")
        if publish_intent:
            if result.get("can_publish"):
                self._offerPublishToGitHub(result)
            else:
                reason = result.get("remote_error") or result.get("blocked")
                if not reason:
                    reason = ("Publishing requires a Git checkout with newer source code. "
                              f"Local source v{result.get('source_version')} · GitHub v{result.get('remote')}")
                QMessageBox.information(self, "Publish Version to GitHub", reason)
            return
        if not manual and status not in ("rebuild_available", "update_available"):
            return
        self._showStatus(result.get("message", "Update check finished."))
        self._update_dialog = dialog = UpdateDialog(result, self)
        dialog.exec_()
        self._update_dialog = None
        action = dialog.action
        dialog.deleteLater()
        if action == "retry":
            self._startUpdateCheck(manual=True)
        elif action == "skip" and result.get("remote"):
            self._settings.setSetting("skip_update_version", result["remote"])
            self._settings.saveSettings()
            self._showStatus(f"Skipped update to v{result['remote']}.")
        elif action in ("local", "remote"):
            self._beginUpdateAndRebuild(result, action)

    def _offerPublishToGitHub(self, result):
        repo_root = result.get("repo_root", "")
        local_v = result.get("source_version", "")
        remote_v = (result or {}).get("remote", "")
        if not repo_root:
            QMessageBox.warning(
                self,
                "Publish Version to GitHub",
                "No Git project root was found.",
            )
            return

        preview = getPublishPreview(repo_root, local_v, remote_v)
        if preview.get("can_publish") and preview.get("dirty") is None:
            QMessageBox.warning(
                self,
                "Publish Version to GitHub",
                "Could not read git status for this project, so it is unclear "
                "what would be committed. Publish was not started.",
            )
            return
        dirty_line = (
            "Uncommitted changes will be committed as "
            f"\"release: v{local_v}\"."
            if preview.get("dirty")
            else "Working tree is clean (no new commit needed)."
        )
        text = (
            f"Publish local v{local_v} to GitHub (currently v{remote_v})?\n\n"
            f"Branch:  {preview.get('branch', '')}\n"
            f"Remote:  {preview.get('remote_url', '')}\n\n"
            f"{dirty_line}\n\n"
            "This uses a normal git push (never force-push)."
        )
        reply = QMessageBox.question(
            self,
            "Publish Version to GitHub",
            text,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return

        self._publish_pending_result = result
        auth = _loadSavedGitAuth(repo_root)
        if not auth or not auth.get("pat"):
            dlg = GitCredentialsDialog(
                repo_root,
                parent=self,
                message=(
                    "No saved GitHub credentials were found. "
                    "Enter a username and Personal Access Token (PAT) to push."
                ),
            )
            if dlg.exec_() != QDialog.Accepted:
                return
            auth = dlg.authDict()

        self._startPublishWorker(repo_root, auth)

    def _startPublishWorker(self, repo_root, auth):
        if self._publish_worker is not None and self._publish_worker.isRunning():
            self._showStatus("Publish already running…")
            return
        self._showStatus("Publishing version to GitHub…")
        worker = PublishVersionWorker(repo_root, auth=auth, parent=self)
        worker.resultReady.connect(self._onPublishVersionResult)
        self._publish_worker = worker
        worker.start()

    def _onPublishVersionResult(self, ok, message, auth_failed):
        pending = self._publish_pending_result or {}
        repo_root = pending.get("repo_root", "")
        if ok:
            self._publish_pending_result = None
            QMessageBox.information(
                self,
                "Publish Version to GitHub",
                message or "Published successfully.",
            )
            self._showStatus("Published version to GitHub.")
            return

        if auth_failed and repo_root:
            dlg = GitCredentialsDialog(
                repo_root,
                parent=self,
                message=(
                    "GitHub rejected the credentials. "
                    "Enter a valid username and PAT, then try again.\n\n"
                    f"{(message or '')[:300]}"
                ),
            )
            if dlg.exec_() == QDialog.Accepted:
                self._startPublishWorker(repo_root, dlg.authDict())
                return

        self._publish_pending_result = None
        QMessageBox.warning(
            self,
            "Publish Version to GitHub",
            message or "Publish failed.",
        )
        self._showStatus("Publish failed.")

    def _beginUpdateAndRebuild(self, result, mode):
        local = mode == "local"
        expected = result["source_version" if local else "remote"]
        title = "Rebuild local" if local else "Download and update"
        if local:
            detail = "Use the files in this project, including uncommitted changes. GitHub will stay unchanged."
        elif result.get("git_checkout"):
            detail = "Fast-forward the clean main branch from GitHub, then build the downloaded source."
        else:
            detail = "Download the GitHub source ZIP and back up the files it replaces in this project."
        prompt = (f"Close Waypane, build v{expected} and restart?\n\n{detail}\n\n"
                  f"{result['repo_root']}\n\nThe previous build will be kept for recovery.")
        if QMessageBox.question(self, title, prompt, QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) != QMessageBox.Yes:
            return
        if not self._finishEditing() or not self._stopTransfersForClose():
            return
        ok, error = launchUpdateAndRebuild(result["repo_root"], mode=mode,
                                           expected_version=expected, running=APP_VERSION)
        if not ok:
            QMessageBox.warning(self, title, error)
            return
        if not local:
            self._settings.setSetting("skip_update_version", "")
        self.close()

    # --------------------------------------------------------
    # Utility
    # --------------------------------------------------------
    def _refreshBothPanels(self):
        self._left_panel.refresh(force_rescan=True)
        self._right_panel.refresh(force_rescan=True)

    def _showStatus(self, message, timeout=5000):
        """Show a status line. timeout 0 keeps it until the next message."""
        self._status_seq = getattr(self, "_status_seq", 0) + 1
        seq = self._status_seq
        self._status_info.setText(message)
        self._status_info.setToolTip(message)
        self._status_message_active = True
        self._status_message_persistent = not bool(timeout)
        if timeout:
            QTimer.singleShot(timeout, lambda s=seq: self._expireStatus(s))
        else:
            self._status_info.setToolTip(message)

    def _expireStatus(self, seq):
        if getattr(self, "_drive_space_closed", False):
            return
        if seq != getattr(self, "_status_seq", 0):
            return
        self._status_message_active = False
        self._updateStatusBar()

    def _onStatusSelectionChanged(self):
        if getattr(self, "_status_message_persistent", False):
            self._status_message_active = False
            self._status_message_persistent = False
        self._updateStatusBar()

    def _updateStatusBar(self):
        if not self._active_panel:
            return
        if getattr(self, "_status_message_active", False):
            return
        entries = self._active_panel.selectedEntries()
        if entries:
            total_size = sum(e["size"] for e in entries if not e["is_dir"] and e["size"] >= 0)
            dirs = sum(1 for e in entries if e["is_dir"])
            files = len(entries) - dirs
            parts = []
            if files:
                parts.append(f"{files} file" + ("s" if files != 1 else ""))
            if dirs:
                parts.append(f"{dirs} folder" + ("s" if dirs != 1 else ""))
            message = f"{', '.join(parts)} selected · {formatFileSize(total_size)}"
        else:
            message = "Ready"
        self._status_info.setText(message)
        self._status_info.setToolTip(message)

    # --------------------------------------------------------
    # Method: _activePanelSideName
    # Purpose: "Left" or "Right" for the panel that has focus.
    # --------------------------------------------------------
    def _activePanelSideName(self):
        if self._active_panel is self._left_panel:
            return "Left"
        return "Right"

    # --------------------------------------------------------
    # Method: _driveSpacePrefix
    # Purpose: "Left · /" style lead-in for the status label.
    #          The drive name matches the panel dropdown.
    # --------------------------------------------------------
    def _driveSpacePrefix(self, path):
        side = self._activePanelSideName()
        drive = driveLabelForPath(listDrives(), path) if path else ""
        if not drive:
            return side
        return f"{side} \u00b7 {drive}"

    # --------------------------------------------------------
    # Method: _onPanelListingFinished
    # Purpose: A folder reload finished (open, tab switch, F5,
    #          or a refresh after a transfer). Re-read space only
    #          for the panel that is active.
    # --------------------------------------------------------
    def _onPanelListingFinished(self):
        panel = self.sender()
        if panel is self._active_panel:
            self._refreshDriveSpace()
        if panel in (self._left_panel, self._right_panel) and self._paneIsShown(panel.panelSide()):
            self._offerArchivePassword(panel)

    # --------------------------------------------------------
    # Method: _onActivePanelPathChanged
    # Purpose: The active panel opened another folder. A listing
    #          that already started a read for this path is left
    #          alone. Recursive cache hits never emit
    #          listingFinished, so this still updates the label.
    # --------------------------------------------------------
    def _onActivePanelPathChanged(self, path):
        if self.sender() is not self._active_panel:
            return
        # A flat listing still in flight emits listingFinished when it
        # finishes, and that starts the read. Starting one here as well
        # would stat a slow mount twice.
        if self._active_panel.sourceModel().isLoading():
            return
        if path and path == self._drive_space_path:
            return
        self._refreshDriveSpace()

    # --------------------------------------------------------
    # Method: _refreshDriveSpace
    # Purpose: Show which drive the active panel is on, then
    #          read used and free space on a background thread.
    # --------------------------------------------------------
    def _refreshDriveSpace(self):
        if not hasattr(self, "_drive_space_label"):
            return
        panel = self._active_panel
        if panel is None:
            return
        path = panel.currentPath() or ""
        self._drive_space_path = path
        self._drive_space_label.setToolTip(path)
        if not path:
            self._drive_space_label.setText("")
            self._retireDriveSpaceWorker()
            return
        prefix = self._driveSpacePrefix(path)
        self._drive_space_label.setText("Reading space…")
        self._retireDriveSpaceWorker()
        worker = DriveSpaceWorker(path)
        worker.finishedOk.connect(self._onDriveSpaceRead)
        self._drive_space_worker = worker
        worker.start()

    # --------------------------------------------------------
    # Method: _onDriveSpaceRead
    # Purpose: Apply a finished space reading. A result for a
    #          folder the active panel has since left is ignored.
    # --------------------------------------------------------
    def _onDriveSpaceRead(self, path, space):
        if getattr(self, "_drive_space_closed", False):
            return
        if self.sender() is not self._drive_space_worker:
            return
        if not self._active_panel:
            return
        if path != self._active_panel.currentPath():
            return
        prefix = self._driveSpacePrefix(path)
        if space is None:
            detail = "space unavailable"
        else:
            detail = (
                f"{formatFileSize(space.used)} used, "
                f"{formatFileSize(space.free)} free of {formatFileSize(space.total)}"
            )
        self._drive_space_label.setText(f"{formatFileSize(space.free)} free" if space is not None else "Space unavailable")
        self._drive_space_label.setToolTip(f"{prefix} · {path}\n{detail}")

    # --------------------------------------------------------
    # Method: _retireDriveSpaceWorker
    # Purpose: Drop the in-flight space read without waiting.
    #          Its result is ignored because the slot is disconnected.
    # --------------------------------------------------------
    def _retireDriveSpaceWorker(self):
        worker = self._drive_space_worker
        self._drive_space_worker = None
        if worker is None:
            return
        try:
            worker.finishedOk.disconnect(self._onDriveSpaceRead)
        except TypeError:
            pass
        retireThread(worker, self._retired_drive_space_threads)

    # --------------------------------------------------------
    # Method: _stopDriveSpaceWorker
    # Purpose: Cancel the space read when the window closes so
    #          it cannot touch the status bar after it is gone.
    # --------------------------------------------------------
    def _stopDriveSpaceWorker(self):
        self._drive_space_closed = True
        self._retireDriveSpaceWorker()
        waitForThreads(
            list(self._retired_drive_space_threads),
            DRIVE_SPACE_SHUTDOWN_WAIT_MS,
        )

    # --------------------------------------------------------
    # Method: _stopTransfersForClose
    # Purpose: Ask before closing with transfers still queued or
    #          running, then cancel them. Returns False when the
    #          window should stay open.
    # --------------------------------------------------------
    def _stopTransfersForClose(self):
        if not self._transfer_queue.hasActiveWork():
            return True
        reply = QMessageBox.question(
            self,
            "Transfers in progress",
            "File transfers are still running.\n\nCancel them and exit?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return False
        if self._transfer_queue.shutdown(TRANSFER_SHUTDOWN_WAIT_MS):
            return True
        self._showStatus("Still stopping the current transfer. Try closing again in a moment.")
        return False

    # --------------------------------------------------------
    # Method: _detachUpdateCheckWorker
    # Purpose: Stop a running update check from showing UI on a
    #          closing window, and give it a moment to finish.
    # --------------------------------------------------------
    def _detachUpdateCheckWorker(self):
        worker = self._update_check_worker
        if worker is None:
            return
        try:
            worker.resultReady.disconnect(self._onUpdateCheckResult)
        except TypeError:
            pass
        if worker.isRunning():
            worker.setParent(None)
            retired = set()
            retireThread(worker, retired)
            waitForThreads(retired, UPDATE_CHECK_SHUTDOWN_WAIT_MS)

    # --------------------------------------------------------
    # Window Close: Save State
    # --------------------------------------------------------
    def closeEvent(self, event):
        if not self._finishEditing() or not self._stopTransfersForClose():
            event.ignore()
            return
        self._closing = True
        self._workspace.restoreResults()
        if self._viewer_window is not None:
            self._viewer_window.close()
        self._left_quick_view.clear()
        self._right_quick_view.clear()
        self._resetLibraryDiscovery()
        waitForThreads(self._retired_library_threads, 200)
        self._detachUpdateCheckWorker()
        self._stopDriveSpaceWorker()

        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

        geo = self.geometry()
        self._settings.setSetting("window_geometry", {
            "x": geo.x(),
            "y": geo.y(),
            "width": geo.width(),
            "height": geo.height(),
        })
        self._settings.setPaneLayout(self._pane_layout)

        for side in ("left", "right"):
            self._snapshotPane(side)

        self._settings.applyBookmarkTreeSnapshot(self._bookmarks_panel.getStructure())

        self._saveSidebarState()

        self._warnIfSaveFailed(self._settings.saveAll())
        self._left_panel.shutdownBackgroundWork()
        self._right_panel.shutdownBackgroundWork()
        clearArchiveCache()
        event.accept()

    # --------------------------------------------------------
    # Method: _warnIfSaveFailed
    # Purpose: Tell the user when settings could not be written
    #          (disk full, permissions) instead of failing silently.
    # Output: bool - the saved flag passed in.
    # --------------------------------------------------------
    def _warnIfSaveFailed(self, saved):
        if not saved:
            config_dir = os.path.dirname(getattr(self._settings, "_settings_path", "") or "")
            QMessageBox.warning(
                self,
                "Settings not saved",
                "Your settings could not be written to disk.\n\n"
                f"Check free space and permissions for:\n{config_dir}",
            )
        return saved

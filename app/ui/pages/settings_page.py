from app.ui.components.design import MotifHeader
from app.ui.navigation import navigate
"""
Settings Page — Folder paths, .txt importer, JSON/CSV export, media player, backups, and preferences.
"""

import os
from pathlib import Path

from PyQt5.QtWidgets import QWidget,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,QScrollArea,QFrame,QGroupBox,QGridLayout,QFormLayout,QComboBox,QCheckBox,QFileDialog,QListWidget,QListWidgetItem,QProgressBar,QApplication,QLineEdit,QButtonGroup,QTabWidget
from app.ui.components.message_boxes import AppMessageBox as QMessageBox
from PyQt5.QtGui import QDesktopServices, QFont
from PyQt5.QtCore import Qt, QUrl, pyqtSignal, QThread

from app import __version__, db
from app import preferences as prefs
from app.ui.components.settings_switch import SettingsSwitch
from app.config import (
    get_theme, set_theme, get_quit_preference, set_quit_preference,
    get_media_player_type, set_media_player_type,
    get_custom_player_path, set_custom_player_path,
    detect_installed_players,
)
from app.core.scanner import scan_watched_directories, import_txt_file
from app.core.exporter import export_json, export_csv
from app.ui.dialogs.watched_import_dialog import WatchedImportDialog


class ScanWorker(QThread):
    """Background scanner thread."""
    progress = pyqtSignal(str, int, int)
    finished = pyqtSignal(dict)
    error = pyqtSignal(str)

    def run(self):
        try:
            def on_progress(msg, current, total):
                self.progress.emit(msg, current, total)
            from app.core.scanner import ScanProgress
            result = scan_watched_directories(progress_callback=on_progress, scan_progress=ScanProgress(self.isInterruptionRequested))
            self.finished.emit(result)
        except Exception as e:
            self.error.emit(str(e))


class SettingsPage(QWidget):
    """Settings and configuration page."""

    theme_changed = pyqtSignal(str)
    scan_completed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scan_worker = None
        self._setup_ui()
        from app.ui.settings_style import apply_layout
        apply_layout(self);self.refresh_home_style()

    def _show_settings_section(self,index):
        if not 0<=index<len(self.section_targets):return
        self.settings_scroll=self.tabs.widget(index)
        for n,button in enumerate(self.section_buttons):button.setChecked(n==index)
        if index==3:self._load_player_icons()

    def show_mobile_connection(self):
        self.tabs.setCurrentWidget(self.mobile_connection_scroll)

    def _load_player_icons(self):
        if getattr(self,'_player_icons_requested',False):return
        self._player_icons_requested=True
        from app.core.player_icons import cached_icons
        from app.ui.io_task import IOTask,track
        from PyQt5.QtGui import QIcon
        from PyQt5.QtCore import QSize
        worker=IOTask(cached_icons);self._player_icons_worker=worker;track(worker)
        def loaded(paths):
            from PyQt5 import sip
            if sip.isdeleted(self):return
            for value,button in self.player_cards:
                if value in paths:button.setIcon(QIcon(paths[value]));button.setIconSize(QSize(32,32))
        worker.succeeded.connect(loaded);worker.finished.connect(worker.deleteLater);worker.start()

    def refresh_home_style(self):
        from app.ui.settings_style import qss
        self.setProperty('animevaultOwnScaledStyle',True);self.setStyleSheet(qss())
        from app.ui.manga_pages import active
        nav=self.findChild(QFrame,'settings_navigation')
        if nav:
            nav.setFixedWidth(310 if active() else 242)
            if nav.parentWidget():nav.parentWidget().parentWidget().setFixedWidth(326 if active() else 258)
        if hasattr(self,'download_config'):
            from app.ui.home_style import colors,px
            c=colors();panel='#1c1a27' if not active() and QApplication.instance().property('animevaultTheme')!='light' and not QApplication.instance().property('animevaultHighContrast') else c['panel']
            self.download_config.setStyleSheet(f"QDialog#workflow_drawer, QDialog#workflow_drawer QWidget#workflow_body, QDialog#workflow_drawer QWidget#workflow_field {{background:{panel};color:{c['text']};border:none;}} QDialog#workflow_drawer QLabel {{font-size:{px(14)}px;background:transparent;color:{c['text']};}} QDialog#workflow_drawer QLineEdit, QDialog#workflow_drawer QComboBox {{font-size:{px(14)}px;}}")
        for switch in self.findChildren(SettingsSwitch):switch.setProperty('animevaultTwilightSwitch',True);switch.update()
        for card in getattr(self,'theme_cards',[]):card.update()
        from app.ui.settings_style import arrange_theme_cards
        arrange_theme_cards(self)
        for panel in self.findChildren(QFrame,'settings_panel'):
            panel.layout().setContentsMargins(*((30,30,30,30) if active() else (20,20,20,20)))
        for code in self.findChildren(QLabel,'settings_panel_code'):code.setVisible(active())
        if nav:nav.setMaximumHeight(nav.sizeHint().height())

    def resizeEvent(self,event):
        super().resizeEvent(event)
        from app.ui.settings_style import arrange_theme_cards
        arrange_theme_cards(self)

    preferences_changed = pyqtSignal()

    def _add_panel(self,panel):
        title=panel.property('settings_section')
        categories={
            'Appearance and accessibility':'Appearance & Accessibility','Application behavior':'Appearance & Accessibility','About':'Appearance & Accessibility',
            'Metadata and AniList':'Metadata & AniList','Scanning and organization':'Scanning & Organization','Library roots and scanning':'Scanning & Organization',
            'Watched list import':'Watchers & Import Lists','Media player':'Media Player','Database and backup':'Database & Backup','Downloads':'Downloads & Sources'}
        column=self._tab_layouts[categories[title]]
        column.insertWidget(column.count()-1,panel)

    def _extend_settings(self):
        from app.ui.settings_sections import extend_settings
        extend_settings(self)

    def _panel(self, title, heading=None):
        from app.ui.components.paper_card import PaperCard
        panel = PaperCard()
        panel.setObjectName("settings_panel")
        panel.setProperty("settings_section", title)
        box = QVBoxLayout(panel)
        box.setContentsMargins(20, 20, 20, 20)
        box.setSpacing(0)
        label=heading or title
        code=QLabel('/// '+label.upper().replace(' AND ','_').replace(' ','_'))
        code.setObjectName('settings_panel_code');box.addWidget(code)
        box.addSpacing(8)
        heading = QLabel(label)
        heading.setObjectName("settings_panel_title")
        box.addWidget(heading)
        box.addSpacing(6)
        return panel, box

    def _row(self, box, title, hint="", control=None):
        from app.ui.settings_style import add_settings_row
        return add_settings_row(box,title,hint,control)

    def _toggle(self, box, title, hint, key):
        switch = SettingsSwitch(prefs.enabled(key))
        switch.toggled.connect(lambda value: self._save_preference(key, value))
        self._row(box, title, hint, switch)
        return switch

    def _save_preference(self, key, value):
        prefs.save(key, value)
        if key in ("reduce_motion", "high_contrast", "decorations"):
            self.theme_changed.emit(self.theme_combo.currentData())
        self.preferences_changed.emit()

    @staticmethod
    def _button(text, callback, primary=False):
        button = QPushButton(text)
        button.setCursor(Qt.PointingHandCursor)
        button.setMinimumHeight(36)
        button.setProperty("accent", primary)
        button.clicked.connect(callback)
        return button

    def _setup_ui(self):
        self.setObjectName("settings_page")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setContentsMargins(28, 12, 28, 24)
        header = MotifHeader("\u8a2d\u5b9a")
        heading = QVBoxLayout(header)
        heading.setContentsMargins(0, 0, 0, 0)
        title = QLabel("Settings")
        title.setObjectName("settings_heading")
        heading.addWidget(title)
        subtitle = QLabel("Your library, playback and download preferences. Changes are saved across restarts.")
        subtitle.setObjectName("settings_subtitle")
        subtitle.setWordWrap(True)
        heading.addWidget(subtitle)
        layout.addWidget(header)
        self.tabs = QTabWidget()
        self.tabs.setObjectName('settings_tabs')
        self.tabs.setDocumentMode(True)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.ElideNone)
        self.tabs.setAccessibleName("Settings categories")
        self._tab_layouts = {}
        from app.ui.settings_style import SECTION_NAMES
        for name, caption in SECTION_NAMES.items():
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            content = QWidget()
            content.setObjectName("settings_content")
            column = QVBoxLayout(content)
            column.setContentsMargins(0, 20, 0, 0)
            column.setSpacing(20)
            column.addStretch()
            self._tab_layouts[name] = column
            scroll.setWidget(content)
            index = self.tabs.addTab(scroll, caption.replace('&','&&'))
            self.tabs.setTabToolTip(index, caption)
        layout.addWidget(self.tabs, 1)

        from app.ui.pages.mobile_connection_settings import MobileConnectionSettings
        mobile_panel, mobile_box = self._panel('Mobile Connection')
        mobile_column = self._tab_layouts['Mobile Connection']
        mobile_column.insertWidget(0, mobile_panel)
        self.mobile_connection_scroll = self.tabs.widget(self.tabs.count()-1)
        self.mobile_connection = MobileConnectionSettings(self, mobile_box)

        panel, box = self._panel("Appearance and accessibility")
        self.theme_combo = QComboBox()
        from app.ui.theme_catalog import THEME_CHOICES
        for label, value in THEME_CHOICES:
            self.theme_combo.addItem(label, value)
        self.theme_combo.setCurrentIndex(max(0, self.theme_combo.findData(get_theme())))
        self.theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        self._row(box, "Theme", "Choose an appearance for Anime Vault", self.theme_combo)
        self._toggle(box, "Compact library", "Show the compact list instead of the poster grid", "compact_library")
        self.search_results_focus_switch=self._toggle(box, 'Focus search results automatically',
            'Move focus and scroll to results after Search or Enter. Typing keeps focus in the search field.', 'search_results_focus')
        self.search_results_focus_switch.setAccessibleName('Focus search results automatically')
        self.release_position=QComboBox()
        for label,value in [('Above hero banner','above_hero'),('Above broadcast schedule','above_schedule'),('Above All anime','above_all')]:self.release_position.addItem(label,value)
        self.release_position.setCurrentIndex(max(0,self.release_position.findData(db.get_state('home.release_position','above_all'))))
        def release_position_changed():
            db.set_state('home.release_position',self.release_position.currentData());self.preferences_changed.emit()
        self.release_position.currentIndexChanged.connect(release_position_changed)
        self._row(box,'New seasons and episodes','Choose where this section appears on Home',self.release_position)
        self._toggle(box, "Reduce motion", "Turn off hover and transition animations", "reduce_motion")
        size_row = QWidget()
        size_layout = QHBoxLayout(size_row)
        size_layout.setContentsMargins(4, 4, 4, 4)
        size_layout.setSpacing(4)
        size_row.setObjectName("settings_segments")
        self.size_buttons = QButtonGroup(self)
        for text, value in (("Default", "1.0"), ("Large", "1.15"), ("Extra large", "1.3")):
            button = QPushButton(text)
            button.setCheckable(True)
            button.setChecked(str(prefs.text_scale()) == value)
            button.setCursor(Qt.PointingHandCursor)
            button.setMinimumHeight(36)
            button.clicked.connect(lambda checked, val=value: self._set_text_size(val))
            size_layout.addWidget(button)
            self.size_buttons.addButton(button)
        self._row(box, "Text size", "Scale labels, buttons and tables", None)
        box.addWidget(size_row, 0, Qt.AlignLeft)
        self._toggle(box, "High contrast", "Stronger borders and text; also follows Windows", "high_contrast")
        self._toggle(box, "Decorative kanji and patterns", "Turn off for a calmer, plainer look", "decorations")
        self._add_panel(panel)

        panel, box = self._panel("Media player")
        self.player_combo = QComboBox()
        for label, value in (("Windows default", "default"), ("VLC", "vlc"), ("MPV", "mpv"), ("MPC-HC", "mpc-hc"), ("PotPlayer", "potplayer"), ("Custom executable", "custom")):
            self.player_combo.addItem(label, value)
        self.player_combo.setCurrentIndex(max(0, self.player_combo.findData(get_media_player_type())))
        self._row(box, "Default player", "Used by Resume and Play episode", self.player_combo)
        self.custom_path_edit = QLineEdit(get_custom_player_path() or "")
        self.custom_path_edit.setPlaceholderText("Player executable path")
        self.custom_path_edit.editingFinished.connect(lambda:set_custom_player_path(self.custom_path_edit.text()))
        path_control = QWidget()
        path_layout = QHBoxLayout(path_control)
        path_layout.setContentsMargins(0, 0, 0, 0)
        path_layout.addWidget(self.custom_path_edit, 1)
        path_layout.addWidget(self._button("Browse...", self._browse_custom_player))
        self.custom_path_box = self._row(box, "Executable", "", path_control)
        self.custom_path_box.setVisible(get_media_player_type() == "custom")
        self.player_combo.currentIndexChanged.connect(self._on_player_changed)
        self._row(box, "Installed players", "Find VLC, MPV, MPC-HC and PotPlayer", self._button("Detect players", self._auto_detect_players))
        self.player_status = QLabel("")
        self.player_status.setObjectName("settings_hint")
        self.player_status.setWordWrap(True)
        box.addWidget(self.player_status)
        self._add_panel(panel)

        panel, box = self._panel("Metadata and AniList", heading="Metadata and adult access")
        self._toggle(box, "Automatic metadata updates", "Check for new seasons and episodes", "metadata_auto")
        self._toggle(box, "Prefer official English titles", "Fall back to Romaji and Japanese; applies to new matches", "prefer_english")
        self._toggle(box, "Allow mature (18+) titles", "Include adult titles in search results", "allow_mature")
        self._toggle(box, "Rematch low-confidence titles", "Allow automatic exact-title checks for entries needing review", "rematch_low_confidence")

        # Adult content library visibility and password protection
        from app.core import adult_content as sec
        self.adult_library_switch = SettingsSwitch(sec.is_adult_unlocked())
        self.adult_library_switch.toggled.connect(self._on_adult_library_toggled)
        self.adult_library_row = self._row(box, "Show adult (18+) anime in library", "Display adult anime in library, statistics, and release updates. Protected by password.", self.adult_library_switch)

        self.adult_autolock_switch = SettingsSwitch(sec.get_auto_lock_on_restart())
        self.adult_autolock_switch.toggled.connect(sec.set_auto_lock_on_restart)
        self.adult_autolock_row = self._row(box, "Auto-lock on app restart", "Automatically hide and lock adult anime whenever Anime Vault closes or restarts.", self.adult_autolock_switch)

        self.adult_change_pwd_btn = self._button("Change password", self._open_change_adult_password)
        self.adult_change_pwd_row = self._row(box, "Adult access password", "Update PIN/password and security recovery questions.", self.adult_change_pwd_btn)
        self._update_adult_subcontrols()

        self._add_panel(panel)

        panel, box = self._panel("Application behavior")
        self.quit_combo = QComboBox()
        for label, value in (("Always ask", ""), ("Minimize to tray", "tray"), ("Exit completely", "exit")):
            self.quit_combo.addItem(label, value)
        self.quit_combo.setCurrentIndex(max(0, self.quit_combo.findData(get_quit_preference() or "")))
        self.quit_combo.currentIndexChanged.connect(self._on_quit_pref_changed)
        self._row(box, "Close button", "Choose what happens when the window closes", self.quit_combo)
        from app.config import get_always_admin, set_always_admin
        self.always_admin_cb = SettingsSwitch(get_always_admin())
        self.always_admin_cb.toggled.connect(set_always_admin)
        self._row(box, "Always run as administrator", "Applies on next launch. Windows approval is still required.", self.always_admin_cb)
        self._add_panel(panel)
        panel, box = self._panel("About")
        github = self._button("About us on GitHub", self._open_project_repository)
        github.setObjectName("settings_project_github")
        self._row(box, "Anime Vault", f"Version {__version__}", github)
        github.setAccessibleName(github.text())
        self._add_panel(panel)

        panel, box = self._panel("Scanning and organization")
        self._toggle(box, "Flat folder detection", "Treat direct root video files as Season 1", "flat_detection")
        self._toggle(box, "Preview file movements", "Require confirmation before organizing", "preview_moves")
        self.schedule_combo = QComboBox()
        for label, value in (("Manual only", "manual"), ("On startup", "startup"), ("Every hour", "hourly"), ("Every day", "daily")):
            self.schedule_combo.addItem(label, value)
        self.schedule_combo.setCurrentIndex(max(0, self.schedule_combo.findData(db.get_state("scan_schedule", "startup"))))
        self.schedule_combo.currentIndexChanged.connect(self._set_schedule)
        self._row(box, "Scheduled scan", "Check folders for newly added anime", self.schedule_combo)
        self._add_panel(panel)

        panel, box = self._panel("Watched list import")
        self._toggle(box, "Auto-select high-confidence matches", "Select matches at 90% or higher; Apply still confirms the import", "import_auto")
        self._toggle(box, "Review ambiguous matches", "Leave uncertain matches unchecked for your review", "import_review")
        self._toggle(box, "Ignore duplicate entries", "Skip repeated titles and entries already in the library", "import_ignore_duplicates")
        self._row(box, "Import watched list", "Review anime titles from a text file", self._button("Open importer (Ctrl+I)", self._open_watched_importer))
        self._add_panel(panel)

        panel, box = self._panel("Database and backup")
        self._row(box, "Database", "library.db - SQLite (WAL)")
        self._row(box, "Backup", "Save a copy of the library before making changes", self._button("Create backup", self._backup_db))
        self.full_backup=QCheckBox('Full app-state backup (ZIP)');self.full_backup.setChecked(db.get_state('backup.full_profile','0')=='1');box.addWidget(self.full_backup)
        self.backup_caches=QCheckBox('Include cached posters, banners and thumbnails — can be very large');self.backup_caches.setChecked(db.get_state('backup.include_caches','0')=='1');box.addWidget(self.backup_caches)
        self.backup_caches.setEnabled(self.full_backup.isChecked())
        self.full_backup.toggled.connect(lambda value:(db.set_state('backup.full_profile','1' if value else '0'),self.backup_caches.setEnabled(value)))
        self.backup_caches.toggled.connect(lambda value:db.set_state('backup.include_caches','1' if value else '0'))
        note=QLabel('Full backup includes library paths, watch history, ratings, notes, window/settings state, download records and resume metadata. Video files, API tokens and Chrome registration are excluded.');note.setWordWrap(True);note.setObjectName('settings_hint');box.addWidget(note)
        self._row(box, "Restore", "Restore a saved library; a safety copy is kept. Restart required afterward.", self._button("Restore backup", self._restore_db))
        exports = QWidget()
        buttons = QHBoxLayout(exports)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.addWidget(self._button("JSON", self._export_json))
        buttons.addWidget(self._button("CSV", self._export_csv))
        self._row(box, "Export", "Full library for safe keeping", exports)
        self.backup_status = QLabel("")
        self.backup_status.setObjectName("settings_hint")
        self.backup_status.setWordWrap(True)
        box.addWidget(self.backup_status)
        self._add_panel(panel)

        panel, box = self._panel("Downloads")
        self._row(box, "Download activity", "Setup is below. Transfers and release searches have their own Downloads destination.")
        def open_queue():
            host=self.window()
            if hasattr(host,'_on_nav_clicked'):host._on_nav_clicked(5)
        box.addWidget(self._button("Open Downloads",open_queue))
        self._add_panel(panel)

        panel, box = self._panel("Library roots and scanning")
        detail = QLabel("Folders used to discover and index your anime.")
        detail.setObjectName("settings_hint")
        box.addWidget(detail)
        box.addSpacing(12)
        self.dirs_list = QListWidget()
        self.dirs_list.setMinimumHeight(110)
        self.dirs_list.setMaximumHeight(160)
        box.addWidget(self.dirs_list)
        box.addSpacing(12)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addWidget(self._button("+ Add folder", self._add_directory))
        buttons.addWidget(self._button("Remove selected", self._remove_directory))
        buttons.addStretch()
        box.addLayout(buttons)
        box.addSpacing(12)
        box.addWidget(self._button("Scan all directories", self._scan_directories, True), 0, Qt.AlignLeft)
        self.scan_progress = QProgressBar()
        self.scan_progress.hide()
        box.addWidget(self.scan_progress)
        self.scan_status = QLabel("")
        self.scan_status.setObjectName("settings_hint")
        self.scan_status.setWordWrap(True)
        box.addWidget(self.scan_status)
        self._add_panel(panel)
        self._refresh_dirs_list()
        self._extend_settings()

    def _update_adult_subcontrols(self):
        from app.core import adult_content as sec
        is_pwd_set = sec.is_password_configured()
        is_unlocked = sec.is_adult_unlocked()
        if hasattr(self, 'adult_autolock_row'):
            self.adult_autolock_row.setVisible(is_pwd_set)
        if hasattr(self, 'adult_change_pwd_row'):
            self.adult_change_pwd_row.setVisible(is_pwd_set)
        if hasattr(self, 'adult_library_switch'):
            self.adult_library_switch.blockSignals(True)
            self.adult_library_switch.setChecked(is_unlocked)
            self.adult_library_switch.blockSignals(False)

    def _on_adult_library_toggled(self, checked):
        from app.core import adult_content as sec
        from app.ui.dialogs.adult_password_dialog import AdultPasswordDialog
        if checked:
            mode = AdultPasswordDialog.MODE_UNLOCK if sec.is_password_configured() else AdultPasswordDialog.MODE_SET_INITIAL
            dlg = AdultPasswordDialog(self, mode=mode)
            if dlg.exec_() == AdultPasswordDialog.Accepted:
                self._update_adult_subcontrols()
                self.preferences_changed.emit()
            else:
                self.adult_library_switch.blockSignals(True)
                self.adult_library_switch.setChecked(False)
                self.adult_library_switch.blockSignals(False)
        else:
            sec.lock()
            self._update_adult_subcontrols()
            self.preferences_changed.emit()

    def _open_change_adult_password(self):
        from app.ui.dialogs.adult_password_dialog import AdultPasswordDialog
        dlg = AdultPasswordDialog(self, mode=AdultPasswordDialog.MODE_CHANGE)
        dlg.exec_()
        self._update_adult_subcontrols()

    def _set_text_size(self, value):
        db.set_state("text_scale", value)
        self.theme_changed.emit(self.theme_combo.currentData())

    def _set_schedule(self):
        db.set_state("scan_schedule", self.schedule_combo.currentData())
        self.preferences_changed.emit()

    def _refresh_dirs_list(self):
        self.dirs_list.clear()
        dirs = db.get_watched_directories()
        for d in dirs:
            state = d.get('availability','UNSCANNED')
            suffix = ' · ' + state.title() if state in ('OFFLINE','INACCESSIBLE') else ''
            item = QListWidgetItem(d["folder_path"] + suffix)
            item.setToolTip(d.get('scan_error') or d['folder_path'])
            item.setData(Qt.UserRole, d["id"])
            self.dirs_list.addItem(item)

    def _add_directory(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Anime Root Folder")
        if folder:
            db.add_watched_directory(folder)
            self._refresh_dirs_list()
            self.preferences_changed.emit()

    def _remove_directory(self):
        item = self.dirs_list.currentItem()
        if not item:
            QMessageBox.information(self, "Select", "Please select a directory to remove.")
            return
        dir_id = item.data(Qt.UserRole)
        db.remove_watched_directory(dir_id)
        self._refresh_dirs_list()
        self.preferences_changed.emit()

    def _scan_directories(self):
        if self._scan_worker and self._scan_worker.isRunning(): return
        self.scan_progress.setVisible(True)
        self.scan_progress.setRange(0, 0)
        self.scan_status.setText("Scanning directories...")

        self._scan_worker = ScanWorker()
        from app.ui.components.operation_progress import watch
        watch(self, self._scan_worker, 'Scanning library folders', progress=self._scan_worker.progress, major=True)
        from app.ui.io_task import track
        track(self._scan_worker)
        self._scan_worker.progress.connect(self._on_scan_progress)
        self._scan_worker.finished.connect(self._on_scan_finished)
        self._scan_worker.error.connect(self._on_scan_error)
        self._scan_worker.start()

    def _on_scan_progress(self, msg: str, current: int, total: int):
        if total > 0:
            self.scan_progress.setRange(0, total)
            self.scan_progress.setValue(current)
        self.scan_status.setText(msg)

    def _on_scan_finished(self, result: dict):
        self.scan_progress.setVisible(False)
        self.scan_status.setText(
            f"✅ Scan complete! "
            f"Scanned: {result.get('scanned', 0)} • "
            f"New: {result.get('new', 0)} • "
            f"Updated: {result.get('updated', 0)}"
        )
        errors = result.get("errors", [])
        if errors:
            self.scan_status.setText(
                self.scan_status.text() + f" • ⚠️ {len(errors)} errors"
            )
        self.scan_completed.emit()

    def _on_scan_error(self, error: str):
        self.scan_progress.setVisible(False)
        self.scan_status.setText(f"❌ Error: {error}")

    def _on_player_changed(self):
        val = self.player_combo.currentData()
        set_media_player_type(val)
        self.custom_path_box.setVisible(val == "custom")

    def _browse_custom_player(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Media Player Executable", "", "Executables (*.exe);;All Files (*.*)"
        )
        if path:
            self.custom_path_edit.setText(path)
            set_custom_player_path(path)

    def _auto_detect_players(self):
        found = detect_installed_players()
        if found:
            details = ", ".join(f"{k.upper()}: {v}" for k, v in found.items())
            self.player_status.setText(f"✅ Detected: {list(found.keys())}")
            QMessageBox.information(self, "Players Detected", f"Found media players:\n\n{details}")
        else:
            self.player_status.setText("No external players found in standard paths.")
            QMessageBox.information(
                self, "Not Found",
                "No VLC, MPV, MPC-HC or PotPlayer installations were found in standard directories. "
                "You can specify a custom executable path."
            )

    def _open_watched_importer(self):
        dlg = WatchedImportDialog(parent=self)
        dlg.import_completed.connect(self.scan_completed.emit)
        navigate(dlg)

    def _backup_db(self):
        from app.ui.io_task import start
        operation=db.backup_database
        if self.full_backup.isChecked():
            caches=self.backup_caches.isChecked()
            if QMessageBox.question(self,'Create full app backup?', 'This saves private library paths, history, settings and download state. '+('Cached images can make the backup very large and take longer. ' if caches else '')+'Video files are not included. Keep the backup private. Continue?',QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:return
            from app.core.profile_backup import create_backup
            operation=lambda:create_backup(caches)
        start(self,operation,lambda path:self.backup_status.setText('Backup created: '+str(path)),major=True,
              operation_title='Creating full app backup' if self.full_backup.isChecked() else 'Backing up database')

    def _restore_db(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Backup to Restore", "", "Anime Vault backups (*.db *.zip);;All Files (*.*)"
        )
        if not path:
            return

        confirm = QMessageBox.question(
            self, "Confirm Restore",
            "Restoring a database will replace your current library.\n"
            "An automatic safety copy of your current database will be preserved.\n\n"
            "After a successful restore, restart Anime Vault to load the restored database and settings. Only the app restarts, not Windows.\n\n"
            "Do you wish to proceed?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if confirm == QMessageBox.Yes:
            from app.ui.io_task import start, running
            from app.core import builtin_torrents
            from app.core.downloads import jobs
            from app.core.download_queue import status
            active=getattr(self.window(),'_running_threads',lambda:[])()
            from app.ui.user_edits import user_edits
            if running() or active or user_edits().pending or builtin_torrents.active() or any(status(item) in ('Queued','Downloading') for item in jobs()):
                message='Restore has not started. Stop transfers and wait for background tasks before restoring. If the built-in downloader is still running, disable downloads and reopen Anime Vault before restoring.'
                self.backup_status.setText(message)
                QMessageBox.warning(self,'Restore not started',message)
                return
            if path.lower().endswith('.zip'):
                from app.core.profile_backup import restore_backup
                operation=lambda:restore_backup(path)
            else:operation=lambda:db.restore_database(path)
            host=self.window()
            paused=[]
            for owner,name in ((host,'_reminder_timer'),(getattr(host,'_download_monitor',None),'timer'),
                               (getattr(host,'_magnet_inbox',None),'timer'),(getattr(host,'_library_watchers',None),'import_timer'),
                               (getattr(host,'_library_watchers',None),'debounce')):
                timer=getattr(owner,name,None)
                if timer is not None and timer.isActive():paused.append((timer,timer.interval()));timer.stop()
            self._restore_succeeded=False
            start(self,operation,self._database_restored,major=True,operation_title='Restoring database and app state' if path.lower().endswith('.zip') else 'Restoring database')
            host.setEnabled(False)
            def finished():
                if not self._restore_succeeded:
                    host.setEnabled(True)
                    for timer,interval in paused:timer.start(interval)
            self._apply_worker.finished.connect(finished)

    def _database_restored(self,_):
        self._restore_succeeded=True
        host=self.window();host._restore_restart_required=True
        self.backup_status.setText('Restore complete. Restart required to load the restored database and settings. A safety backup was kept.')
        host.setEnabled(True)
        central=getattr(host,'centralWidget',lambda:None)()
        if central is not None:central.setEnabled(False)
        while True:
            notice=QMessageBox(QMessageBox.Information,'Restore complete — restart required',
                'Your backup was restored successfully. A safety copy was kept.\n\n'
                'Restart Anime Vault to load the restored library, settings and caches. Windows will not restart.',parent=host)
            restart=notice.addButton('Restart Anime Vault',QMessageBox.AcceptRole)
            notice.addButton('Close app',QMessageBox.RejectRole);notice.setDefaultButton(restart);notice.exec_()
            if notice.clickedButton() is restart:
                action=getattr(host,'_restart_app',None)
                if action is not None and action() is False:continue
                if action is not None:return
            force_exit=getattr(host,'_force_exit',None)
            if force_exit is not None:force_exit()
            else:host.close()
            return

    def _export_json(self):
        from app.ui.io_task import start
        start(self,export_json,lambda path:self.backup_status.setText('Exported: '+str(path)))

    def _export_csv(self):
        from app.ui.io_task import start
        start(self,export_csv,lambda path:self.backup_status.setText('Exported: '+str(path)))

    def _on_theme_changed(self):
        theme = self.theme_combo.currentData()
        set_theme(theme)
        self.theme_changed.emit(theme)

    def _open_project_repository(self):
        QDesktopServices.openUrl(QUrl("https://github.com/Agent47c/Anime-Vault"))

    def _on_quit_pref_changed(self):
        pref = self.quit_combo.currentData()
        set_quit_preference(pref)

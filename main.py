"""
Anime Library & Storage Manager — Entry Point

Runs the PyQt5 desktop GUI and background FastAPI streaming server.
Run with:
    python main.py
"""

import sys
import os
from pathlib import Path

if __name__=='__main__' and sys.argv[1:2]==['--restart-after']:
    from app.restart import wait_for_parent
    wait_for_parent(int(sys.argv[2]))
    del sys.argv[1:3]

# Run before importing configuration, logging or any user-database consumer.
if __name__ == '__main__' and sys.argv[1:2] == ['--self-test']:
    from app.packaging_checks import run
    raise SystemExit(run(sys.argv[2:]))

# AUDIT-START: passive measurements only; remove this block after the audit.
if os.environ.get('APP_PROFILE') == '1':
    from app.audit_profile import bootstrap
    bootstrap()
# AUDIT-END

# Ensure project root is in sys.path
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# Native host mode must run before GUI/logging/server imports: Chrome owns
# stdin/stdout and expects a single length-prefixed JSON response.
if __name__=='__main__' and sys.argv[1:2]==['--native-magnet-host']:
    from app.core.chrome_bridge import run
    raise SystemExit(run(sys.argv[2:]))

if __name__=='__main__' and sys.argv[1:2]==['--builtin-torrent-host']:
    from builtin_torrent_host import run
    raise SystemExit(run())

from app.startup import prepare_windowed_logging
prepare_windowed_logging()

from PyQt5.QtWidgets import QApplication
from app.ui.components.message_boxes import AppMessageBox as QMessageBox
from PyQt5.QtCore import QObject, Qt, pyqtSignal

from app import db
from app import __version__
from app.instance_lock import profile_instance_lock
from app.config import get_theme
from app.ui.theme import apply_theme
from app.ui.main_window import MainWindow
from app.api import server


class MobileEvents(QObject):
    imported = pyqtSignal(int)


def main():
    incoming=sys.argv[1:]==['--from-browser']

    # 1. Enable High-DPI display scaling
    if hasattr(Qt, "AA_EnableHighDpiScaling"):
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    if hasattr(Qt, "AA_UseHighDpiPixmaps"):
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    # AUDIT-START
    if os.environ.get('APP_PROFILE') == '1':
        from time import perf_counter
        audit_qt_start=perf_counter()
    # AUDIT-END
    app = QApplication([sys.argv[0]] if incoming else sys.argv)
    # AUDIT-START
    if os.environ.get('APP_PROFILE') == '1':
        from app.audit_profile import attach
        attach(app,(perf_counter()-audit_qt_start)*1000)
    # AUDIT-END
    app.setApplicationName("Anime Vault")
    app.setApplicationVersion(__version__)
    app.setOrganizationName("AnimeManager")
    if sys.platform == 'win32':
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('AnimeVault.Desktop.MediaManager')
        except Exception:
            pass
    from app.ui.icons import app_icon
    app.setWindowIcon(app_icon())

    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    instance_lock = profile_instance_lock(db.DATA_DIR)
    if not instance_lock.tryLock():
        if not incoming:
            QMessageBox.information(None, "Anime Vault", "Anime Vault is already open. Check the Windows system tray.")
        return

    # The native host queued the link before starting the GUI. Check the existing
    # instance before elevation so another server is never started for a click.
    if sys.platform == 'win32' and db.DB_PATH.is_file():
        from app.config import get_always_admin
        import ctypes
        if get_always_admin() and not ctypes.windll.shell32.IsUserAnAdmin():
            from run_as_admin import launch
            instance_lock.unlock()
            try:
                launch(['--from-browser']) if incoming else launch()
            except Exception as error:
                ctypes.windll.user32.MessageBoxW(None,str(error),'Administrator launch',0x10)
            return

    db.init_db()
    from app.core.adult_content import initialize_session
    initialize_session()
    from app.startup import hold_installer_mutex
    hold_installer_mutex()
    from app.core.chrome_bridge import refresh_installed_launcher
    try:
        refresh_installed_launcher()
    except OSError as error:
        print(f'Could not update the Chrome bridge launcher: {error}', file=sys.stderr)
    server.start_server()

    # 5. Apply visual theme (dark by default)
    current_theme = get_theme()
    apply_theme(app, current_theme)

    # 6. Instantiate and display main window
    window = MainWindow()
    window.show()

    # 7. Ensure clean server shutdown on exit
    from app.api.mobile import MobileListener
    from app.ui.artwork import artwork_loader

    def refresh_mobile_import(fid):
        window._on_release_imported()
        record = db.get_franchise(fid)
        if record:
            artwork_loader().request(record, allow_network=True)

    mobile_events = MobileEvents(window)
    mobile_events.imported.connect(refresh_mobile_import, Qt.QueuedConnection)
    mobile_listener = MobileListener(mobile_events.imported.emit)
    mobile_panel = window.settings_page.mobile_connection

    def apply_mobile_settings(settings, *, persist=True):
        try:
            mobile_listener.configure(settings, persist=persist)
        except (ValueError, OSError) as error:
            mobile_panel.report_connection(mobile_listener.settings)
            mobile_panel.status.setText(f'Could not apply mobile settings. {error}')
        else:
            mobile_panel.report_connection(settings)
            mobile_panel.status.clear()

    mobile_panel.apply_requested.connect(apply_mobile_settings)
    if mobile_panel.initial_settings.enabled:
        apply_mobile_settings(mobile_panel.initial_settings, persist=False)
    app.aboutToQuit.connect(mobile_listener.close)
    app.aboutToQuit.connect(server.stop_server)

    # 8. Start main GUI event loop
    exit_code = app.exec_()
    # AUDIT-START
    if os.environ.get('APP_PROFILE') == '1':
        from app.audit_profile import detach
        detach(app)
    # AUDIT-END
    instance_lock.unlock()
    os._exit(exit_code)


if __name__ == "__main__":
    main()

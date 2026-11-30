"""Tests ensuring Exit Completely cleanly shuts down and never lingers in background."""
import unittest
from unittest.mock import Mock, patch
from PyQt5.QtWidgets import QApplication
import test_ui_regressions as support
from app.ui.main_window import MainWindow
from app.core import downloads


class ExitCompletelyTests(unittest.TestCase):
    setUp = support.Regressions.setUp
    tearDown = support.Regressions.tearDown

    @classmethod
    def setUpClass(cls):
        support.Regressions.setUpClass.__func__(cls)

    def test_force_exit_triggers_clean_shutdown(self):
        with patch.object(MainWindow, "_check_new_anime"), \
             patch("app.ui.pages.organizer_page.OrganizerPage._start_scan"):
            window = MainWindow()

        window.tray_icon = Mock()
        with patch("os._exit") as mock_os_exit, \
             patch.object(window, "_cleanup_and_exit", return_value=False) as cleanup:

            window._force_exit()

            cleanup.assert_called_once()
            mock_os_exit.assert_not_called()
            self.assertTrue(window.tray_icon.hide.called)
            self.assertFalse(window.isVisible())

        window.deleteLater()

    def test_tray_exit_waits_for_native_helper_without_reentering_shutdown(self):
        with patch.object(MainWindow, "_check_new_anime"), \
             patch("app.ui.pages.organizer_page.OrganizerPage._start_scan"):
            window = MainWindow()

        window.tray_icon = Mock()
        window._shutdown_ticks = 25  # Beyond the deadline for other workers.
        window._shutdown_pending = True
        window._torrent_shutdown_worker = Mock()

        with patch("os._exit") as mock_os_exit, \
             patch("app.api.server.stop_server") as stop_server, \
             patch("app.core.downloads.shutdown_builtin") as shutdown, \
             patch.object(QApplication, "closeAllWindows"), \
             patch.object(QApplication, "quit"), \
             patch.object(window, '_running_threads', return_value=[window._torrent_shutdown_worker]) as running:

            window._force_exit()
            window._finish_pending_exit()
            mock_os_exit.assert_not_called()
            stop_server.assert_not_called()
            running.return_value = []
            window._finish_pending_exit()
            shutdown.assert_not_called()  # The GUI never takes the downloader's lock.
            stop_server.assert_called_once_with()
            mock_os_exit.assert_called_with(0)

        window.deleteLater()

    def test_exit_can_finish_if_download_shutdown_exceeds_its_deadline(self):
        with patch.object(MainWindow, '_check_new_anime'), patch('app.ui.pages.organizer_page.OrganizerPage._start_scan'):
            window = MainWindow()
        self.addCleanup(window.deleteLater)
        window._shutdown_deadline = 0
        window._shutdown_ticks = 320
        window._torrent_shutdown_worker = Mock()
        with (
            patch.object(window,'_running_threads',return_value=[window._torrent_shutdown_worker]),
            patch.object(window,'_active_task_page',return_value=None),
            patch('app.core.builtin_torrents.stop_unresponsive') as stop,
            patch('app.api.server.stop_server'),
            patch.object(QApplication,'quit'),
            patch('os._exit') as exit_process,
        ):
            window._finish_pending_exit()
        stop.assert_called_once_with()
        exit_process.assert_called_once_with(0)

    def test_download_shutdown_interrupts_helper_if_queue_lock_is_stuck(self):
        lock=Mock()
        lock.acquire.side_effect=[False,True]
        with (
            patch.object(downloads,'_lock',lock),
            patch('app.core.builtin_torrents.stop_unresponsive') as stop,
            patch('app.core.builtin_torrents.shutdown') as shutdown,
        ):
            downloads.shutdown_builtin()
        stop.assert_called_once_with()
        shutdown.assert_called_once_with()
        lock.release.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()


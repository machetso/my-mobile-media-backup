"""Bug list of 2026-12-24: scrolling while a job runs, the window stays maximized when the phone app
is updated, the status during a backup shows the real connection, no time left before it can be
realistic, the remembered speed is the whole backup's. No real phone, network or settings."""
import os
import tempfile
import unittest
from unittest import mock

try:
    import PySide6  # noqa: F401
    HAVE_QT = True
except ImportError:
    HAVE_QT = False


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class BusyWindowTest(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name, "APPDATA": self.tmp.name,
                                                "PHONEBACKUP_NO_PRESENCE": "1", "HOME": self.tmp.name})
        self.env.start()
        from PySide6.QtWidgets import QApplication
        from phonebackup import gui
        self.gui = gui
        self.app = QApplication.instance() or QApplication([])
        self.patches = [mock.patch.object(gui.MainWindow, "_adb_poller", lambda s: None),
                        mock.patch.object(gui, "find_adb", lambda cfg: None)]
        for p in self.patches:
            p.start()
        self.w = gui.MainWindow()

    def tearDown(self):
        self.w._set_busy(False)
        self.w.close()
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.tmp.cleanup()

    def _send(self, widget, etype):
        from PySide6.QtCore import QEvent
        f = self.w._busy_filter
        ev = QEvent(etype)
        return f.eventFilter(widget, ev)

    def test_pages_stay_enabled_and_scrollable_while_busy(self):
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QPushButton, QScrollArea, QScrollBar
        self.w._set_busy(True)
        self.assertTrue(self.w.pages.isEnabled())                    # scroll bars and wheel work
        btn = self.w.pages.findChildren(QPushButton)[0]
        self.assertTrue(self._send(btn, QEvent.MouseButtonPress))     # but no clicks …
        self.assertTrue(self._send(btn, QEvent.KeyPress))             # … and no typing
        self.assertFalse(self._send(btn, QEvent.Wheel))               # scrolling goes through
        bar = next(a for a in self.w.pages.findChildren(QScrollArea)).verticalScrollBar()
        self.assertIsInstance(bar, QScrollBar)
        self.assertFalse(self._send(bar, QEvent.MouseButtonPress))    # dragging the scroll bar
        self.w._set_busy(False)
        self.assertIsNone(self.w._busy_filter)

    def test_install_question_keeps_maximized(self):
        from PySide6.QtCore import Qt
        self.w.showMaximized()
        self.app.processEvents()
        state = self.w.windowState()
        with mock.patch.object(self.gui.InstallAskDialog, "exec", lambda *a: 0):
            try:
                self.w.answer("install", ("Title", "Text", "", None))
            except Exception:  # noqa: BLE001 - only the window state matters here
                pass
        self.assertEqual(self.w.windowState() & Qt.WindowMaximized, state & Qt.WindowMaximized)

    def test_status_follows_backup_connection(self):
        src = mock.MagicMock()
        src.device_name, src.manufacturer, src.kind = "Pixel 10 Pro", "Google", "Phone app (Wi-Fi)"
        self.w.busy = True
        self.w._conn_step("connecting")                 # the old "Connecting … wait" that stayed
        self.w._on_backup_conn(None)
        self.assertIn("Connection lost", self.w.phone_status.head.text())
        self.w._on_backup_conn(src)
        self.assertIsNone(self.w._step_t0)
        self.assertIs(self.w.source, src)
        self.w.busy = False


class EstimateTest(unittest.TestCase):
    def test_no_time_left_in_the_first_seconds(self):
        from phonebackup import ui
        seen = []
        old = ui._handler
        ui._handler = mock.MagicMock()
        ui._handler.progress = lambda d: seen.append(d["eta"])
        try:
            p = ui.Progress(10, 10_000_000)
            p.update(add_bytes=10_000, force=True)
            self.assertIsNone(seen[-1])
            p.start -= 30
            p.update(add_bytes=5_000_000, force=True)
            self.assertIsNotNone(seen[-1])
        finally:
            ui._handler = old

    def test_remembered_speed_is_averaged(self):
        from phonebackup import connspeed
        cfg = {}
        self.assertTrue(connspeed.remember_backup(cfg, "adb_usb", 1_000_000_000, 100))     # 10 MB/s
        self.assertEqual(cfg["backup_speed"]["adb_usb"], 10.0)
        connspeed.remember_backup(cfg, "adb_usb", 2_000_000_000, 100)                       # 20 MB/s
        self.assertEqual(cfg["backup_speed"]["adb_usb"], 16.0)
        self.assertEqual(connspeed.backup_mbs(cfg, "adb_usb"), 16.0)
        self.assertNotIn("speed_seen", cfg)

    def test_unmeasured_estimate_includes_the_checks(self):
        from phonebackup import connspeed
        cfg = {"speed_seen": {"app_wifi": 15.5}}
        self.assertEqual(connspeed.backup_mbs(cfg, "app_wifi"), 10.0)


if __name__ == "__main__":
    unittest.main()

import tests  # noqa: F401 - isolates settings/data folders before anything else
import os
import types
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication
    from phonebackup import gui_precheck
    HAVE_QT = True
except ImportError:              # GitHub's test machines run without PySide6
    HAVE_QT = False


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class PrecheckDialogTest(unittest.TestCase):
    """User 2026-12-20: "Prüfung fertig in 0 s" – once the check is done, no progress line and no
    bar; they show only while the check runs."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _dialog(self):
        with mock.patch.object(gui_precheck.PrecheckDialog, "_work", lambda self, *a, **k: None):
            dlg = gui_precheck.PrecheckDialog(None, None, [], [], "x", {})
        dlg.thread.join(timeout=5)
        dlg.show()
        return dlg

    def test_running_check_shows_progress(self):
        dlg = self._dialog()
        self.assertTrue(dlg.status.isVisible())
        self.assertTrue(dlg.bar.isVisible())
        dlg.close()

    def test_finished_check_hides_progress(self):
        dlg = self._dialog()
        res = types.SimpleNamespace(complete=True, seconds=0.0, new=3, from_drive=0, maybe_there=0)
        with mock.patch.object(gui_precheck, "describe", lambda *a: "3 new photos/videos"):
            dlg._on_done(res, 30.0, "adb_usb")
        self.assertFalse(dlg.status.isVisible())
        self.assertFalse(dlg.bar.isVisible())
        self.assertTrue(dlg.result.isVisible())
        self.assertTrue(dlg.start_btn.isVisible())
        dlg.close()

    def test_nothing_new_offers_no_start(self):
        """Everything already backed up: no Start button, only Close (user 2026-12-24)."""
        dlg = self._dialog()
        res = types.SimpleNamespace(complete=True, seconds=0.0, new=0, from_drive=0, maybe_there=0)
        with mock.patch.object(gui_precheck, "describe", lambda *a: "everything backed up"):
            dlg._on_done(res, 30.0, "adb_usb")
        self.assertFalse(dlg.start_btn.isVisible())
        self.assertTrue(dlg.cancel_btn.isVisible())
        self.assertEqual(dlg.cancel_btn.text(), "Close")
        dlg.close()

    def test_failed_check_keeps_message_hides_bar(self):
        dlg = self._dialog()
        dlg._on_failed("boom")
        self.assertTrue(dlg.status.isVisible())
        self.assertIn("boom", dlg.status.text())
        self.assertFalse(dlg.bar.isVisible())
        dlg.close()


if __name__ == "__main__":
    unittest.main()

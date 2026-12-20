"""User 2026-12-20: a stopped backup is offered to be continued; "New backup…" starts with an
empty owner field."""
import tests  # noqa: F401 - isolates settings/data folders before anything else
import os
import tempfile
import types
import unittest
from unittest import mock

try:
    import PySide6  # noqa: F401
    HAVE_QT = True
except ImportError:
    HAVE_QT = False


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class ResumeOfferTest(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from phonebackup import gui
        self.gui = gui
        self.app = QApplication.instance() or QApplication([])
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for p in (mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d.name, "APPDATA": d.name}),
                  mock.patch.object(gui.MainWindow, "_adb_poller", lambda self: None),
                  mock.patch.object(gui.MainWindow, "_offer_adb_download", lambda self: None),
                  mock.patch.object(gui, "find_adb", lambda cfg: None),
                  mock.patch.object(gui.config, "save", lambda cfg: None)):
            p.start()
            self.addCleanup(p.stop)
        self.w = gui.MainWindow()
        self.addCleanup(self._close)

    def _close(self):
        self.w._stop.set()
        self.w.close()

    def _answer(self, text):
        """Patch QMessageBox.exec: click the button with this text."""
        from PySide6.QtWidgets import QMessageBox

        def exec_(box):
            for b in box.buttons():
                if b.text() == text:
                    b.click()
                    return 0
            raise AssertionError(f"no button {text!r} in {[b.text() for b in box.buttons()]}")
        return mock.patch.object(QMessageBox, "exec", exec_)

    def _stopped(self, status="ABORTED (phone disconnected)"):
        w = self.w
        w.cfg["phones"] = {"Pixel 10 Pro - Karen": {"phone": "Pixel 10 Pro", "owner": "Karen"}}
        return w._remember_resume(status, "Pixel 10 Pro", "Karen", ["DCIM/Camera"], ["DCIM/Camera"],
                                  {"files": 74, "total_files": 220})

    def test_stopped_backup_is_remembered_and_forgotten_when_finished(self):
        self.assertTrue(self._stopped())
        r = self.w.cfg["resume_backup"]
        self.assertEqual((r["key"], r["done"], r["total"], r["folders_once"]), ("Pixel 10 Pro - Karen", 74, 220, None))
        self.assertTrue(self._stopped("CANCELLED by user"))
        self.assertFalse(self.w._remember_resume("COMPLETED", "Pixel 10 Pro", "Karen", [], [], None))
        self.assertNotIn("resume_backup", self.w.cfg)

    def test_offer_when_the_phone_is_connected(self):
        self._stopped()
        w = self.w
        w.source = types.SimpleNamespace(device_name="Pixel 10 Pro")
        with mock.patch.object(w, "_update_latest") as upd, self._answer("Continue backup"):
            w._offer_resume()
            w._offer_resume()                          # asked once only
        upd.assert_called_once_with("Pixel 10 Pro - Karen", folders_once=None)

    def test_continue_is_the_yes_no_second_start_window(self):
        # user 2026-12-20: "Continue backup" was clicked, then "Start backup?" asked again
        self._stopped("CANCELLED by user")
        w = self.w
        w.source = types.SimpleNamespace(device_name="Pixel 10 Pro")
        seen = []
        with mock.patch.object(w, "_update_latest", lambda *a, **k: seen.append(w._one_click)):
            w._continue_backup()
        self.assertEqual(seen, [True])                 # the start runs as a one-click start …
        self.assertFalse(w._one_click)                 # … and the flag does not stay for a later start

    def test_other_phone_not_asked_and_do_not_continue_forgets(self):
        self._stopped()
        w = self.w
        w.source = types.SimpleNamespace(device_name="Galaxy A55")
        with mock.patch.object(self.gui.QMessageBox, "exec", side_effect=AssertionError):
            w._offer_resume()
        w.source = types.SimpleNamespace(device_name="Pixel 10 Pro")
        with self._answer("Do not continue"):
            w._offer_resume()
        self.assertNotIn("resume_backup", w.cfg)

    def test_continue_without_phone_waits_for_it(self):
        self._stopped()
        w = self.w
        w.source = None
        with mock.patch.object(w, "_update_latest") as upd:
            w._continue_backup()
            upd.assert_not_called()
            w.source = types.SimpleNamespace(device_name="Pixel 10 Pro")
            w._offer_resume()                          # connected: continues without asking again
        upd.assert_called_once()

    def test_new_backup_starts_with_empty_owner(self):
        w = self.w
        w.owner_edit.setText("Karen")
        w._open_backup_page(True)
        self.assertEqual(w.owner_edit.text(), "")


if __name__ == "__main__":
    unittest.main()

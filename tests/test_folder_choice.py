"""Folder choice (user 2026-12-24, Windows): folders chosen before the phone name and owner are
filled in must not be replaced by "DCIM/Camera" when the phone connects; ticking DCIM ticks its
sub-folders."""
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
class FolderChoiceTest(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name, "APPDATA": self.tmp.name})
        self.env.start()
        from PySide6.QtWidgets import QApplication
        from phonebackup import gui
        self.gui = gui
        QApplication.instance() or QApplication([])
        self.p1 = mock.patch.object(gui, "find_adb", lambda cfg: None)
        self.p2 = mock.patch.object(gui.MainWindow, "_adb_poller", lambda self: None)
        self.p1.start()
        self.p2.start()
        self.w = gui.MainWindow()

    def tearDown(self):
        self.w._stop.set()
        self.w.close()
        self.p2.stop()
        self.p1.stop()
        self.env.stop()
        self.tmp.cleanup()

    def test_choice_before_the_phone_is_named_stays(self):
        w = self.w
        w.owner_edit.setText("")
        w.phone_edit.setText("")
        chosen = ["DCIM/Camera", "Pictures/Screenshots", "Movies"]
        w._set_folders(chosen)
        w.owner_edit.setText("Karen")
        w.phone_edit.setText("Pixel 10 Pro")          # the phone connected and named itself
        w._load_profile()
        self.assertEqual(w.cfg["source_folders"], chosen)
        self.assertEqual(self.gui.backuplist.profile(w.cfg, w._profile_key())["folders"], chosen)

    def test_known_backup_still_loads_its_own_list(self):
        w = self.w
        self.gui.backuplist.save_profile(w.cfg, "Pixel 10 Pro - Karen", folders=["DCIM/Camera", "Movies"])
        w.owner_edit.setText("Karen")
        w.phone_edit.setText("Pixel 10 Pro")
        w._load_profile()
        self.assertEqual(w.cfg["source_folders"], ["DCIM/Camera", "Movies"])

    def test_ticking_dcim_ticks_its_subfolders(self):
        from PySide6.QtCore import Qt
        d = self.gui.FolderDialog(self.w, ["DCIM", "DCIM/Camera", "DCIM/Screenshots", "Movies"], [], True)
        item = next(d.list.item(i) for i in range(d.list.count()) if d.list.item(i).text() == "DCIM")
        item.setCheckState(Qt.Checked)
        self.assertEqual(sorted(d.folders()), ["DCIM", "DCIM/Camera", "DCIM/Screenshots"])
        item.setCheckState(Qt.Unchecked)
        self.assertEqual(d.folders(), [])


if __name__ == "__main__":
    unittest.main()

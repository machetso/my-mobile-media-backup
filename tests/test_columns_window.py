"""List after 0.9.9.7 (2026-12-26): names first in the columns, the import's end window lists the
files of another phone in a box that scrolls, the "Photos of other phones…" button is there.
No real phone, network or settings."""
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
class ColumnsWindowTest(unittest.TestCase):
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
        self.w.close()
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.tmp.cleanup()

    def _tree(self, width):
        from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem
        from phonebackup.gui_columns import fit_columns
        t = QTreeWidget()
        t.setHeaderLabels(["Backup", "Last backup", "Size"])
        t.addTopLevelItem(QTreeWidgetItem(["Karen / A rather long phone name for the test – Pixel 10 Pro",
                                           "2026-12-26 10:00", "123.4 GB"]))
        fit_columns(t, (0,))
        t.resize(width, 200)
        t.show()
        for _ in range(3):
            self.app.processEvents()
        return t

    def test_whole_name_when_there_is_room(self):
        t = self._tree(900)
        h = t.header()
        self.assertGreaterEqual(h.sectionSize(0), t.sizeHintForColumn(0))
        self.assertLessEqual(sum(h.sectionSize(c) for c in range(3)), t.viewport().width())
        t.close()

    def test_name_keeps_more_than_the_others_when_narrow(self):
        t = self._tree(330)
        h = t.header()
        self.assertGreater(h.sectionSize(0), h.sectionSize(1))
        self.assertGreater(h.sectionSize(0), h.sectionSize(2))
        t.close()

    def test_left_out_files_scroll_in_the_end_window(self):
        from PySide6.QtWidgets import QMessageBox
        seen = {}

        def fake_exec(box):
            seen["text"], seen["details"] = box.text(), box.detailedText()
            return 0
        left = [(f"/old/DCIM/Camera/friend{i}.jpg", "SM-G930F") for i in range(300)]
        with mock.patch.object(QMessageBox, "exec", fake_exec):
            self.w._finished("COMPLETED", [], "EVERYTHING COPIED CORRECTLY", "Import", left_out=left)
        self.assertIn("300", seen["text"])
        self.assertEqual(len(seen["details"].splitlines()), 300)
        self.assertIn("friend0.jpg  –  SM-G930F", seen["details"])

    def test_other_phones_button(self):
        from PySide6.QtWidgets import QPushButton
        texts = {b.text() for b in self.w.findChildren(QPushButton)}
        self.assertIn("Photos of other phones…", texts)

    def test_other_phones_dialog_lists_the_models(self):
        from PySide6.QtWidgets import QDialog, QTreeWidget
        from phonebackup import phonemodel
        scan = phonemodel.Scan("/m/MMM_Backup/Karen/Pixel 7", phonemodel.Judge({"pixel 7"}, "Pixel 7"),
                               {"SM-G930F": [("2017/17.05/friend.jpg", 2000)]}, checked=5, unknown=1)
        seen = {}

        def fake_exec(dlg):
            tree = dlg.findChild(QTreeWidget)
            seen["rows"] = [tree.topLevelItem(i).text(0) for i in range(tree.topLevelItemCount())]
            seen["target"] = tree.topLevelItem(0).text(2)
            return 0
        b = {"phone": "Pixel 7", "owner": "Karen"}
        with mock.patch.object(QDialog, "exec", fake_exec):
            self.w._other_phones_found(b, "Photos of other phones", {scan.set_dir: scan})
        self.assertEqual(seen["rows"], ["SM-G930F"])
        self.assertEqual(seen["target"], "Karen / SM-G930F")


if __name__ == "__main__":
    unittest.main()

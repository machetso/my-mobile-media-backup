"""The window must open (catches a missing method or a broken page before a user does)."""
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import PySide6  # noqa: F401
    HAVE_QT = True
except ImportError:
    HAVE_QT = False


def setUpModule():
    # the window's background phone search (adb, mDNS, Bluetooth) must not run in tests: it would
    # outlive the closed test window (crash at exit) and could talk to a real phone
    if HAVE_QT:
        from phonebackup import gui
        p = mock.patch.object(gui.MainWindow, "_adb_poller", lambda self: None)
        p.start()
        unittest.addModuleCleanup(p.stop)


class GuiSmokeTest(unittest.TestCase):
    def test_every_used_method_exists(self):
        pkg = Path(__file__).resolve().parent.parent / "phonebackup"
        s = "\n".join((pkg / f).read_text(encoding="utf-8") for f in ("gui.py", "gui_backups.py"))
        defs = set(re.findall(r"^\s+def (\w+)", s, re.M)) | set(re.findall(r"self\.(\w+)\s*=", s))
        missing = sorted(u for u in set(re.findall(r"self\.(_\w+)\b", s)) if u not in defs)
        self.assertEqual(missing, [])

    def test_no_dialog_code_on_the_instance(self):
        """dlg.exec() == dlg.Accepted crashes in PySide6 (UI test 2026-11-23): QDialog.Accepted only."""
        pkg = Path(__file__).resolve().parent.parent / "phonebackup"
        bad = [f"{f.name}:{n}" for f in sorted(pkg.glob("*.py"))
               for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1)
               if re.search(r"==\s*(?!QDialog\b|QMessageBox\b)\w+\.(Accepted|Rejected)\b", line)]
        self.assertEqual(bad, [])

    def test_every_message_box_can_be_closed(self):
        """User 2026-12-14: the window after "Update backup" could not be closed – a box with own
        buttons and OK has no button for the window's X / Esc unless one is set."""
        pkg = Path(__file__).resolve().parent.parent / "phonebackup"
        bad = []
        for f in sorted(pkg.glob("*.py")):
            lines = f.read_text(encoding="utf-8").split("\n")
            for i, line in enumerate(lines):
                m = re.search(r"(\w+) = QMessageBox\(", line)
                if not m:
                    continue
                v, block = m.group(1), []
                for j in range(i, min(i + 60, len(lines))):
                    block.append(lines[j])
                    if re.search(rf"\b{v}\.exec\(\)", lines[j]):
                        break
                b = "\n".join(block)
                if len(re.findall(rf"{v}\.addButton\(", b)) > 1 and not re.search(
                        r"Cancel|Close|QMessageBox\.No\b|RejectRole|NoRole|setEscapeButton", b):
                    bad.append(f"{f.name}:{i + 1}")
        self.assertEqual(bad, [])

    @unittest.skipUnless(HAVE_QT, "PySide6 not installed")
    def test_window_opens(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d,
                                                                             "APPDATA": d}):
            from PySide6.QtWidgets import QApplication
            from phonebackup import gui
            app = QApplication.instance() or QApplication([])
            with mock.patch.object(gui, "find_adb", lambda cfg: None):
                w = gui.MainWindow()
                try:
                    for page in (w.backup_page, w.more_page, w.settings_page, w.home_page):
                        w.pages.setCurrentWidget(page)
                        app.processEvents()
                    self.assertIs(w.pages.currentWidget(), w.home_page)
                finally:
                    w._stop.set()
                    w.close()


    @unittest.skipUnless(HAVE_QT, "PySide6 not installed")
    def test_finished_line_shows_only_the_files(self):
        """User 2026-12-14: after a job only "Finished" and the number of files – no "0 to go",
        no "about 0 s left", no lines of the files any more."""
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d,
                                                                             "APPDATA": d}):
            from PySide6.QtWidgets import QApplication
            from phonebackup import gui
            QApplication.instance() or QApplication([])
            with mock.patch.object(gui, "find_adb", lambda cfg: None):
                w = gui.MainWindow()
                try:
                    w._set_busy(True)
                    w._on_progress({"total_bytes": 0, "bytes": 0, "files": 2, "total_files": 2, "speed": 0,
                                    "eta": 0, "lines": ["Vol.2 – moving: 100 % (1 of 1) – a.mp4"]})
                    self.assertIn("to go", w.progress_label.text())
                    w._set_busy(False)
                    text = w.progress_label.text()
                    self.assertIn("Finished", text)
                    self.assertIn("2 files", text)
                    for gone in ("to go", "left", "a.mp4", "%"):
                        self.assertNotIn(gone, text)
                finally:
                    w._stop.set()
                    w.close()

    @unittest.skipUnless(HAVE_QT, "PySide6 not installed")
    def test_cable_pairing_code_window(self):
        """User 2026-12-14: the code was only shown on the phone – the computer shows it in a window."""
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d,
                                                                             "APPDATA": d}):
            from PySide6.QtWidgets import QApplication, QLabel
            from phonebackup import gui
            app = QApplication.instance() or QApplication([])
            with mock.patch.object(gui, "find_adb", lambda cfg: None):
                w = gui.MainWindow()
                try:
                    w.bridge.pair_code.emit("123456")
                    app.processEvents()
                    dlg = w._pair_code_dlg
                    self.assertTrue(dlg.isVisible())
                    self.assertIn("123 456", [lab.text() for lab in dlg.findChildren(QLabel)])
                    w.bridge.pair_code.emit("")            # pairing over: the window closes
                    app.processEvents()
                    self.assertIsNone(w._pair_code_dlg)
                    self.assertFalse(dlg.isVisible())
                finally:
                    w._stop.set()
                    w.close()

    @unittest.skipUnless(HAVE_QT, "PySide6 not installed")
    def test_start_screen_menu(self):
        """Start screen menu (user request 2026-11-07): language list, manual, program settings."""
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d, "APPDATA": d,
                                                                             "PHONEBACKUP_LANG": ""}):
            from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
            from phonebackup import gui, i18n
            app = QApplication.instance() or QApplication([])
            with mock.patch.object(gui, "find_adb", lambda cfg: None), \
                    mock.patch.object(gui.MainWindow, "_offer_adb_download", lambda self: None), \
                    mock.patch.object(gui.config, "save", lambda cfg: None), \
                    mock.patch.object(QMessageBox, "exec", lambda box: 0), \
                    mock.patch.object(QDialog, "exec", lambda dlg: 0):
                w = gui.MainWindow()
                try:
                    codes = [a.data() for a in w._lang_actions.actions()]
                    self.assertEqual(codes, [i18n.SYSTEM] + [l.code for l in i18n.languages()])
                    self.assertIn("de", codes)
                    w._menu_language("de")
                    self.assertEqual(i18n.stored_choice(w.cfg), "de")
                    self.assertEqual(w.lang_combo.currentData(), "de")
                    self.assertEqual([a.data() for a in w._lang_actions.actions() if a.isChecked()], ["de"])
                    self.assertIn("# My Mobile Media Backup", gui.manual_text("de"))
                    w._show_manual()
                    w._connect_phone_dialog()
                    w._choose_connection()         # opens at once (no waiting for the check)
                    w._open_manage_backups()
                    w._open_program_settings()
                    self.assertIs(w.pages.currentWidget(), w.settings_page)
                    # "Secure backups" is a menu point of its own (user request 2026-11-23)
                    self.assertEqual([w.tabs.tabText(i) for i in range(w.tabs.count())], ["Backups", "Restore"])
                    w._open_secure_backups()
                    self.assertIs(w.pages.currentWidget(), w.secure_page)
                finally:
                    i18n.use("en")
                    w._stop.set()
                    w.close()

    @unittest.skipUnless(HAVE_QT, "PySide6 not installed")
    def test_update_hint_and_drive_hotspot_message(self):
        """New version → a message with the download page; Google Drive + Direct Wi-Fi → the
        explanation instead of a network error (no real network, no real settings)."""
        import time
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d,
                                                                             "APPDATA": d}):
            from PySide6.QtWidgets import QApplication, QMessageBox
            from phonebackup import gui, updatecheck, wireless
            app = QApplication.instance() or QApplication([])
            shown = []

            def fake_exec(box):
                shown.append((box.windowTitle(), box.text()))
                return 0
            url = f"https://github.com/{updatecheck.REPO}/releases/tag/v99.0"
            with mock.patch.object(gui.MainWindow, "_offer_adb_download", lambda self: None), \
                    mock.patch.object(QMessageBox, "exec", fake_exec), \
                    mock.patch.object(wireless, "hotspot_active", lambda: False), \
                    mock.patch.object(updatecheck, "check", lambda cfg: ("99.0", url)):
                w = gui.MainWindow()
                w._check_for_update()
                for _ in range(100):
                    app.processEvents()
                    if shown:
                        break
                    time.sleep(0.02)
                self.assertEqual(shown[0][0], "New version available")
                self.assertIn("99.0", shown[0][1])
                shown.clear()
                with mock.patch.object(wireless, "hotspot_active", lambda: True):
                    self.assertTrue(w._gdrive_blocked_by_hotspot())
                self.assertEqual(shown[0][0], "Google Drive needs the internet")
                self.assertFalse(w._gdrive_blocked_by_hotspot())
                w.close()


if __name__ == "__main__":
    unittest.main()


class FolderSplitTest(unittest.TestCase):
    @unittest.skipUnless(HAVE_QT, "PySide6 not installed")
    def test_safety_copy_to_two_targets(self):
        """User 2026-12-14: secure to two places at once – a third tick is refused."""
        import hashlib
        import time
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d,
                                                                             "APPDATA": d}):
            from PySide6.QtCore import Qt
            from PySide6.QtWidgets import QApplication
            from phonebackup import gui
            from phonebackup.export import Catalog
            from phonebackup.index import BackupIndex
            src = Path(d) / "drive" / "Karen" / "Pixel 10 Pro"
            idx = BackupIndex(src)
            data = b"photo" * 100
            (src / "2026/26.12").mkdir(parents=True)
            (src / "2026/26.12/PXL_1.jpg").write_bytes(data)
            idx.add("/DCIM/Camera/PXL_1.jpg", len(data), 0, hashlib.sha256(data).hexdigest(),
                    "2026/26.12/PXL_1.jpg", "photo", None, "filename")
            idx.commit()
            idx.close()
            targets = [str(Path(d) / n) for n in ("second", "third", "fourth")]
            for t in targets:
                os.makedirs(t)
            app = QApplication.instance() or QApplication([])
            done = []
            with mock.patch.object(gui, "find_adb", lambda cfg: None), \
                    mock.patch.object(gui, "ask_layout", lambda *a: True), \
                    mock.patch.object(gui, "same_volume", lambda a, b: False), \
                    mock.patch.object(gui.QMessageBox, "information") as info:
                w = gui.MainWindow()
                try:
                    w.cfg["export_targets"] = targets
                    w.cfg["selected_export_target"] = targets[:2]
                    w.export_targets.rebuild()
                    third = w.export_targets.tree.topLevelItem(2)
                    third.setCheckState(0, Qt.Checked)                  # a third one: refused
                    self.assertEqual(third.checkState(0), Qt.Unchecked)
                    self.assertEqual(info.call_count, 1)
                    self.assertEqual(w.cfg["selected_export_target"], targets[:2])
                    w._fill_export_sources = lambda: None
                    w.export_src.clear()
                    w.export_src.addItem("Karen / Pixel 10 Pro", str(src))
                    w._finished = lambda *a, **k: done.append((a, k))
                    w._cleanup_exports = lambda *a, **k: None
                    w._start_export()
                    end = time.monotonic() + 30
                    while not done and time.monotonic() < end:
                        app.processEvents()
                        time.sleep(0.02)
                    self.assertTrue(done)
                    (status, _paths, verdict, _what), kw = done[0]
                    self.assertEqual(status, "COMPLETED")
                    self.assertTrue(kw.get("good"))
                    self.assertIn(targets[0], verdict)
                    self.assertIn(targets[1], verdict)
                    for t in targets[:2]:
                        cat = Catalog(Path(t) / "Karen" / "Pixel 10 Pro")
                        self.assertEqual([r.status for r in cat.runs()], ["COMPLETED"])
                        cat.close()
                    self.assertFalse((Path(targets[2]) / "Karen").exists())
                finally:
                    w._stop.set()
                    w.close()

    def test_folders_of_another_phone_are_dropped(self):
        if not HAVE_QT:
            self.skipTest("PySide6 not installed")
        from phonebackup.gui import _split_by_phone
        samsung = ["DCIM/Camera", "DCIM/Lila", "Pictures/Screenshots"]
        chosen = ["DCIM/Camera", "DCIM/Camera/Trip", "Movies/Der Maulwurf", "Pictures/PokemonGO",
                  "DCIM/Lila"]
        keep, drop = _split_by_phone(chosen, samsung)
        self.assertEqual(keep, ["DCIM/Camera", "DCIM/Camera/Trip", "DCIM/Lila"])
        self.assertEqual(drop, ["Movies/Der Maulwurf", "Pictures/PokemonGO"])
        # only DCIM was read from the phone: folders outside it are not judged
        keep, drop = _split_by_phone(chosen, ["DCIM/Camera"], roots=["DCIM"])
        self.assertEqual(keep, ["DCIM/Camera", "DCIM/Camera/Trip", "Movies/Der Maulwurf",
                                "Pictures/PokemonGO"])
        self.assertEqual(drop, ["DCIM/Lila"])

    def test_phone_folders_only_dcim(self):
        if not HAVE_QT:
            self.skipTest("PySide6 not installed")
        from phonebackup.gui import phone_folders

        class Fake:
            asked = []

            def folder_exists(self, rel):
                return True

            def list_subfolders(self, rel):
                self.asked.append(rel)
                return [rel + "/Sub"]
        src = Fake()
        self.assertEqual(phone_folders(src, ["DCIM"]), ["DCIM", "DCIM/Sub"])
        self.assertEqual(src.asked, ["DCIM"])

    def test_install_dialog_one_button_per_line(self):
        """User 2026-12-20: the German buttons overlapped – each has its own line now."""
        if not HAVE_QT:
            self.skipTest("PySide6 not installed")
        from PySide6.QtWidgets import QApplication, QPushButton
        from phonebackup.gui import InstallAskDialog
        QApplication.instance() or QApplication([])
        choices = [("yes", "Install"), ("auto", "x" * 80), ("no", "No"), ("never", "Never")]
        dlg = InstallAskDialog(None, "T", "text", "details", choices, "no")
        dlg.show()
        QApplication.processEvents()
        btns = dlg.findChildren(QPushButton)
        self.assertEqual(len({b.geometry().y() for b in btns}), 4)
        dlg.reject()
        self.assertEqual(dlg.choice, "no")
        dlg.close()

    def test_folder_dialog_opens_before_folders_are_read(self):
        if not HAVE_QT:
            self.skipTest("PySide6 not installed")
        from PySide6.QtWidgets import QApplication
        from phonebackup.gui import FolderDialog
        QApplication.instance() or QApplication([])
        dlg = FolderDialog(None, [], ["DCIM/Camera"], True, loading=True)
        self.assertFalse(dlg.status.isHidden())
        seen = []
        dlg.on_loaded = lambda d, c: seen.append(c)
        dlg.loaded.emit(["DCIM/Camera", "DCIM/Screenshots"], None)
        self.assertTrue(dlg.status.isHidden())
        self.assertEqual(dlg.folders(), ["DCIM/Camera"])          # new ones come unticked
        self.assertEqual(dlg.list.count(), 2)
        self.assertEqual(seen, [["DCIM/Camera", "DCIM/Screenshots"]])
        dlg.close()

"""Sub-folders of DCIM sorted or kept (own check box), messenger folders, nested folders once
(user requests 2026-12-24)."""
import os
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from phonebackup import backuplist, messengers
from phonebackup.backup import perform_backup
from phonebackup.layout import in_dcim_subfolder, keep_structure_placement
from phonebackup.sources import FolderSource

CFG = {"fsync": False}
T = datetime(2026, 3, 5)


def sf(rel):
    return SimpleNamespace(rel=rel)


class DcimTest(unittest.TestCase):
    def test_in_dcim_subfolder(self):
        for rel in ("DCIM/Screenshots/a.png", "DCIM/Camera/Trip/a.jpg", "dcim/Snapseed/x.jpg"):
            self.assertTrue(in_dcim_subfolder(rel), rel)
        for rel in ("DCIM/Camera/a.jpg", "DCIM/100ANDRO/a.jpg", "DCIM/a.jpg", "Pictures/X/a.jpg"):
            self.assertFalse(in_dcim_subfolder(rel), rel)

    def test_dcim_sorted_by_default(self):
        p = keep_structure_placement(["DCIM", "Pictures/Screenshots"], others=True, dcim=False)
        self.assertEqual(p(sf("DCIM/Screenshots/a.png"), T, "photo").as_posix(), "2026/26.03")
        self.assertEqual(p(sf("DCIM/Camera/Trip/a.jpg"), T, "photo").as_posix(), "2026/26.03")
        self.assertEqual(p(sf("Pictures/Screenshots/b.png"), T, "photo").as_posix(), "Pictures/Screenshots")

    def test_dcim_kept(self):
        p = keep_structure_placement(["DCIM/Camera", "DCIM/Screenshots", "Movies"], others=False, dcim=True)
        self.assertEqual(p(sf("DCIM/Camera/a.jpg"), T, "photo").as_posix(), "2026/26.03")       # camera itself
        self.assertEqual(p(sf("DCIM/Camera/Trip/a.jpg"), T, "photo").as_posix(), "DCIM/Camera/Trip")
        self.assertEqual(p(sf("DCIM/Screenshots/a.png"), T, "photo").as_posix(), "DCIM/Screenshots")
        self.assertEqual(p(sf("Movies/x.mp4"), T, "video").as_posix(), "2026/26.03")            # others off

    def test_old_profiles_keep_their_behaviour(self):
        cfg = {"backup_profiles": {"a": {"keep_structure": True}, "b": {}}}
        self.assertTrue(backuplist.profile(cfg, "a")["dcim_keep"])
        self.assertFalse(backuplist.profile(cfg, "b")["dcim_keep"])


class MessengerTest(unittest.TestCase):
    def test_only_pictures_and_videos(self):
        for f in messengers.all_folders():
            low = f.lower()
            for bad in ("voice", "document", "sticker", "backup", "audio", "database", "wallpaper"):
                self.assertNotIn(bad, low, f)

    def test_found_on(self):
        class Src:
            def folder_exists(self, f):
                return f in ("Pictures/Signal", "Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images")
        self.assertEqual(sorted(messengers.found_on(Src())),
                         ["Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images", "Pictures/Signal"])
        self.assertEqual(messengers.app_of("Pictures/Signal"), "Signal")


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pbdcim_"))
        self.phone, self.dest = self.tmp / "phone", self.tmp / "hdd"
        self.dest.mkdir()
        mt = datetime(2025, 7, 1, 12).timestamp()
        for rel, data in (("DCIM/Camera/IMG_1.jpg", b"\xff\xd8camera" + os.urandom(500)),
                          ("DCIM/Camera/Trip/IMG_2.jpg", b"\xff\xd8trip" + os.urandom(500)),
                          ("Pictures/Telegram/t.jpg", b"\xff\xd8tg" + os.urandom(500))):
            p = self.phone / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            os.utime(p, (mt, mt))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def files(self):
        root = self.dest / "Sam" / "Pixel 10 Pro"
        return sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                      if p.is_file() and not p.relative_to(root).parts[0].startswith(".")
                      and p.suffix == ".jpg")

    def test_dcim_kept_and_nested_folders_once(self):
        src = FolderSource(self.phone, device_name="Pixel 10 Pro")
        status, _p, results, verdict = perform_backup(
            src, "Pixel 10 Pro", "Sam", ["DCIM/Camera", "Pictures", "Pictures/Telegram"], [str(self.dest)],
            CFG, interactive=False, dcim_keep=True)
        self.assertEqual(status, "COMPLETED", verdict)
        self.assertEqual(self.files(), ["2025/25.07/IMG_1.jpg", "2025/25.07/t.jpg", "DCIM/Camera/Trip/IMG_2.jpg"])
        self.assertEqual(len([r for r in results if r.newly_written]), 3)


if __name__ == "__main__":
    unittest.main()

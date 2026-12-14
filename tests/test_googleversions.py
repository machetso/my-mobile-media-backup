"""Versions downloaded by hand from Google added to a backup (googleversions.py) – temporary
folders only."""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
import tests  # noqa: E402,F401 - settings/data into a sandbox even when this file is loaded on its own (2026-12-14)

import os
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from phonebackup import googleversions as gv  # noqa: E402
from phonebackup.backup import perform_backup  # noqa: E402
from phonebackup.sources import FolderSource  # noqa: E402

CFG = {"fsync": False}


def mp4(extra=b""):
    ftyp = struct.pack(">I4s", 16, b"ftyp") + b"isom\0\0\0\0"
    data = os.urandom(5000) + extra
    return ftyp + struct.pack(">I4s", 8 + len(data), b"mdat") + data


class GoogleVersions(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gvtest_"))
        self.phone = self.tmp / "phone"
        cam = self.phone / "DCIM" / "Camera"
        cam.mkdir(parents=True)
        (cam / "PXL_20261201_100000123.VB-01.COVER.mp4").write_bytes(mp4())
        (cam / "PXL_20261018_100000111.mp4").write_bytes(mp4())
        self.drives = [self.tmp / "hdd1", self.tmp / "hdd2"]
        for d in self.drives:
            d.mkdir()
        perform_backup(FolderSource(self.phone, device_name="Pixel 10 Pro"), "Pixel 10 Pro", "Karen Test",
                       ["DCIM/Camera"], [str(d) for d in self.drives], CFG, interactive=False)
        self.sets = [d / "Karen Test" / "Pixel 10 Pro" for d in self.drives]
        self.dl = self.tmp / "Downloads"
        self.dl.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def download(self, name, data=None):
        p = self.dl / name
        p.write_bytes(data if data is not None else mp4(b"processed by Google"))
        return p

    def test_base_of(self):
        self.assertEqual(gv.base_of("PXL_20261201_100000123.VB-02.MAIN.mp4"), "PXL_20261201_100000123")
        self.assertEqual(gv.base_of("PXL_20261201_100000123 (1).mp4"), "PXL_20261201_100000123")
        self.assertEqual(gv.base_of("/x/IMG_0001.jpg"), "IMG_0001")
        self.assertEqual(gv.base_of("exported_123456789_PXL_20261201_100000123.VB-03.MAIN.mp4"),
                         "PXL_20261201_100000123")                       # a Google Photos download

    def test_match_and_add(self):
        main = self.download("PXL_20261201_100000123.VB-02.MAIN.mp4")
        exported = self.download("exported_123456789_PXL_20261201_100000123.VB-03.MAIN.mp4")
        other = self.download("PXL_20261018_100000111 (1).mp4")          # a version of a plain video
        stranger = self.download("PXL_20250101_000000000.mp4")            # no phone file
        note = self.download("readme.txt", b"hello")
        paths = gv.collect([self.dl])
        self.assertNotIn(str(note), paths)                                  # only photos/videos
        items = {Path(it.path).name: it for it in gv.match(paths, self.sets[0])}
        self.assertTrue(items[main.name].ok)
        self.assertTrue(items[exported.name].ok)
        self.assertTrue(items[other.name].ok)
        self.assertEqual(items[stranger.name].problem, "no phone file of this name in the backup")

        status, _paths, results, _v = gv.perform(list(items.values()), [str(s) for s in self.sets], CFG,
                                                 interactive=False)
        self.assertEqual(status, "COMPLETED")
        self.assertEqual(len(results), 3)
        for s in self.sets:
            folder = next(s.rglob("PXL_20261201_100000123.VB-01.COVER.mp4")).parent
            self.assertEqual(folder.name, "26.12")                            # the month folder (2026-12-14)
            self.assertEqual((folder / main.name).read_bytes(), main.read_bytes())
            # the part in front of the phone's name goes to the end
            self.assertEqual((folder / "PXL_20261201_100000123.VB-03.MAIN_exported_123456789.mp4").read_bytes(),
                             exported.read_bytes())
            self.assertFalse((folder / exported.name).exists())
            self.assertTrue((folder / "PXL_20261201_100000123.txt").is_file())  # the description
            plain = next(s.rglob("PXL_20261018_100000111.mp4"))
            self.assertTrue((plain.parent / other.name).is_file())             # next to its video
            self.assertEqual(list(s.rglob(stranger.name)), [])
        self.assertTrue(main.is_file() and stranger.is_file())                 # downloads untouched

        # a second time: shown as already there, nothing is copied twice
        items = gv.match(gv.collect([main]), self.sets[0])
        self.assertEqual(items[0].problem, "already in the backup (same name and size)")
        (self.dl / "again").mkdir()
        renamed = self.dl / "again" / "PXL_20261201_100000123.VB-02.MAIN (1).mp4"
        shutil.copy(main, renamed)
        items = gv.match([str(renamed)], self.sets[0])
        status, _p, results, _v = gv.perform(items, [str(s) for s in self.sets], CFG, interactive=False)
        self.assertEqual(status, "COMPLETED")
        for s in self.sets:
            self.assertEqual(len(list(s.rglob("PXL_20261201_100000123.VB-02.MAIN*"))), 1)

    def test_nothing_matches(self):
        items = gv.match([self.download("other.mp4")], self.sets[0])
        with self.assertRaises(ValueError):
            gv.perform(items, [str(s) for s in self.sets], CFG, interactive=False)


if __name__ == "__main__":
    unittest.main()


class Collect(unittest.TestCase):
    def test_subfolders(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "Takeout" / "Google Photos" / "2026").mkdir(parents=True)
            (root / "Takeout" / "Google Photos" / "2026" / "PXL_1.VB-02.MAIN.mp4").write_bytes(b"x")
            (root / "Takeout" / "Google Photos" / "2026" / "PXL_1.mp4.json").write_bytes(b"{}")
            (root / ".hidden").mkdir()
            (root / ".hidden" / "PXL_2.mp4").write_bytes(b"x")
            self.assertEqual([Path(p).name for p in gv.collect([root])], ["PXL_1.VB-02.MAIN.mp4"])

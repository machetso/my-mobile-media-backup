"""Import: files already in the backup are recognised before copying (quickmatch, 2026-12-26)."""

import tests  # noqa: F401  - the sandbox first
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from phonebackup import backup  # noqa: E402
from phonebackup.importer import CAMERA, perform_old_phone_import, perform_selection_import  # noqa: E402
from phonebackup.index import INTERNAL_DIR  # noqa: E402
from tests.test_phonemodel import T2017, jpeg  # noqa: E402

CFG = {"fsync": False}


class QuickMatch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pbquick_"))
        self.hdd = self.tmp / "hdd"
        self.hdd.mkdir()
        self.first = self.tmp / "first"
        self.photos = {f"PXL_{i}.jpg": jpeg("Google", "Pixel 7", payload=bytes([65 + i]) * 10) for i in range(5)}
        for name, data in self.photos.items():
            self.put(self.first / name, data)
        res = perform_old_phone_import([(str(self.first), ".", CAMERA)], "Pixel 7", "Karen", [self.hdd], CFG,
                                       interactive=False)
        self.assertEqual(res[0], "COMPLETED")
        self.parent = self.hdd / "Karen" / "Pixel 7"
        self.again = self.tmp / "copy of the old phone"           # the same photos under another path

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, p, data):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        os.utime(p, (T2017, T2017))

    def media(self):
        return sorted(p.name for p in self.parent.rglob("*") if p.is_file() and INTERNAL_DIR not in p.parts
                      and "Logs" not in p.parts)

    def run_import(self, quick=False):
        real = backup.stream_copy
        calls = []

        def counting(stream, temps, **kw):
            calls.append(temps)
            return real(stream, temps, **kw)
        with mock.patch.object(backup, "stream_copy", counting):
            res = perform_selection_import([(str(self.again), ".", CAMERA)], [str(self.parent)], CFG,
                                           interactive=False, quick=quick)
        self.assertEqual(res[0], "COMPLETED")
        return len(calls)

    def test_known_files_are_not_copied_only_the_new_one(self):
        for name, data in self.photos.items():
            self.put(self.again / name, data)
        self.put(self.again / "PXL_new.jpg", jpeg("Google", "Pixel 7", payload=b"new"))
        self.assertEqual(self.run_import(), 1)                     # only the new photo went to the drive
        self.assertEqual(self.media(), sorted(list(self.photos) + ["PXL_new.jpg"]))
        db = sqlite3.connect(str(self.parent / INTERNAL_DIR / "index.sqlite"))
        n = db.execute("SELECT COUNT(*) FROM files WHERE source_path LIKE ?",
                       (f"import:{self.again.resolve().as_posix()}%",)).fetchone()[0]
        db.close()
        self.assertEqual(n, 6)                                     # the next import knows them at once
        self.assertEqual(self.run_import(), 0)

    def test_renamed_copy_is_found_by_content(self):
        data = self.photos["PXL_1.jpg"]
        self.put(self.again / "IMG-20170520-WA0001.jpg", data)
        for quick in (False, True):
            self.assertEqual(self.run_import(quick=quick), 0)

    def test_same_name_and_size_other_content(self):
        other = bytearray(self.photos["PXL_2.jpg"])
        other[-10] ^= 0xFF                                         # same size, one byte differs
        self.put(self.again / "PXL_2.jpg", bytes(other))
        self.assertEqual(self.run_import(quick=True), 0)           # the quick check's risk: taken as known
        shutil.rmtree(self.again)
        self.again = self.tmp / "another copy"
        self.put(self.again / "PXL_2.jpg", bytes(other))
        self.assertEqual(self.run_import(), 1)                     # the full check copies it
        self.assertIn("PXL_2_1.jpg", self.media())


if __name__ == "__main__":
    unittest.main()

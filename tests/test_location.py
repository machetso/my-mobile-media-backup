"""Copies whose location Android blanked (location.py) – temporary folders only."""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
import tests  # noqa: E402,F401 - settings/data into a sandbox even when this file is loaded on its own (2026-12-14)

import hashlib
import os
import sqlite3
import struct
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

from phonebackup import location
from phonebackup.index import BackupIndex


def jpeg(lat_ref=b"N", lat=(52, 33, 18), extra=b""):
    """A tiny JPEG with an EXIF GPS block (big endian), like a Pixel photo."""
    e = ">"
    # TIFF: header(8) + IFD0 with 1 entry (GPS pointer) at 8
    ifd0_off = 8
    gps_off = ifd0_off + 2 + 12 + 4          # right after IFD0
    rat_off = gps_off + 2 + 2 * 12 + 4
    gps = struct.pack(e + "H", 2)
    gps += struct.pack(e + "HHI", 1, 2, 2) + (lat_ref + b"\0" + b"\0\0")
    gps += struct.pack(e + "HHII", 2, 5, 3, rat_off)
    gps += b"\0\0\0\0"
    rats = b"".join(struct.pack(e + "II", v, 1 if lat_ref != b"\0" else 0) for v in lat)  # blanked: all zero
    ifd0 = struct.pack(e + "H", 1) + struct.pack(e + "HHI", 0x8825, 4, 1) + struct.pack(e + "I", gps_off) + b"\0\0\0\0"
    tiff = b"MM\x00\x2a" + struct.pack(e + "I", ifd0_off) + ifd0 + gps + rats
    app1 = b"Exif\0\0" + tiff
    return (b"\xff\xd8" + b"\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1
            + b"\xff\xda\x00\x02" + b"image-data" * 50 + extra + b"\xff\xd9")


class LocationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, data):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_blanked_and_compare(self):
        good = self.write("a.jpg", jpeg())
        bad = self.write("b.jpg", jpeg(b"\0", (0, 0, 0)))
        self.assertFalse(location.blanked(good))
        self.assertTrue(location.blanked(bad))
        self.assertEqual(location.compare(good, bad), "a_more")
        self.assertEqual(location.compare(bad, good), "b_more")
        self.assertEqual(location.compare(good, good), "same")
        other = self.write("c.jpg", jpeg(b"S", (1, 2, 3)))     # another location: not the same photo
        self.assertEqual(location.compare(good, other), "other")
        edited = bytearray(jpeg(b"\0", (0, 0, 0)))
        edited[-20] ^= 0xFF                                    # image data changed too
        self.assertEqual(location.compare(good, self.write("d.jpg", bytes(edited))), "other")

    def test_mp4(self):
        def mp4(payload):
            child = struct.pack(">I", 8 + len(payload)) + payload
            udta = struct.pack(">I4s", 8 + len(child), b"udta") + child
            moov = struct.pack(">I4s", 8 + len(udta), b"moov") + udta
            return struct.pack(">I4s", 16, b"ftyp") + b"isom" * 2 + moov
        with_loc = self.write("v.mp4", mp4(b"\xa9xyz" + b"\0\x11\x15\xc7+52.5551+13.4166/"))
        without = self.write("w.mp4", mp4(b"\0" * 4 + b"\0" * 21))
        self.assertFalse(location.blanked(with_loc))
        self.assertTrue(location.blanked(without))
        self.assertEqual(location.compare(without, with_loc), "b_more")

    def make_set(self):
        set_dir = self.root / "Karen" / "Pixel"
        idx = BackupIndex(set_dir)
        x = self.write("Karen/Pixel/2026/26.08/P1.jpg", jpeg(b"\0", (0, 0, 0)))      # phone app copy
        t = self.write("Karen/Pixel/2026/26.08/P1_1.jpg", jpeg())                  # imported, with GPS
        sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()  # noqa: E731
        idx.add("DCIM/Camera/P1.jpg", x.stat().st_size, 1, sha(x), "2026/26.08/P1.jpg", "photo", None, "")
        idx.add("import:/old/P1.jpg", t.stat().st_size, 1, sha(t), "2026/26.08/P1_1.jpg", "photo", None, "")
        idx.commit()
        return set_dir, idx, x, t, sha(t)

    def rows(self, set_dir):
        db = sqlite3.connect(str(set_dir / ".phonebackup" / "index.sqlite"))
        try:
            return sorted(db.execute("SELECT source_path, rel_path, sha256 FROM files"))
        finally:
            db.close()

    def test_fix_pairs(self):
        set_dir, idx, x, t, good_sha = self.make_set()
        self.assertEqual(location.fix_pairs(set_dir, idx.db, threading.Event()), 1)
        idx.close()
        self.assertTrue(x.is_file())
        self.assertFalse(t.exists())
        self.assertFalse(location.blanked(x))                 # the one with location is "P1.jpg"
        self.assertEqual(self.rows(set_dir), [("DCIM/Camera/P1.jpg", "2026/26.08/P1.jpg", good_sha),
                                              ("import:/old/P1.jpg", "2026/26.08/P1.jpg", good_sha)])
        self.assertEqual([p.name for p in self.root.rglob("*.jpg")], ["P1.jpg"])   # no review folder

    def test_fix_pairs_with_pixel_names(self):
        """User data 2026-12-14: PXL_20260828_160000222 – the time part is NOT a "_1" ending."""
        set_dir = self.root / "S"
        idx = BackupIndex(set_dir)
        names = ["PXL_20260828_160000222", "PXL_20260828_170000111", "PXL_20260828_180102003"]
        for i, n in enumerate(names):
            with_loc, without = jpeg(), jpeg(b"\0", (0, 0, 0))
            first, second = (with_loc, without) if i % 2 else (without, with_loc)
            self.write(f"S/2026/26.08/{n}.jpg", first)
            self.write(f"S/2026/26.08/{n}_1.jpg", second)
        self.assertEqual(location.fix_pairs(set_dir, idx.db), 3)
        idx.close()
        left = sorted(p.name for p in (set_dir / "2026" / "26.08").iterdir())
        self.assertEqual(left, [n + ".jpg" for n in names])
        self.assertFalse(any(location.blanked(set_dir / "2026" / "26.08" / n) for n in left))

    def test_fix_pairs_keeps_both_when_copy_with_location_not_as_secured(self):
        set_dir, idx, x, t, _good = self.make_set()
        idx.db.execute("UPDATE files SET sha256 = 'other' WHERE rel_path = '2026/26.08/P1_1.jpg'")
        self.assertEqual(location.fix_pairs(set_dir, idx.db), 0)
        idx.close()
        self.assertTrue(x.is_file() and t.is_file())

    def test_fix_pairs_twin_without_location(self):
        set_dir = self.root / "S"
        idx = BackupIndex(set_dir)
        x = self.write("S/P2.jpg", jpeg())
        t = self.write("S/P2_1.jpg", jpeg(b"\0", (0, 0, 0)))
        self.assertEqual(location.fix_pairs(set_dir, idx.db), 1)
        idx.close()
        self.assertFalse(location.blanked(x))
        self.assertFalse(t.exists())

    def test_unrelated_pairs_stay(self):
        set_dir = self.root / "S"
        idx = BackupIndex(set_dir)
        self.write("S/P3.jpg", jpeg())
        self.write("S/P3_1.jpg", jpeg(b"S", (9, 9, 9)))      # really another photo
        self.assertEqual(location.fix_pairs(set_dir, idx.db), 0)
        idx.close()
        self.assertEqual(len(list((self.root / "S").glob("P3*"))), 2)


class BackupRun(unittest.TestCase):
    """A Wi-Fi backup by an old phone app (location blanked), then a cable backup (originals)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.phone = self.root / "phone"
        (self.phone / "DCIM" / "Camera").mkdir(parents=True)
        (self.phone / "DCIM" / "Camera" / "P5.jpg").write_bytes(jpeg(extra=os.urandom(3000)))
        self.drives = [self.root / "hdd1", self.root / "hdd2"]
        for d in self.drives:
            d.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def source(self, originals):
        from phonebackup.sources import FolderSource
        src = FolderSource(self.phone, device_name="Pixel 10 Pro")
        src.originals = originals
        if not originals:                       # what Android hands an app without "media location"
            real = src.open_stream

            def blanked_stream(sf):
                data = b"".join(real(sf))
                good, bad = jpeg(), jpeg(b"\0", (0, 0, 0))
                head = len(good) - 2 - 4 - 500       # EXIF part of the test JPEG
                yield bad[:head] + data[head:]
            src.open_stream = blanked_stream
            src.supports_phone_hash = False
        return src

    def run_backup(self, originals):
        from phonebackup.backup import perform_backup
        return perform_backup(self.source(originals), "Pixel 10 Pro", "David Test", ["DCIM/Camera"],
                              [str(d) for d in self.drives], {"fsync": False}, interactive=False)

    def test_hint_and_drive_in_the_status(self):
        """User 2026-12-14: say at the start that the "_1" check comes, and on which drive."""
        from phonebackup import backup as bk
        with mock.patch.object(bk.ui, "info") as info, mock.patch.object(bk.ui, "status") as status:
            self.run_backup(originals=True)                   # (one ui module: location's status too)
        said = " ".join(str(c.args[0]) for c in info.call_args_list)
        self.assertIn("Once only: after the phone's file list is read", said)
        self.assertIn("Destination 1 – ", said)
        self.assertTrue(any("Once only" in str(c.args[0]) for c in status.call_args_list))
        self.assertIn("saved twice (“_1”) on Destination 1 – ", said)       # the log names the drive too
        with mock.patch.object(bk.ui, "info") as info:              # done once: no hint any more
            self.run_backup(originals=True)
        self.assertNotIn("Once only", " ".join(str(c.args[0]) for c in info.call_args_list))

    def test_wifi_then_cable(self):
        status = self.run_backup(False)[0]
        self.assertEqual(status, "COMPLETED")
        sets = [d / "David Test" / "Pixel 10 Pro" for d in self.drives]
        copies = [next(s.rglob("P5.jpg")) for s in sets]
        self.assertTrue(all(location.blanked(c) for c in copies))
        self.assertTrue(all(location.load_state(s)["pending"] for s in sets))
        status = self.run_backup(True)[0]
        self.assertEqual(status, "COMPLETED")
        original = (self.phone / "DCIM" / "Camera" / "P5.jpg").read_bytes()
        for s, c in zip(sets, copies):
            self.assertEqual(c.read_bytes(), original)          # now with location, same name
            self.assertEqual([p.name for p in s.rglob("P5*")], ["P5.jpg"])   # no "_1"
            self.assertEqual(location.load_state(s)["pending"], [])
            self.assertTrue(location.load_state(s)["phone_checked"])
        self.assertEqual(list(self.root.rglob("Duplicates*")), [])        # no review folder
        # a further cable backup: nothing to do any more
        self.assertEqual(self.run_backup(True)[2], [])

    def test_failed_copy_keeps_the_copy_without_location(self):
        self.run_backup(False)
        sets = [d / "David Test" / "Pixel 10 Pro" for d in self.drives]
        before = [next(s.rglob("P5.jpg")).read_bytes() for s in sets]
        src = self.source(True)

        def broken(sf):
            yield b"half a file"
            raise OSError("cable pulled")
        src.open_stream = broken
        from phonebackup.backup import perform_backup
        perform_backup(src, "Pixel 10 Pro", "David Test", ["DCIM/Camera"], [str(d) for d in self.drives],
                       {"fsync": False}, interactive=False)
        for s, data in zip(sets, before):
            self.assertEqual(next(s.rglob("P5.jpg")).read_bytes(), data)   # the fallback is still there
            self.assertTrue(location.load_state(s)["pending"])           # tried again next time

    def test_import_with_location_replaces_instead_of_1(self):
        self.run_backup(False)
        old = self.root / "old backup"
        old.mkdir()
        (old / "P5.jpg").write_bytes((self.phone / "DCIM" / "Camera" / "P5.jpg").read_bytes())
        from phonebackup.backup import perform_backup
        from phonebackup.sources import FolderSource
        src = FolderSource(old, device_name="Pixel 10 Pro")
        status = perform_backup(src, "Pixel 10 Pro", "David Test", [""], [str(d) for d in self.drives],
                                {"fsync": False}, interactive=False, mode="import")[0]
        self.assertEqual(status, "COMPLETED")
        for d in self.drives:
            s = d / "David Test" / "Pixel 10 Pro"
            self.assertEqual([p.name for p in s.rglob("P5*")], ["P5.jpg"])
            self.assertFalse(location.blanked(next(s.rglob("P5.jpg"))))

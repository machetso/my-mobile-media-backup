"""Versions of one video (Video Boost): in the month folder with the other files, a text file next to
them, names put right (user decision 2026-12-14; the sub-folder per video of 2026-12-13 is put back).
Temporary folders only – never the real backups."""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
import tests  # noqa: E402,F401 - settings/data into a sandbox even when this file is loaded on its own

import shutil  # noqa: E402
import sqlite3  # noqa: E402
import struct  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

from phonebackup import reconcile, videoversions as vv  # noqa: E402
from phonebackup.index import BackupIndex  # noqa: E402

BASE = "PXL_20261201_100000123"
COVER = f"{BASE}.VB-01.COVER.mp4"
MAIN2 = f"{BASE}.VB-02.MAIN.mp4"
MAIN3 = f"{BASE}.VB-03.MAIN.mp4"
EXPORTED = f"exported_123456789_{BASE}.VB-03.MAIN.mp4"
MONTH = "2026/26.12"


def box(t, payload=b""):
    return struct.pack(">I4s", 8 + len(payload), t) + payload


def full(t, payload=b""):
    return box(t, b"\0\0\0\0" + payload)


def mp4():
    """A small MP4 with a header like the phone's: HEVC Main 10, HLG, 3840 × 2160, turned 90°, sound."""
    mvhd = full(b"mvhd", struct.pack(">IIII", 3_848_000_000, 3_848_000_000, 1000, 2000) + b"\0" * 80)
    tkhd = full(b"tkhd", b"\0" * 36 + struct.pack(">ii", 0, 65536) + b"\0" * 28)
    mdhd = full(b"mdhd", struct.pack(">IIII", 0, 0, 30, 60))      # 2 s
    hdlr_v = full(b"hdlr", b"\0" * 4 + b"vide" + b"\0" * 12)
    hvcc = box(b"hvcC", bytes([1, 2]) + b"\0" * 10 + bytes([153]) + b"\0" * 4 + bytes([2]) + b"\0" * 6)
    colr = box(b"colr", b"nclx" + struct.pack(">HHH", 9, 18, 9) + b"\0")
    entry = box(b"hvc1", b"\0" * 6 + b"\0\x01" + b"\0" * 16 + struct.pack(">HH", 3840, 2160) + b"\0" * 50
                + hvcc + colr)
    stsd = full(b"stsd", struct.pack(">I", 1) + entry)
    stsz = full(b"stsz", struct.pack(">II", 0, 60) + struct.pack(">I", 50_000) * 60)
    vtrak = box(b"trak", tkhd + box(b"mdia", mdhd + hdlr_v + box(b"minf", box(b"stbl", stsd + stsz))))
    hdlr_a = full(b"hdlr", b"\0" * 4 + b"soun" + b"\0" * 12)
    mp4a = box(b"mp4a", b"\0" * 6 + b"\0\x01" + b"\0" * 8 + struct.pack(">HHHH", 2, 16, 0, 0)
               + struct.pack(">I", 48000 << 16))
    atrak = box(b"trak", box(b"mdia", full(b"mdhd", struct.pack(">IIII", 0, 0, 48000, 96000)) + hdlr_a
                             + box(b"minf", box(b"stbl", full(b"stsd", struct.pack(">I", 1) + mp4a)))))
    return box(b"ftyp", b"isom\0\0\0\0") + box(b"moov", mvhd + vtrak + atrak) + box(b"mdat", b"x" * 100)


class Versions(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pbvideov_"))
        self.s = self.tmp / "MMMB_Vol.1" / "Karen" / "Pixel 10 Pro"
        BackupIndex(self.s).close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, rel, data=None):
        data = data if data is not None else mp4() + rel.encode()
        (self.s / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.s / rel).write_bytes(data)
        idx = BackupIndex(self.s)
        idx.add(f"/DCIM/Camera/{rel.rsplit('/', 1)[-1]}", len(data), 0, "0" * 64, rel, "video", None, "filename")
        idx.commit()
        idx.close()

    def rels(self):
        db = sqlite3.connect(str(self.s / ".phonebackup" / "index.sqlite"))
        try:
            return {r for (r,) in db.execute("SELECT rel_path FROM files")}
        finally:
            db.close()

    def files(self):
        return sorted(p.relative_to(self.s).as_posix() for p in self.s.rglob("*")
                      if p.is_file() and ".phonebackup" not in p.parts)

    def test_names(self):
        self.assertEqual(vv.video_base(MAIN2), BASE)
        self.assertEqual(vv.video_base(f"{BASE}.VB-02.MAIN_1.mp4"), BASE)
        self.assertEqual(vv.video_base(f"{BASE}.VB-03.MAIN_exported_123456789.mp4"), BASE)
        self.assertIsNone(vv.video_base("PXL_20261212_120000000.mp4"))
        # the part in front of the phone's name scheme goes to the end (user 2026-12-14)
        self.assertEqual(vv.standard_name(EXPORTED), f"{BASE}.VB-03.MAIN_exported_123456789.mp4")
        self.assertEqual(vv.standard_name("edited_PXL_20260101_120000123.jpg"),
                         "PXL_20260101_120000123_edited.jpg")
        for keep in (MAIN2, "IMG_20260508_211059.jpg", "Screenshot_20260508_211059.png",
                     "exported_1_PXL_20260101_120000123.txt", "holiday.mp4"):
            self.assertIsNone(vv.standard_name(keep), keep)
        self.assertTrue(vv.is_description(f"{MONTH}/{BASE}.txt"))
        self.assertTrue(vv.is_description(f"{MONTH}/{BASE}/{BASE}.txt"))       # the 2026-12-13 way
        self.assertFalse(vv.is_description(f"{MONTH}/notes.txt"))

    def test_basics_for_the_list(self):
        self.add(f"{MONTH}/{MAIN2}")
        # turned by 90° → played upright; HEVC Main 10, HLG
        self.assertEqual(vv.basics(self.s / MONTH / MAIN2), "2160 × 3840 · HEVC (H.265) · 10-bit · HDR (HLG)")
        (self.s / "photo.jpg").write_bytes(b"\xff\xd8 not a video")
        self.assertEqual(vv.basics(self.s / "photo.jpg"), "")
        self.assertEqual(vv.basics(self.s / "gone.mp4"), "")

    def test_versions_stay_in_the_month_folder_with_a_text_file(self):
        for n in (COVER, MAIN2, "PXL_20261212_120000000.mp4"):
            self.add(f"{MONTH}/{n}")
        groups = vv.plan(self.s)
        self.assertEqual([(g.base, g.folder, g.moves, g.describe) for g in groups], [(BASE, MONTH, [], True)])
        vv.apply(self.s, groups)
        self.assertEqual(self.files(), sorted([f"{MONTH}/{BASE}.txt", f"{MONTH}/{COVER}", f"{MONTH}/{MAIN2}",
                                        f"{MONTH}/PXL_20261212_120000000.mp4"]))
        text = (self.s / MONTH / f"{BASE}.txt").read_text(encoding="utf-8")
        for want in (COVER, MAIN2, "HEVC (H.265) (profile Main 10, level 5.1)", "10-bit", "HDR (HLG)",
                     "colours BT.2020", "Turned by 90° when played", "Sound: AAC, stereo, 48 kHz",
                     "Length: 0:02 min", "SHA-256: ", "Container: MP4", "UTC (from the file)"):
            self.assertIn(want, text)
        self.assertEqual(vv.plan(self.s), [])                     # nothing left to do

    def test_subfolders_go_back_with_the_text_file_and_undo(self):
        sub = f"{MONTH}/{BASE}"
        for n in (COVER, MAIN2):
            self.add(f"{sub}/{n}")
        (self.s / sub / f"{BASE}.txt").write_text("old text", encoding="utf-8")
        groups = vv.plan(self.s, rename=False)
        self.assertEqual(groups[0].old_text, f"{sub}/{BASE}.txt")
        moved, skipped, man = vv.apply(self.s, groups)
        self.assertEqual((moved, skipped), (2, []))
        self.assertEqual(self.files(), sorted([f"{MONTH}/{BASE}.txt", f"{MONTH}/{COVER}", f"{MONTH}/{MAIN2}"]))
        self.assertFalse((self.s / sub).exists())                 # the empty sub-folder is gone
        self.assertEqual(self.rels(), {f"{MONTH}/{COVER}", f"{MONTH}/{MAIN2}"})
        self.assertIn(MAIN2, (self.s / MONTH / f"{BASE}.txt").read_text(encoding="utf-8"))   # renewed
        self.assertEqual(vv.plan(self.s), [])
        back, sk = vv.undo(man)
        self.assertEqual(sk, [])
        self.assertEqual(self.files(), sorted([f"{sub}/{BASE}.txt", f"{sub}/{COVER}", f"{sub}/{MAIN2}"]))
        self.assertEqual(self.rels(), {f"{sub}/{COVER}", f"{sub}/{MAIN2}"})

    def test_downloaded_name_is_put_right(self):
        for n in (COVER, MAIN3, EXPORTED):
            self.add(f"{MONTH}/{n}")
        self.assertEqual(vv.plan(self.s, rename=False)[0].moves, [])
        vv.apply(self.s, vv.plan(self.s))
        new = f"{BASE}.VB-03.MAIN_exported_123456789.mp4"
        self.assertEqual(self.files(), sorted([f"{MONTH}/{BASE}.txt", f"{MONTH}/{COVER}", f"{MONTH}/{MAIN3}",
                                        f"{MONTH}/{new}"]))
        self.assertIn(f"{MONTH}/{new}", self.rels())
        text = (self.s / MONTH / f"{BASE}.txt").read_text(encoding="utf-8")
        self.assertIn(new, text)
        self.assertIn("downloaded from Google Photos", text)

    def test_new_version_renews_the_text_file(self):
        for n in (COVER, MAIN2):
            self.add(f"{MONTH}/{n}")
        vv.apply(self.s, vv.plan(self.s))
        self.add(f"{MONTH}/{MAIN3}")
        self.assertEqual(vv.tidy(self.s, only=[]), 0)
        self.assertEqual(vv.tidy(self.s, only=[f"{MONTH}/{MAIN3}"]), 0)       # nothing moves …
        text = (self.s / MONTH / f"{BASE}.txt").read_text(encoding="utf-8")
        self.assertIn(MAIN3, text)                                            # … the text is new
        self.assertIn("the newest", text)

    def test_tidy_only_touches_videos_of_this_backup(self):
        other = "PXL_20261212_100000000"
        for n in (COVER, MAIN2, f"{other}.VB-01.COVER.mp4", f"{other}.VB-02.MAIN.mp4"):
            self.add(f"{MONTH}/{n}")
        vv.tidy(self.s, only=[f"{MONTH}/{MAIN2}"])
        self.assertTrue((self.s / MONTH / f"{BASE}.txt").is_file())
        self.assertFalse((self.s / MONTH / f"{other}.txt").exists())

    def test_name_taken_is_kept_as_1(self):
        self.add(f"{MONTH}/{MAIN2}", b"other content")
        for n in (COVER, MAIN2):
            self.add(f"{MONTH}/{BASE}/{n}")
        vv.apply(self.s, vv.plan(self.s))
        self.assertEqual((self.s / MONTH / MAIN2).read_bytes(), b"other content")   # nothing overwritten
        self.assertTrue((self.s / MONTH / f"{BASE}.VB-02.MAIN_1.mp4").is_file())

    def test_secured_copy_and_gfs_are_never_touched(self):
        self.add(f"{MONTH}/{BASE}/{COVER}")
        self.add(f"{MONTH}/{BASE}/{MAIN2}")
        (self.s / ".phonebackup-export").mkdir()
        self.assertEqual(vv.plan(self.s), [])
        plain = self.tmp / "copy"
        (plain / MONTH).mkdir(parents=True)
        for n in (COVER, MAIN2):
            (plain / MONTH / n).write_bytes(b"x")
        self.assertEqual(vv.plan(plain), [])               # no list = not a direct backup

    def test_description_not_copied_between_drives(self):
        for n in (COVER, MAIN2):
            self.add(f"{MONTH}/{n}")
        vv.apply(self.s, vv.plan(self.s))
        files = reconcile.folder_files(self.s)
        self.assertNotIn(f"{MONTH}/{BASE}.txt", files)
        self.assertIn(f"{MONTH}/{COVER}", files)


if __name__ == "__main__":
    unittest.main()

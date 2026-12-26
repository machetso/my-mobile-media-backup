"""Photos of another phone: left out of imports, found and moved in backups (user request 2026-12-26)."""

import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from phonebackup import phonemodel  # noqa: E402
from phonebackup.importer import CAMERA, OTHER, perform_old_phone_import, perform_selection_import  # noqa: E402
from phonebackup.index import BackupIndex, INTERNAL_DIR  # noqa: E402
from tests.test_all import mp4_with_date  # noqa: E402

CFG = {"fsync": False}
T2017 = datetime(2017, 5, 20, 12).timestamp()


def _tiff(make, model, date="2017:05:20 12:00:00"):
    """Little-endian TIFF: IFD0 with Make, Model and a pointer to an Exif IFD with the date."""
    strings = [make.encode() + b"\0", model.encode() + b"\0"]
    n0 = 3
    ifd0_off = 8
    exif_off = ifd0_off + 2 + n0 * 12 + 4
    data_off = exif_off + 2 + 12 + 4
    blob, offs = b"", []
    for s in strings + [date.encode() + b"\0"]:
        offs.append(data_off + len(blob))
        blob += s
    ifd0 = struct.pack("<H", n0)
    ifd0 += struct.pack("<HHII", 0x010F, 2, len(strings[0]), offs[0])
    ifd0 += struct.pack("<HHII", 0x0110, 2, len(strings[1]), offs[1])
    ifd0 += struct.pack("<HHII", 0x8769, 4, 1, exif_off) + b"\0\0\0\0"
    exif = struct.pack("<H", 1) + struct.pack("<HHII", 0x9003, 2, 20, offs[2]) + b"\0\0\0\0"
    return b"II*\0" + struct.pack("<I", ifd0_off) + ifd0 + exif + blob


def jpeg(make, model, date="2017:05:20 12:00:00", payload=b""):
    app1 = b"Exif\0\0" + _tiff(make, model, date)
    return (b"\xff\xd8\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + b"\xff\xda\x00\x02"
            + payload + os.urandom(1500) + b"\xff\xd9")


def _box(typ, body):
    return struct.pack(">I4s", 8 + len(body), typ) + body


def mp4_with_model(make, model):
    """moov/meta with keys + ilst (as Android's MediaMuxer writes it), moov at the end."""
    base = mp4_with_date(datetime(2017, 5, 20, 10))
    names = [b"com.android.manufacturer", b"com.android.model"]
    keys = _box(b"keys", b"\0\0\0\0" + struct.pack(">I", len(names))
                + b"".join(struct.pack(">I4s", 8 + len(n), b"mdta") + n for n in names))
    items = b""
    for i, val in enumerate((make, model), 1):
        data = _box(b"data", struct.pack(">II", 1, 0) + val.encode())
        items += _box(struct.pack(">I", i), data)
    meta = _box(b"meta", _box(b"hdlr", b"\0" * 8 + b"mdta" + b"\0" * 13) + keys + _box(b"ilst", items))
    k = base.rfind(b"moov") - 4
    size = struct.unpack(">I", base[k:k + 4])[0]
    moov = base[k:k + size]
    new = _box(b"moov", moov[8:] + meta)
    return base[:k] + new


class Reading(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pbmodel_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_photo_video_and_unknown(self):
        p = self.tmp / "a.jpg"
        p.write_bytes(jpeg("Google", "Pixel 7"))
        self.assertEqual(phonemodel.file_model(p), "Pixel 7")
        v = self.tmp / "b.mp4"
        v.write_bytes(mp4_with_model("samsung", "SM-G930F"))
        self.assertEqual(phonemodel.file_model(v), "SM-G930F")
        s = self.tmp / "shot.png"
        s.write_bytes(b"\x89PNG no exif")
        self.assertEqual(phonemodel.file_model(s), "")
        plain = self.tmp / "c.mp4"
        plain.write_bytes(mp4_with_date(datetime(2017, 5, 20, 10)))
        self.assertEqual(phonemodel.file_model(plain), "")

    def test_names(self):
        self.assertTrue(phonemodel.name_matches("Pixel 10 Pro", "Google Pixel 10 Pro"))
        self.assertFalse(phonemodel.name_matches("Pixel 7", "Pixel 7 Pro"))
        judge = phonemodel.judge_for(["Pixel 7"], seen_models={"Pixel 7", "SM-G930F"})
        self.assertTrue(judge("Pixel 7"))
        self.assertFalse(judge("SM-G930F"))
        self.assertIsNone(judge(""))
        self.assertFalse(phonemodel.judge_for(["Old drive"], seen_models={"Pixel 7"}).known)


class Importing(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pbmodelimp_"))
        self.src = self.tmp / "old phone"
        self.hdd = self.tmp / "hdd"
        self.hdd.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, rel, data):
        p = self.src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        os.utime(p, (T2017, T2017))

    def make(self):
        self.put("DCIM/Camera/PXL_1.jpg", jpeg("Google", "Pixel 7", payload=b"1"))
        self.put("DCIM/Camera/PXL_2.jpg", jpeg("Google", "Pixel 7", payload=b"2"))
        self.put("DCIM/Camera/friend.jpg", jpeg("samsung", "SM-G930F", payload=b"3"))
        self.put("DCIM/Camera/clip.mp4", mp4_with_model("samsung", "SM-G930F"))
        self.put("Pictures/Screenshots/shot.png", b"\x89PNG shot")

    def files_in(self, folder):
        return sorted(p.name for p in folder.rglob("*") if p.is_file() and INTERNAL_DIR not in p.parts
                      and "Logs" not in p.parts)

    def test_other_phone_is_left_out_without_asking(self):
        self.make()
        sel = [(str(self.src), "DCIM/Camera", CAMERA), (str(self.src), "Pictures/Screenshots", OTHER)]
        res = perform_old_phone_import(sel, "Pixel 7", "Karen", [self.hdd], CFG, interactive=False)
        self.assertEqual(res[0], "COMPLETED")
        self.assertEqual(sorted((Path(p).name, m) for p, m in res.left_out),
                         [("clip.mp4", "SM-G930F"), ("friend.jpg", "SM-G930F")])
        got = self.files_in(self.hdd / "Karen" / "Pixel 7")
        self.assertEqual(got, ["PXL_1.jpg", "PXL_2.jpg", "shot.png"])
        self.assertTrue((self.src / "DCIM/Camera/friend.jpg").is_file())         # source untouched
        report = next((self.hdd / "Karen" / "Pixel 7" / "Logs").glob("*.txt")).read_text(encoding="utf-8")
        self.assertIn("friend.jpg", report)
        self.assertIn("SM-G930F", report)

    def test_unknown_phone_name_leaves_nothing_out(self):
        self.make()
        sel = [(str(self.src), "DCIM/Camera", CAMERA)]
        res = perform_old_phone_import(sel, "Old hard drive", "Karen", [self.hdd], CFG, interactive=False)
        self.assertEqual(res.left_out, [])
        self.assertEqual(len(self.files_in(self.hdd / "Karen" / "Old hard drive")), 4)

    def test_into_existing_backup_uses_its_model(self):
        self.put("DCIM/Camera/PXL_1.jpg", jpeg("Google", "Pixel 7", payload=b"1"))
        perform_old_phone_import([(str(self.src), "DCIM/Camera", CAMERA)], "My phone", "Karen", [self.hdd],
                                 CFG, interactive=False)
        parent = self.hdd / "Karen" / "My phone"
        from phonebackup import phoneid
        phoneid.save(parent, phoneid.Record("Pixel 7", ["SER1"], []))
        more = self.tmp / "more"
        more.mkdir()
        (more / "PXL_9.jpg").write_bytes(jpeg("Google", "Pixel 7", payload=b"9"))
        (more / "other.jpg").write_bytes(jpeg("Apple", "iPhone 12", payload=b"x"))
        res = perform_selection_import([(str(more), ".", CAMERA)], [str(parent)], CFG, interactive=False)
        self.assertEqual([Path(p).name for p, _m in res.left_out], ["other.jpg"])
        self.assertIn("PXL_9.jpg", self.files_in(parent))


class ExistingBackup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pbmodelmove_"))
        self.set_dir = self.tmp / "MMM_Backup" / "Karen" / "Pixel 7"
        idx = BackupIndex(self.set_dir)
        for name, make, model in (("PXL_1.jpg", "Google", "Pixel 7"), ("PXL_2.jpg", "Google", "Pixel 7"),
                                  ("friend.jpg", "samsung", "SM-G930F"), ("shot.png", "", "")):
            rel = f"2017/17.05/{name}"
            p = self.set_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(jpeg(make, model, payload=name.encode()) if model else b"\x89PNG")
            idx.add(f"DCIM/Camera/{name}", p.stat().st_size, 0, "sha-" + name, rel, "photo",
                    datetime(2017, 5, 20), "metadata")
        idx.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scan_learns_the_phone_and_finds_the_other(self):
        res = phonemodel.scan(self.set_dir, ["Pixel 7"], threading.Event())
        self.assertTrue(res.judge.known)
        self.assertEqual(list(res.foreign), ["SM-G930F"])
        self.assertEqual(res.foreign["SM-G930F"][0][0], "2017/17.05/friend.jpg")
        self.assertEqual(res.unknown, 1)

    def test_move_keeps_sorting_and_is_not_backed_up_again(self):
        cfg = {"fsync": False}
        size = (self.set_dir / "2017/17.05/friend.jpg").stat().st_size
        res = phonemodel.move(self.set_dir, "SM-G930F", ["2017/17.05/friend.jpg"], cfg)
        target = self.tmp / "MMM_Backup" / "Karen" / "SM-G930F"
        self.assertEqual(res.moved, [("2017/17.05/friend.jpg", "2017/17.05/friend.jpg")])
        self.assertTrue((target / "2017/17.05/friend.jpg").is_file())
        self.assertFalse((self.set_dir / "2017/17.05/friend.jpg").exists())
        self.assertTrue((self.set_dir / "2017/17.05/PXL_1.jpg").is_file())     # the others stay
        idx = BackupIndex(self.set_dir)
        try:
            self.assertTrue(idx.has("DCIM/Camera/friend.jpg", size))          # not copied again
        finally:
            idx.close()
        db = sqlite3.connect(str(target / INTERNAL_DIR / "index.sqlite"))
        rows = db.execute("SELECT source_path, rel_path FROM files").fetchall()
        db.close()
        self.assertEqual(rows, [("DCIM/Camera/friend.jpg", "2017/17.05/friend.jpg")])
        from phonebackup import backupid, phoneid
        self.assertTrue(backupid.id_of(target))
        self.assertEqual(phoneid.load(target).model, "SM-G930F")
        self.assertTrue(Path(res.log).is_file())
        from phonebackup.precheck import _known
        self.assertIn(("DCIM/Camera/friend.jpg", size), _known(str(self.set_dir)))


try:
    from phonebackup.gui_columns import plan_widths
except ImportError:              # no PySide6 (the CI test run without Qt)
    plan_widths = None


@unittest.skipIf(plan_widths is None, "PySide6 not installed")
class ColumnWidths(unittest.TestCase):
    def test_room_for_everything_goes_to_the_name(self):
        self.assertEqual(plan_widths([200, 80, 60], 500, (0,)), [360, 80, 60])

    def test_others_give_way_first(self):
        self.assertEqual(plan_widths([300, 150, 100], 500, (0,)), [300, 100, 100])
        self.assertEqual(plan_widths([400, 150, 100], 500, (0,)), [388, 56, 56])

    def test_name_shrinks_last(self):
        w = plan_widths([600, 150, 100], 300, (0,))
        self.assertEqual(w[1:], [56, 56])
        self.assertEqual(w[0], 188)


if __name__ == "__main__":
    unittest.main()

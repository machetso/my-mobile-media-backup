"""Safety copies recognise files moved inside the backup (user request 2026-12-14: the versions of
a video were put into one folder – the safety copy must not copy them again, and a restore puts
them only at their new place). Temporary folders only."""

import hashlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from phonebackup import videoversions as vv  # noqa: E402
from phonebackup.export import Catalog, perform_export, perform_restore  # noqa: E402
from phonebackup.index import BackupIndex  # noqa: E402

CFG = {"fsync": False}
COVER = "PXL_20261201_100000123.VB-01.COVER.mp4"
MAIN = "PXL_20261201_100000123.VB-02.MAIN.mp4"
SUB = "2026/26.12/PXL_20261201_100000123"


class Moves(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pbexpmove_"))
        self.s = self.tmp / "drive" / "Karen" / "Pixel 10 Pro"
        self.target = self.tmp / "second"
        self.target.mkdir()
        idx = BackupIndex(self.s)
        for i, name in enumerate([COVER, MAIN, "PXL_20261212_120000000.jpg"]):
            data = (name * 50).encode()
            # the versions in a folder of their own (the 2026-12-13 way) – put back into the month
            # folder later (2026-12-14): files moved inside the backup
            rel = f"2026/26.12/{name}" if name.endswith(".jpg") else f"{SUB}/{name}"
            (self.s / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.s / rel).write_bytes(data)
            idx.add(f"/DCIM/Camera/{name}", len(data), 0, hashlib.sha256(data).hexdigest(), rel,
                    "video", None, "filename")
        idx.commit()
        idx.close()
        self.tparent = self.target / "Karen" / "Pixel 10 Pro"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def stored_files(self):
        return sorted(p.relative_to(self.tparent).as_posix() for p in self.tparent.rglob("*.mp4"))

    def check_restore(self, run_id):
        out = self.tmp / f"restored-{run_id}"
        st, _p, _v = perform_restore(self.tparent, run_id, out, CFG)
        self.assertEqual(st, "COMPLETED")
        got = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()
                     and "Logs" not in p.parts)
        want = sorted(p.relative_to(self.s).as_posix() for p in self.s.rglob("*") if p.is_file()
                      and not {".phonebackup", "Logs"} & set(p.relative_to(self.s).parts))
        self.assertEqual(got, want)
        for rel in want:
            self.assertEqual((out / rel).read_bytes(), (self.s / rel).read_bytes(), rel)

    def test_moved_videos_are_recorded_not_copied(self):
        st, _p, _v = perform_export(self.s, self.target, "full", CFG)
        self.assertEqual(st, "COMPLETED")
        before = self.stored_files()
        vv.apply(self.s, vv.plan(self.s))                  # the versions back into the month folder
        st, _p, _v = perform_export(self.s, self.target, "incremental", CFG)
        self.assertEqual(st, "COMPLETED")
        self.assertEqual(self.stored_files(), before)      # no video copied again
        cat = Catalog(self.tparent)
        runs = cat.runs()
        moved = sorted(cat.moved_in(runs[-1].id))
        state = cat.state([r.id for r in runs])
        cat.close()
        self.assertEqual(moved, [(f"{SUB}/{COVER}", f"2026/26.12/{COVER}"),
                                 (f"{SUB}/{MAIN}", f"2026/26.12/{MAIN}")])
        self.assertNotIn(f"{SUB}/{COVER}", state)           # the old place is gone
        self.check_restore(runs[-1].id)                    # each video once, at its new place

        # a differential after it: compared with the full, refers to the full's files as well
        st, _p, _v = perform_export(self.s, self.target, "differential", CFG)
        self.assertEqual(st, "COMPLETED")
        self.assertEqual(self.stored_files(), before)
        cat = Catalog(self.tparent)
        diff = cat.runs()[-1]
        cat.close()
        self.check_restore(diff.id)
        # and the next incremental has nothing to do
        perform_export(self.s, self.target, "incremental", CFG)
        cat = Catalog(self.tparent)
        last = cat.runs()[-1]
        n = len(cat.files_of([last.id]))
        cat.close()
        self.assertEqual(n, 0)
        self.check_restore(last.id)

    def test_missing_stored_file_is_copied_again(self):
        perform_export(self.s, self.target, "full", CFG)
        full_dir = next(p for p in self.tparent.iterdir() if p.name.endswith("_full"))
        (full_dir / SUB / COVER).unlink()                  # damaged / deleted by hand
        vv.apply(self.s, vv.plan(self.s))
        perform_export(self.s, self.target, "incremental", CFG)
        inc_dir = next(p for p in self.tparent.iterdir() if p.name.endswith("_incremental"))
        self.assertTrue((inc_dir / "2026/26.12" / COVER).is_file())
        self.assertFalse((inc_dir / "2026/26.12" / MAIN).exists())

    def test_full_is_self_contained(self):
        perform_export(self.s, self.target, "full", CFG)
        vv.apply(self.s, vv.plan(self.s))
        perform_export(self.s, self.target, "full", CFG)
        fulls = sorted(p for p in self.tparent.iterdir() if p.name.endswith("_full") or "_full_" in p.name)
        self.assertTrue((fulls[-1] / "2026/26.12" / MAIN).is_file())


if __name__ == "__main__":
    unittest.main()

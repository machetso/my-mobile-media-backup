"""Safety copies continue where they stopped (user request 2026-12-14: resume when the connection
to a drive, network drive or the cloud breaks off). Temporary folders only."""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
import tests  # noqa: E402,F401 - settings/data into a sandbox even when this file is loaded on its own

import hashlib  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

from phonebackup import export  # noqa: E402
from phonebackup.copier import Cancelled  # noqa: E402
from phonebackup.export import Catalog, perform_export, perform_restore  # noqa: E402
from phonebackup.index import BackupIndex  # noqa: E402

CFG = {"fsync": False, "reconnect_wait": 0}
NAMES = [f"PXL_20261212_1{i:02d}000000.jpg" for i in range(8)]


class Resume(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pbexpres_"))
        self.s = self.tmp / "drive" / "Karen" / "Pixel 10 Pro"
        self.target = self.tmp / "second"
        self.target.mkdir()
        idx = BackupIndex(self.s)
        for name in NAMES:
            data = (name * 400).encode()
            rel = f"2026/26.12/{name}"
            (self.s / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.s / rel).write_bytes(data)
            idx.add(f"/DCIM/Camera/{name}", len(data), 0, hashlib.sha256(data).hexdigest(), rel,
                    "photo", None, "filename")
        idx.commit()
        idx.close()
        self.tparent = self.target / "Karen" / "Pixel 10 Pro"
        self.real_copy = export._verified_copy

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def runs(self):
        cat = Catalog(self.tparent)
        try:
            return cat.runs()
        finally:
            cat.close()

    def copies(self):
        """Names copied into run folders (reports and internal data left out)."""
        return sorted(p.name for p in self.tparent.rglob("*.jpg"))

    def stop_after(self, n, exc=Cancelled):
        calls = []

        def fake(*a, **k):
            calls.append(1)
            if len(calls) > n:
                raise exc()
            return self.real_copy(*a, **k)
        return mock.patch.object(export, "_verified_copy", side_effect=fake), calls

    def check_restore(self, run_id):
        out = self.tmp / f"restored-{run_id}"
        st, _p, _v = perform_restore(self.tparent, run_id, out, CFG)
        self.assertEqual(st, "COMPLETED")
        for name in NAMES:
            rel = f"2026/26.12/{name}"
            self.assertEqual((out / rel).read_bytes(), (self.s / rel).read_bytes(), rel)

    def test_cancelled_run_is_continued_in_its_folder(self):
        patch, _calls = self.stop_after(3)
        with patch:
            st, _p, verdict = perform_export(self.s, self.target, "auto", CFG)
        self.assertTrue(st.startswith("CANCELLED"))
        self.assertIn("continues where this one stopped", str(verdict))
        self.assertEqual(len(self.copies()), 3)
        first = self.runs()
        self.assertEqual(len(first), 1)

        with mock.patch.object(export, "_verified_copy", side_effect=self.real_copy) as m:
            st, _p, _v = perform_export(self.s, self.target, "auto", CFG)
        self.assertEqual(st, "COMPLETED")
        self.assertEqual(m.call_count, len(NAMES) - 3)          # only the rest is copied
        runs = self.runs()
        self.assertEqual(len(runs), 1)                          # the same run, the same folder
        self.assertEqual(runs[0].folder, first[0].folder)
        self.assertEqual(runs[0].type, "full")
        self.assertEqual(self.copies(), sorted(NAMES))
        self.check_restore(runs[0].id)

        # the next run is a normal new one (nothing left to continue)
        st, _p, _v = perform_export(self.s, self.target, "auto", CFG)
        self.assertEqual(len(self.runs()), 2)

    def test_copied_but_not_recorded_is_checked_and_kept(self):
        patch, _calls = self.stop_after(4)
        with patch:
            perform_export(self.s, self.target, "full", CFG)
        cat = Catalog(self.tparent)          # the interruption came before the last file was recorded
        rid = cat.runs()[0].id
        last = cat.db.execute("SELECT rel FROM files WHERE run_id=? ORDER BY rel DESC", (rid,)).fetchone()[0]
        cat.db.execute("DELETE FROM files WHERE rel=?", (last,))
        cat.db.commit()
        cat.close()
        with mock.patch.object(export, "_verified_copy", side_effect=self.real_copy) as m:
            st, paths, _v = perform_export(self.s, self.target, "auto", CFG)
        self.assertEqual(st, "COMPLETED")
        self.assertEqual(m.call_count, len(NAMES) - 4)          # the unrecorded file is not copied again
        report = Path(next(p for p in paths if str(p).endswith(".txt"))).read_text(encoding="utf-8")
        self.assertIn("secured before the interruption (checked with SHA-256)", report)
        self.check_restore(self.runs()[0].id)

    def test_a_damaged_leftover_is_copied_again(self):
        patch, _calls = self.stop_after(2)
        with patch:
            perform_export(self.s, self.target, "full", CFG)
        run_dir = self.tparent / self.runs()[0].folder
        bad = run_dir / "2026/26.12" / NAMES[5]           # half-written by something else, not recorded
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_bytes(b"broken")
        st, _p, _v = perform_export(self.s, self.target, "auto", CFG)
        self.assertEqual(st, "COMPLETED")
        self.check_restore(self.runs()[0].id)

    def test_connection_back_in_time_goes_on(self):
        target = str(self.tparent)
        state = {"down": 0}
        real_reach = export._reachable

        def reach(path):
            if str(path) == target and state["down"] > 0:
                state["down"] -= 1
                return False
            return real_reach(path)

        def fake(*a, **k):
            if a[2].name == NAMES[3] and not state.get("failed"):
                state["failed"] = True
                state["down"] = 3                      # gone for a moment, then back
                return "ERROR: write failed: [Errno 5] Input/output error", None
            return self.real_copy(*a, **k)

        with mock.patch.object(export, "_reachable", side_effect=reach), \
                mock.patch.object(export, "_verified_copy", side_effect=fake), \
                mock.patch.object(export.time, "sleep"):
            st, _p, _v = perform_export(self.s, self.target, "full", dict(CFG, reconnect_wait=30))
        self.assertEqual(st, "COMPLETED")
        self.assertEqual(self.copies(), sorted(NAMES))

    def test_connection_lost_interrupts_and_next_run_continues(self):
        target = str(self.tparent)
        gone = {"on": False}
        real_reach = export._reachable

        def reach(path):
            return False if gone["on"] and str(path) == target else real_reach(path)

        def fake(*a, **k):
            if a[2].name == NAMES[2]:
                gone["on"] = True
            if gone["on"]:
                return "ERROR: write failed: [Errno 5] Input/output error", None
            return self.real_copy(*a, **k)

        with mock.patch.object(export, "_reachable", side_effect=reach), \
                mock.patch.object(export, "_verified_copy", side_effect=fake) as m:
            st, _p, verdict = perform_export(self.s, self.target, "full", CFG)
        self.assertTrue(st.startswith("INTERRUPTED"), st)
        self.assertEqual(m.call_count, 3)                     # stops – not one error per remaining file
        self.assertIn("continues where this one stopped", str(verdict))

        st, _p, _v = perform_export(self.s, self.target, "auto", CFG)
        self.assertEqual(st, "COMPLETED")
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.copies(), sorted(NAMES))

    def test_other_type_chosen_by_hand_starts_a_new_run(self):
        perform_export(self.s, self.target, "full", CFG)
        (self.s / "2026/26.12/new.jpg").write_bytes(b"new")
        patch, _calls = self.stop_after(0)
        with patch:
            perform_export(self.s, self.target, "incremental", CFG)
        st, _p, _v = perform_export(self.s, self.target, "differential", CFG)
        self.assertEqual(st, "COMPLETED")
        self.assertEqual([r.type for r in self.runs()], ["full", "incremental", "differential"])


@unittest.skipUnless(_sys.platform.startswith("linux"), "network shares of the file manager (gvfs): Linux only")
class NetworkShares(unittest.TestCase):
    """Network drives (user request 2026-12-14): each share is a drive of its own."""
    G = "/run/user/1000/gvfs"

    def test_each_share_is_its_own_drive(self):
        from phonebackup.layout import same_volume
        from phonebackup.locations import gvfs_share_of
        a = f"{self.G}/smb-share:server=nas,share=photos/MMMB"
        b = f"{self.G}/smb-share:server=nas,share=safety/MMMB"
        self.assertEqual(gvfs_share_of(a), f"{self.G}/smb-share:server=nas,share=photos")
        self.assertIsNone(gvfs_share_of("/media/karen/WD"))
        self.assertFalse(same_volume(a, b))
        self.assertTrue(same_volume(a, a + "/x"))

    def test_readable_name(self):
        from phonebackup.locations import shown_drive
        self.assertEqual(shown_drive(f"{self.G}/smb-share:server=nas.local,share=backup"),
                         "Network drive: backup on nas.local")
        self.assertEqual(shown_drive("/media/karen/WD"), "/media/karen/WD")

    def test_shares_found_but_never_a_phone(self):
        from phonebackup import locations
        with tempfile.TemporaryDirectory() as d:
            for n in ("smb-share:server=nas,share=photos", "mtp:host=Google_Pixel", "sftp:host=box"):
                (Path(d) / n).mkdir()
            with mock.patch.object(locations, "gvfs_dir", lambda: Path(d)):
                found = [Path(p).name for p in locations.network_shares()]
        self.assertEqual(found, ["sftp:host=box", "smb-share:server=nas,share=photos"])


if __name__ == "__main__":
    unittest.main()

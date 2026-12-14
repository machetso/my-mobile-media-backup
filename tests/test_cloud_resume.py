"""Safety copies to Google Drive go on after the connection broke off (user request 2026-12-14):
an upload continues where Google stopped, a run that lost the connection is continued by the next
one. Fake Drive API, temporary folders only."""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
import tests  # noqa: E402,F401 - settings/data into a sandbox even when this file is loaded on its own

import hashlib  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

from phonebackup import gdrive, gdrive_gfs, gfs  # noqa: E402
from phonebackup.index import BackupIndex  # noqa: E402
from tests.test_gdrive import FakeDrive  # noqa: E402

SET = "Karen/Pixel 10 Pro"


class UploadGoesOn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        sleep = mock.patch.object(gdrive.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        chunk = mock.patch.object(gdrive, "CHUNK", 1000)
        chunk.start()
        self.addCleanup(chunk.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_upload_continues_where_google_stopped(self):
        data = bytes(range(256)) * 20                     # 5120 bytes = 6 parts
        p = Path(self.tmp.name) / "PXL_20261212_120000000.mp4"
        p.write_bytes(data)
        fake = FakeDrive()
        fake.cut_after, fake.offline_for = 2500, 9      # 7 tries of the part + 2 questions: offline
        d = gdrive.Drive({"cloud_reconnect_wait": 60}, transport=fake)
        d.poll = 0
        root = d.find_or_create_folder("Test", None)
        sent = []
        fid, sha, gsha = d.upload(p, root, p.name, on_bytes=sent.append)
        self.assertEqual(fake.files[fid]["data"], data)
        self.assertEqual(sha, hashlib.sha256(data).hexdigest())
        self.assertEqual(gsha, sha)
        self.assertEqual(len(fake.sessions), 1)          # the same upload – not started again
        self.assertEqual(sum(sent), len(data))           # the progress counts every byte once

    def test_gives_up_after_the_wait(self):
        p = Path(self.tmp.name) / "a.jpg"
        p.write_bytes(b"x" * 3000)
        fake = FakeDrive()
        fake.cut_after, fake.offline_for = 1500, 10_000
        d = gdrive.Drive({"cloud_reconnect_wait": 0}, transport=fake)
        root = d.find_or_create_folder("Test", None)
        with self.assertRaises(gdrive.DriveOffline) as e:
            d.upload(p, root, p.name)
        self.assertTrue(getattr(e.exception, "waited", False))


class RunGoesOn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.parent = base / "drive" / "Karen" / "Pixel 10 Pro"
        idx = BackupIndex(self.parent)
        self.data = {}
        for i in range(6):
            rel = f"2026/26.12/PXL_20261212_1{i:02d}000000.jpg"
            data = bytes([65 + i]) * (500 + i)
            (self.parent / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.parent / rel).write_bytes(data)
            idx.add(f"/DCIM/Camera/{Path(rel).name}", len(data), 0, hashlib.sha256(data).hexdigest(), rel,
                    "photo", None, "filename")
            self.data[rel] = data
        idx.commit()
        idx.close()
        self.fake = FakeDrive()
        for patch in (mock.patch.object(gdrive_gfs, "local_dir", lambda name: base / "local" / name),
                      mock.patch.object(gdrive.time, "sleep"), mock.patch.object(gdrive_gfs, "UPLOAD_WORKERS", 1)):
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def export(self, cfg):
        d = gdrive.Drive(cfg, transport=self.fake)
        d.poll = 0
        return gdrive_gfs.perform_drive_gfs_export(self.parent, cfg, "auto", cancel=threading.Event(),
                                                   drive=d, report_dir=Path(self.tmp.name) / "reports")

    def runs(self):
        d = gdrive.Drive({}, transport=self.fake)
        return gfs.active(gdrive_gfs.runs_of(SET, {}, drive=d)[0])

    def photos_on_drive(self):
        return sorted(f["name"] for f in self.fake.files.values() if f["name"].startswith("PXL_")
                      and "data" in f)

    def test_lost_connection_interrupts_then_the_next_run_continues(self):
        start = self.fake.uploads
        # the catalog (start) + 3 photos get through, then the connection is gone for good
        self.fake.fail_on = lambda method, url: method == "PUT" and self.fake.uploads >= start + 4
        status, _paths, verdict = self.export({"cloud_reconnect_wait": 0})
        self.assertTrue(status.startswith("INTERRUPTED"), status)
        self.assertIn("continues where this one stopped", str(verdict))
        self.assertEqual(len(self.photos_on_drive()), 3)

        self.fake.fail_on = None                             # back online
        before = self.fake.uploads
        status, _paths, _v = self.export({"cloud_reconnect_wait": 0})
        self.assertEqual(status, "COMPLETED")
        runs = self.runs()
        self.assertEqual(len(runs), 1)                       # the same run, continued
        self.assertEqual(runs[0].status, "COMPLETED")
        self.assertEqual(self.photos_on_drive(), sorted(Path(r).name for r in self.data))   # no doubles
        # 3 photos + catalog twice + 3 reports – the 3 photos from before are not uploaded again
        self.assertEqual(self.fake.uploads - before, 3 + 2 + 3)

        out = Path(self.tmp.name) / "restored"
        d = gdrive.Drive({}, transport=self.fake)
        st, _p, _v = gdrive_gfs.perform_restore(SET, runs[0].id, out, {}, drive=d)
        self.assertEqual(st, "COMPLETED")
        for rel, data in self.data.items():
            self.assertEqual((out / rel).read_bytes(), data, rel)

    def test_short_drop_goes_on_in_the_same_run(self):
        start = self.fake.uploads
        state = {"n": 0}

        def drop(method, url):          # the 3rd photo: offline for a moment (7 tries + 2 questions)
            if method == "PUT" and self.fake.uploads == start + 3 and state["n"] < 9:
                state["n"] += 1
                return True
            return False
        self.fake.fail_on = drop
        status, _paths, _v = self.export({"cloud_reconnect_wait": 60})
        self.assertEqual(status, "COMPLETED")
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.photos_on_drive(), sorted(Path(r).name for r in self.data))


class MirrorStops(unittest.TestCase):
    def test_mirror_stops_instead_of_failing_every_file(self):
        with tempfile.TemporaryDirectory() as t:
            parent = Path(t) / "drive" / "Karen" / "Pixel 10 Pro"
            for i in range(5):
                p = parent / f"2026/26.12/PXL_{i}.jpg"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(bytes([70 + i]) * 300)
            fake = FakeDrive()
            fake.fail_on = lambda method, url: method in ("PUT", "POST") and "upload" in url \
                and fake.uploads >= 2
            cfg = {"cloud_reconnect_wait": 0}
            d = gdrive.Drive(cfg, transport=fake)
            d.poll = 0
            with mock.patch.object(gdrive.time, "sleep"), mock.patch.object(gdrive, "UPLOAD_WORKERS", 1):
                status, _p, _v = gdrive.perform_drive_export(parent, cfg, drive=d, report_dir=Path(t) / "r")
            self.assertTrue(status.startswith("INTERRUPTED"), status)
            fake.fail_on = None
            with mock.patch.object(gdrive, "UPLOAD_WORKERS", 1):
                status, _p, _v = gdrive.perform_drive_export(parent, cfg, drive=d, report_dir=Path(t) / "r")
            self.assertEqual(status, "COMPLETED")
            names = sorted(f["name"] for f in fake.files.values() if f["name"].startswith("PXL_"))
            self.assertEqual(names, [f"PXL_{i}.jpg" for i in range(5)])


if __name__ == "__main__":
    unittest.main()

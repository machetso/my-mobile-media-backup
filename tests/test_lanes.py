"""Cable and Wi-Fi at the same time (user request 2026-12-24): files split over two connections,
a lost connection gives its file back, the backup is complete and nothing is copied twice."""

import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from phonebackup import lanes  # noqa: E402
from phonebackup.backup import SourceSwitch, perform_backup  # noqa: E402
from phonebackup.sources import FolderSource  # noqa: E402
from tests.test_all import jpeg_with_exif  # noqa: E402

N = 12


class Slow(FolderSource):
    def __init__(self, root, kind, delay=0.02, die_after=None):
        super().__init__(root, device_name="Pixel 10 Pro")
        self.kind, self.delay, self.die_after = kind, delay, die_after
        self.read, self.gone = [], False

    def is_connected(self):
        return not self.gone

    def open_stream(self, sf):
        self.read.append(sf.rel)
        if self.die_after is not None and len(self.read) > self.die_after:
            self.gone = True
            yield b"\xff\xd8"
            raise OSError("device not found")
        time.sleep(self.delay)
        yield from super().open_stream(sf)


class Lanes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pblanes_"))
        self.phone, self.d = self.tmp / "phone", self.tmp / "hdd"
        self.d.mkdir()
        for n in range(N):
            p = self.phone / "DCIM/Camera" / f"IMG_{n:02d}.jpg"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(jpeg_with_exif(f"2025:03:{10 + n} 10:00:00") + bytes(n * 1000))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def files(self):
        return sorted(p.name for p in (self.d / "Karen" / "Pixel 10 Pro").rglob("IMG_*.jpg"))

    def run_backup(self, first, sw):
        return perform_backup(first, "Pixel 10 Pro", "Karen", ["DCIM/Camera"], [self.d], {"fsync": False},
                              interactive=False, switch=sw, parallel=True)

    def test_two_connections_share_the_files(self):
        sw = SourceSwitch()
        changes = []
        sw.on_change = lambda live: changes.append([s.kind for s in live])
        cable = Slow(self.phone, "USB cable (ADB)")
        wifi = Slow(self.phone, "Phone app (Wi-Fi)", delay=0.05)
        sw.offer(wifi)                             # there from the start
        status, paths, results, _ = self.run_backup(cable, sw)
        self.assertEqual(status, "COMPLETED")
        self.assertTrue(all(r.ok for r in results))
        self.assertEqual(len(results), N)
        self.assertEqual(len(self.files()), N)
        self.assertTrue(cable.read and wifi.read, (cable.read, wifi.read))
        self.assertEqual(sorted(cable.read + wifi.read), sorted(set(cable.read + wifi.read)))   # none twice
        self.assertIn(["USB cable (ADB)", "Phone app (Wi-Fi)"], changes)
        self.assertEqual([r.sf.name for r in results], sorted(r.sf.name for r in results))     # list order
        txt = next(p for p in paths if str(p).endswith(".txt")).read_text(encoding="utf-8")
        self.assertIn("at the same time", txt)
        self.assertIn("Speed over time", txt)
        html = next(p for p in paths if str(p).endswith(".html")).read_text(encoding="utf-8")
        self.assertIn("<svg", html)

    def test_wifi_lost_cable_goes_on(self):
        sw = SourceSwitch(patience=lambda: 1)
        cable = Slow(self.phone, "USB cable (ADB)", delay=0.03)
        wifi = Slow(self.phone, "Phone app (Wi-Fi)", delay=0.03, die_after=2)
        sw.offer(wifi)
        status, paths, results, _ = self.run_backup(cable, sw)
        self.assertEqual(status, "COMPLETED")
        self.assertTrue(all(r.ok for r in results), [r.transfer_check for r in results])
        self.assertEqual(len(self.files()), N)
        txt = next(p for p in paths if str(p).endswith(".txt")).read_text(encoding="utf-8")
        self.assertIn("Phone app (Wi-Fi) lost – continued over USB cable (ADB)", txt)

    def test_cable_lost_wifi_goes_on(self):
        sw = SourceSwitch(patience=lambda: 1)
        cable = Slow(self.phone, "USB cable (ADB)", delay=0.03, die_after=3)
        wifi = Slow(self.phone, "Phone app (Wi-Fi)", delay=0.03)
        sw.offer(wifi)
        status, _p, results, _ = self.run_backup(cable, sw)
        self.assertEqual(status, "COMPLETED")
        self.assertTrue(all(r.ok for r in results))
        self.assertEqual(len(self.files()), N)

    def test_only_connection_lost_waits_for_another(self):
        """As before: the only connection is lost – the backup waits and goes on over Wi-Fi."""
        sw = SourceSwitch(patience=lambda: 10)
        cable = Slow(self.phone, "USB cable (ADB)", die_after=1)
        wifi = Slow(self.phone, "Phone app (Wi-Fi)")

        def watcher():
            if sw.lost.wait(10):
                sw.offer(wifi)
        threading.Thread(target=watcher, daemon=True).start()
        status, _p, results, _ = self.run_backup(cable, sw)
        self.assertEqual(status, "COMPLETED")
        self.assertTrue(all(r.ok for r in results))
        self.assertEqual(len(self.files()), N)

    def test_only_connection_lost_nothing_comes(self):
        sw = SourceSwitch(patience=lambda: 1)
        status, _p, _r, _ = self.run_backup(Slow(self.phone, "USB cable (ADB)", die_after=1), sw)
        self.assertEqual(status, "ABORTED (phone disconnected)")

    def test_second_cable_offer_ignored(self):
        sw = SourceSwitch()
        a = Slow(self.phone, "USB cable (ADB)")
        b = Slow(self.phone, "USB cable (ADB)")
        sw.offer(b)
        status, _p, results, _ = self.run_backup(a, sw)
        self.assertEqual(status, "COMPLETED")
        self.assertEqual(b.read, [])
        self.assertEqual(len(self.files()), N)

    def test_cable_plugged_into_wifi_backup(self):
        """Started over Wi-Fi, the cable comes during the backup: both copy, the cable from the front."""
        sw = SourceSwitch()
        cable = Slow(self.phone, "USB cable (ADB)", delay=0.01)
        wifi = Slow(self.phone, "Phone app (Wi-Fi)", delay=0.08)
        orig = wifi.open_stream

        def first_then_offer(sf):
            if len(wifi.read) == 1:
                sw.offer(cable)
            yield from orig(sf)
        wifi.open_stream = first_then_offer
        status, paths, results, _ = self.run_backup(wifi, sw)
        self.assertEqual(status, "COMPLETED")
        self.assertTrue(all(r.ok for r in results))
        self.assertEqual(len(self.files()), N)
        self.assertTrue(cable.read)
        self.assertEqual(sorted(cable.read + wifi.read), sorted(set(cable.read + wifi.read)))
        self.assertGreater(len(cable.read), len(wifi.read))

    def test_speedlog_bins(self):
        log = lanes.SpeedLog()
        log.t0 = 0
        log.add(0, 10, 100e6, "USB cable (ADB)")
        log.add(5, 10, 10e6, "Phone app (Wi-Fi)")
        bins = log.bins(max_bins=2)
        self.assertEqual(len(bins), 2)
        self.assertAlmostEqual(bins[0][2]["USB cable (ADB)"], 10.0)
        self.assertAlmostEqual(bins[1][2]["Phone app (Wi-Fi)"], 2.0)
        self.assertEqual(log.per_kind()["USB cable (ADB)"][1], 100e6)


if __name__ == "__main__":
    unittest.main()

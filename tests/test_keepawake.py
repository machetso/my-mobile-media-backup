import os
import sys
import tempfile
import time
import unittest
from unittest import mock

from phonebackup import keepawake
from phonebackup.keepawake import KeepAwake, disk_beat


class KeepAwakeTest(unittest.TestCase):
    def test_disabled_does_nothing(self):
        with KeepAwake("Backup", enabled=False) as ka:
            self.assertFalse(ka.active)
        self.assertIn("could not", ka.message().lower())

    def test_enable_and_release_never_raises(self):
        # On CI there may be no logind session - then it must just report why, not fail.
        with KeepAwake("Backup") as ka:
            self.assertIsInstance(ka.message(), str)
            proc = ka._proc
        self.assertFalse(ka.active)
        if proc is not None:
            self.assertIsNotNone(proc.poll(), "inhibitor process must end after the job")

    def test_desktop_idle_inhibit_is_released(self):
        calls = []
        ka = KeepAwake("Backup")
        ka._idle = [(lambda: calls.append("un1"), None), (lambda: calls.append("un2"), None)]
        ka.release()
        self.assertEqual(sorted(calls), ["un1", "un2"])
        self.assertEqual(ka._idle, [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
    def test_exception_inside_job_releases(self):
        try:
            with KeepAwake("Backup") as ka:
                proc = ka._proc
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        if proc is not None:
            self.assertIsNotNone(proc.poll())


    def test_disk_beat_leaves_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(disk_beat(d))
            self.assertEqual(os.listdir(d), [])
            self.assertFalse(disk_beat(os.path.join(d, "missing")))

    def test_drives_are_written_while_the_job_runs(self):
        """User 2026-12-20: no drive switch-off during a backup (Windows "turn off hard disk")."""
        beats = []
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(keepawake, "DISK_BEAT_S", 0.05), \
                mock.patch.object(keepawake, "disk_beat", lambda f: beats.append(f)), \
                mock.patch.object(KeepAwake, "_start_linux", lambda self: None), \
                mock.patch.object(KeepAwake, "_start_windows", lambda self: None):
            with KeepAwake("Backup", disks=[d]) as ka:
                time.sleep(0.3)
            n = len(beats)
            self.assertGreaterEqual(n, 3)
            self.assertIsNone(ka._disk_thread)
            time.sleep(0.15)
            self.assertEqual(len(beats), n, "no more writes after the job")
            self.assertEqual(set(beats), {d})

    def test_no_drive_writes_when_disabled(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(keepawake, "disk_beat", side_effect=AssertionError):
            with KeepAwake("Backup", enabled=False, disks=[d]):
                pass


    def test_message_lower_case_only_in_english(self):
        """User 2026-12-20: German showed "solange backup läuft" (German "Backup" = English key)."""
        from phonebackup import i18n
        ka = KeepAwake("Backup")
        ka.active, ka.how = True, "x"
        try:
            i18n.use("en")
            self.assertIn("while the backup runs", ka.message())
            i18n.use("de")
            msg = ka.message()
            self.assertIn("Backup", msg)
            self.assertNotIn("backup", msg)
        finally:
            i18n.use("en")
            ka.active = False

    @unittest.skipIf(sys.platform.startswith("win"), "not Windows")
    def test_modern_standby_is_false_off_windows(self):
        self.assertFalse(keepawake.windows_modern_standby())


if __name__ == "__main__":
    unittest.main()

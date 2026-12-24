"""Automatic update (user request 2026-12-24): looked for every 6 hours, installed by itself only
while nothing runs, never again for a version that did not start."""
import os
import tempfile
import unittest
from unittest import mock

from phonebackup import updatecheck

try:
    import PySide6  # noqa: F401
    HAVE_QT = True
except ImportError:
    HAVE_QT = False


class DueTest(unittest.TestCase):
    def test_on_by_default(self):
        self.assertTrue(updatecheck.auto_install({}))
        self.assertFalse(updatecheck.auto_install({"update_auto": False}))
        self.assertFalse(updatecheck.auto_install({"update_check": False}))

    def test_every_six_hours_when_automatic(self):
        now = 1_000_000.0
        cfg = {"update_checked_at": now - 7 * 3600}
        self.assertTrue(updatecheck.due(cfg, now))
        cfg["update_auto"] = False                    # only asking: once a day
        self.assertFalse(updatecheck.due(cfg, now))
        cfg["update_checked_at"] = now - 25 * 3600
        self.assertTrue(updatecheck.due(cfg, now))
        self.assertFalse(updatecheck.due({"update_check": False}, now))


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class WindowTest(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name, "APPDATA": self.tmp.name})
        self.env.start()
        from PySide6.QtWidgets import QApplication
        from phonebackup import gui, selfupdate
        self.gui, self.selfupdate = gui, selfupdate
        QApplication.instance() or QApplication([])
        self.patches = [mock.patch.object(gui, "find_adb", lambda cfg: None),
                        mock.patch.object(gui.MainWindow, "_adb_poller", lambda self: None),
                        mock.patch.object(selfupdate, "program", lambda: "/opt/mmmb/program"),
                        mock.patch.object(gui.wireless, "hotspot_active", lambda: False)]
        for p in self.patches:
            p.start()
        self.w = gui.MainWindow()
        self.calls = []
        self.w._update_now = lambda exe, auto=False: self.calls.append((exe, auto))

    def tearDown(self):
        self.w._stop.set()
        self.w.close()
        for p in reversed(self.patches):
            p.stop()
        self.env.stop()
        self.tmp.cleanup()

    def found(self, version):
        """The background check found `version`: run its done() directly."""
        jobs = []
        self.w.run_job = lambda job, done, **kw: jobs.append(done)
        self.w.cfg["update_checked_at"] = 0
        self.w._update_checking = False
        self.w._check_for_update()
        jobs[0]((version, "https://github.com/x/releases/tag/v" + version))

    def test_installs_when_idle(self):
        self.found("9.9.9")
        self.assertEqual(self.calls, [("/opt/mmmb/program", True)])

    def test_waits_while_a_backup_runs(self):
        self.w.busy = True
        self.found("9.9.9")
        self.assertEqual(self.calls, [])
        self.w.busy = False
        self.w._auto_update_when_idle()               # the timer, once the backup is done
        self.assertEqual(self.calls, [("/opt/mmmb/program", True)])

    def test_not_again_for_a_version_that_did_not_start(self):
        self.w.cfg["update_failed"] = "9.9.9"
        with mock.patch.object(self.w, "_offer_update") as offer:
            self.found("9.9.9")
        self.assertEqual(self.calls, [])
        offer.assert_called_once()                    # asked instead, as before

    def test_switched_off_asks_as_before(self):
        self.w.cfg["update_auto"] = False
        with mock.patch.object(self.w, "_offer_update") as offer:
            self.found("9.9.9")
        self.assertEqual(self.calls, [])
        offer.assert_called_once()


if __name__ == "__main__":
    unittest.main()

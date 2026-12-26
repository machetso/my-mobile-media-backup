"""Bug and crash log (user request 2026-12-14). Runs in the test sandbox only."""

import tests  # noqa: F401  - the sandbox first
import sys
import threading
import unittest
from pathlib import Path

from phonebackup import crashlog, ui


class CrashLog(unittest.TestCase):
    def setUp(self):
        self.cfg = {"bug_log": True, "owner": "Karen", "phones": {"k": {"owner": "David"}},
                    "hotspot_password": "secret123", "destinations": ["/x"]}

    def tearDown(self):
        crashlog.uninstall()

    def test_error_while_writing_a_report_does_not_hang(self):
        """An error raised while a report is written (garbage collection of a half-gone Qt object
        during the thread list) waited for the report's own lock – the test suite hung (2026-12-26)."""
        crashlog.install(self.cfg, qt=False)
        real = crashlog.computer_facts

        def facts():
            try:
                raise AttributeError("Slot '_Fitter::' not found.")
            except AttributeError as e:
                crashlog._excepthook(AttributeError, e, e.__traceback__)   # noqa: SLF001
            return real()
        out = []
        crashlog.computer_facts = facts
        try:
            stderr, sys.stderr = sys.stderr, None
            t = threading.Thread(target=lambda: out.append(crashlog.write_report("test", ValueError("x"))),
                                 daemon=True)
            t.start()
            t.join(20)
        finally:
            sys.stderr = stderr
            crashlog.computer_facts = real
        self.assertFalse(t.is_alive())
        self.assertTrue(out and out[0] is not None and out[0].is_file())

    def test_personal_details_are_taken_out(self):
        home = str(Path.home())
        text = crashlog.scrub(f"{home}/Backups/Karen/Pixel and David's phone, Karenina stays", self.cfg)
        self.assertNotIn(home, text)
        self.assertIn("~/Backups/<name>/Pixel", text)
        self.assertIn("<name>'s phone", text)
        self.assertIn("Karenina", text)                  # only whole words

    def test_report_has_the_useful_parts_and_no_secrets(self):
        crashlog.install(self.cfg, context=lambda: {"Job": "Backup", "Page": "home"}, qt=False)
        ui.warn("Drive Karen 2TB is slow")
        try:
            raise ValueError("boom")
        except ValueError as e:
            path = crashlog.write_report("test", e)
        text = path.read_text(encoding="utf-8")
        for part in ("WHAT HAPPENED", "ValueError: boom", "WHAT THE PROGRAM WAS DOING", "Backup",
                     "Operating system", "Python", "SETTINGS", "Backup drives known", "EVERY THREAD",
                     "Drive <name> 2TB is slow"):
            self.assertIn(part, text)
        self.assertNotIn("secret123", text)
        self.assertNotIn("Karen ", text)
        log = (crashlog.log_dir() / "Bug log.txt").read_text(encoding="utf-8")
        self.assertIn("[Backup] Drive <name> 2TB is slow", log)

    def test_unhandled_errors_are_written_and_reported(self):
        seen = []
        crashlog.install(self.cfg, on_crash=seen.append, qt=False)
        before = set(crashlog.log_dir().glob("Bug report *.txt"))
        try:
            raise RuntimeError("lost sys.stdin")
        except RuntimeError:
            stderr, sys.stderr = sys.stderr, None
            try:
                sys.excepthook(*sys.exc_info())
            finally:
                sys.stderr = stderr
        t = threading.Thread(target=lambda: 1 / 0, name="worker")
        t.start()
        t.join()
        new = set(crashlog.log_dir().glob("Bug report *.txt")) - before
        self.assertEqual(len(new), 2)
        self.assertEqual(len(seen), 1)
        texts = " ".join(p.read_text(encoding="utf-8") for p in new)
        self.assertIn("lost sys.stdin", texts)
        self.assertIn("ZeroDivisionError", texts)
        self.assertIn("worker", texts)

    def test_off_means_nothing_is_written(self):
        crashlog.install(self.cfg, qt=False)
        crashlog.uninstall()
        self.assertIs(sys.excepthook, sys.__excepthook__)
        self.assertNotIn(crashlog._log_line, ui.listeners)
        self.assertIsNone(crashlog.startup_crash(ValueError("x")))   # sandbox settings: not wanted


if __name__ == "__main__":
    unittest.main()

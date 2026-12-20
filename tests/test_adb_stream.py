"""ADB transfer on Windows (user test 2026-12-20): adb wrote every LF as CR LF (every file 0.3 %
too big, all rejected), 4 KB pipe pieces (12 instead of 25 MB/s), and a hanging connection made
the backup wait for ever."""
import tests  # noqa: F401 - isolates settings/data folders before anything else
import io
import os
import random
import threading
import time
import unittest
from unittest import mock

from phonebackup import sources
from phonebackup.sources import AdbSource, AdbStalled, LfRestore, SourceFile


def windows_adb(data):
    """What adb on Windows makes of the phone's bytes."""
    return data.replace(b"\n", b"\r\n")


class LfRestoreTest(unittest.TestCase):
    def test_exact_for_any_bytes_and_any_chunk_edges(self):
        rnd = random.Random(7)
        for _ in range(200):
            data = bytes(rnd.choice(b"\r\n\r\nab\x00\xff") for _ in range(rnd.randint(0, 300)))
            mangled = windows_adb(data)
            fix, out, pos = LfRestore(), [], 0
            while pos < len(mangled):
                n = rnd.randint(1, 7)
                out.append(fix.feed(mangled[pos:pos + n]))
                pos += n
            out.append(fix.end())
            self.assertEqual(b"".join(out), data)

    def test_real_cr_lf_and_lone_cr_stay(self):
        data = b"a\r\nb\rc\n\r"
        self.assertEqual(LfRestore().feed(windows_adb(data)) + b"", data[:-1])   # last CR waits
        fix = LfRestore()
        self.assertEqual(fix.feed(windows_adb(data)) + fix.end(), data)


class FakeProc:
    def __init__(self, data=b"", hang=None):
        self._data = io.BytesIO(data)
        self._hang = hang
        self.killed = False
        self.stdout = self

        self.done = False

    def read(self, n):
        b = self._data.read(n)
        if not b and self._hang is not None:    # a hanging phone: the rest never comes
            self._hang.wait(10)
        if not b:
            self.done = True
        return b

    def close(self):
        pass

    def poll(self):
        return 0 if self.killed or self.done else None

    def kill(self):
        self.killed = True
        if self._hang is not None:
            self._hang.set()

    def wait(self, timeout=None):
        return 0


def adb_source(crlf):
    src = AdbSource.__new__(AdbSource)
    src.adb, src.serial, src._proc, src._crlf = "adb", "X", None, crlf
    return src


class AdbStreamTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(sources, "ensure_adb_server", lambda *a, **k: True)
        p.start()
        self.addCleanup(p.stop)

    def _stream(self, src, proc, sf):
        with mock.patch.object(sources.subprocess, "Popen", lambda *a, **k: proc):
            return b"".join(src.open_stream(sf))

    def test_windows_line_ends_are_undone(self):
        data = os.urandom(600_000) + b"\r\n\n\r"
        out = self._stream(adb_source(True), FakeProc(windows_adb(data)), SourceFile("DCIM/a.jpg", len(data), 0))
        self.assertEqual(out, data)

    def test_linux_bytes_unchanged(self):
        data = os.urandom(300_000) + b"\r\n"
        out = self._stream(adb_source(False), FakeProc(data), SourceFile("DCIM/a.jpg", len(data), 0))
        self.assertEqual(out, data)

    def test_big_pieces_not_4kb(self):
        src = adb_source(False)
        data = os.urandom(3 * AdbSource.READ)
        with mock.patch.object(sources.subprocess, "Popen", lambda *a, **k: FakeProc(data)):
            sizes = [len(b) for b in src.open_stream(SourceFile("DCIM/a.mp4", len(data), 0)) if b]
        self.assertEqual(sizes, [AdbSource.READ] * 3)

    def test_hanging_connection_stops_and_lets_cancel_through(self):
        src = adb_source(False)
        src.STALL_S = 1.5
        proc = FakeProc(os.urandom(1000), hang=threading.Event())
        empties = []
        t = time.monotonic()
        with mock.patch.object(sources.subprocess, "Popen", lambda *a, **k: proc):
            with self.assertRaises(AdbStalled) as cm:
                for b in src.open_stream(SourceFile("DCIM/a.jpg", 1000, 0)):
                    if not b:
                        empties.append(1)
        self.assertLess(time.monotonic() - t, 5)
        self.assertTrue(cm.exception.abort_backup)
        self.assertTrue(proc.killed)
        self.assertTrue(empties)                       # the copier could check Cancel meanwhile

    def test_group_fetch_undoes_line_ends(self):
        fs = [SourceFile("DCIM/a.jpg", 3, 0), SourceFile("DCIM/b.jpg", 4, 0)]
        with mock.patch("phonebackup.sources.subprocess.run",
                        lambda a, **k: mock.Mock(returncode=0, stdout=windows_adb(b"a\nb" + b"\r\nxy"))):
            out = adb_source(True)._fetch_group(fs)
        self.assertEqual(out, {"DCIM/a.jpg": b"a\nb", "DCIM/b.jpg": b"\r\nxy"})

    def test_crlf_asked_once_on_windows(self):
        calls = []

        def run(args, timeout=30):
            calls.append(args[-1])
            return mock.Mock(stdout=b"YES\r\n")
        src = adb_source(None)
        with mock.patch.object(sources.sys, "platform", "win32"), mock.patch.object(sources, "_run", run):
            self.assertTrue(src.crlf)
            self.assertTrue(src.crlf)
        self.assertEqual(len(calls), 1)
        sources.phoneguard.check(calls[0])             # an allowed read-only command


class AdbServerTest(unittest.TestCase):
    def setUp(self):
        sources._server_ok[0], sources._server_failed[0] = 0.0, -1e9
        self.addCleanup(lambda: sources._server_failed.__setitem__(0, -1e9))

    def test_server_that_does_not_come_up_is_not_waited_for_again(self):
        starts = []
        with mock.patch.object(sources.sys, "platform", "win32"), \
                mock.patch.object(sources, "_adb_server_answers", lambda timeout=0.5: False), \
                mock.patch.object(sources.subprocess, "Popen", lambda args, **k: starts.append(args)):
            self.assertFalse(sources.ensure_adb_server("adb.exe", wait=0.3))
            self.assertFalse(sources.ensure_adb_server("adb.exe", wait=0.3))
        self.assertEqual(len(starts), 1)

    def test_server_started_when_port_does_not_answer(self):
        started = []
        answers = iter([False, False, True])
        sources._server_ok[0] = 0.0
        with mock.patch.object(sources.sys, "platform", "win32"), \
                mock.patch.object(sources, "_adb_server_answers", lambda timeout=0.5: next(answers)), \
                mock.patch.object(sources.subprocess, "Popen", lambda args, **k: started.append(args)):
            self.assertTrue(sources.ensure_adb_server("C:/x/adb.exe"))
        self.assertEqual(started, [["C:/x/adb.exe", "server", "nodaemon"]])
        sources._server_ok[0] = 0.0

    def test_running_server_left_alone(self):
        sources._server_ok[0] = 0.0
        with mock.patch.object(sources.sys, "platform", "win32"), \
                mock.patch.object(sources, "_adb_server_answers", lambda timeout=0.5: True), \
                mock.patch.object(sources.subprocess, "Popen", side_effect=AssertionError):
            self.assertTrue(sources.ensure_adb_server("adb.exe"))
        sources._server_ok[0] = 0.0

    def test_only_adb_commands_on_windows(self):
        with mock.patch.object(sources.sys, "platform", "win32"):
            self.assertTrue(sources._is_adb_call([r"C:\p\adb.exe", "devices"]))
            self.assertFalse(sources._is_adb_call([r"C:\p\adb.exe", "server", "nodaemon"]))
            self.assertFalse(sources._is_adb_call(["arp", "-a"]))
        with mock.patch.object(sources.sys, "platform", "linux"):
            self.assertFalse(sources._is_adb_call(["adb", "devices"]))


if __name__ == "__main__":
    unittest.main()

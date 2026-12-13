"""The check after each file counts in percent and time left (user 2026-12-13: a 14 GB video showed
"1 s left" for minutes while its copies were read back from the drives)."""
import os
import tempfile
import unittest
from unittest import mock

from phonebackup import copier, ui


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class CheckProgressTest(unittest.TestCase):
    def setUp(self):
        self.got = []
        handler = mock.Mock()
        handler.progress.side_effect = self.got.append
        self.old = ui._handler
        ui.set_handler(handler)
        self.clock = _Clock()
        p = mock.patch.object(ui.time, "monotonic", self.clock)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        ui.set_handler(self.old)

    def _step(self, prog, seconds, add=0, verify=0):
        self.clock.t += seconds
        if add:
            prog.update(add_bytes=add, force=True)
        if verify:
            prog.verified(verify)

    def test_all_data_arrived_but_not_checked_is_not_one_second(self):
        mb = 1_000_000
        # one big file: 1000 MB from the phone, read back from 2 drives = 2000 MB to check
        prog = ui.Progress(1, 1000 * mb, verify_total=2000 * mb)
        for _ in range(100):                       # 25 MB/s from the phone
            self._step(prog, 0.4, add=10 * mb)
        last = self.got[-1]
        self.assertGreater(last["eta"], 10)        # the check is still ahead (old: "1 s")
        self.assertLess(last["percent"], 90)
        prog.status("Checking the copy on the drives (big.mp4) …", 2000 * mb)
        for _ in range(10):                        # reading back at 100 MB/s (both drives together)
            self._step(prog, 1.0, verify=100 * mb)
        mid = self.got[-1]
        self.assertIn("50 %", mid["status"])
        self.assertAlmostEqual(mid["eta"], 10, delta=2)        # measured read-back speed
        self.assertGreater(mid["percent"], last["percent"])
        prog.status()
        self.assertEqual(self.got[-1]["status"], "")

    def test_without_check_unchanged(self):
        prog = ui.Progress(2, 100)
        self._step(prog, 1.0, add=50)
        self.assertAlmostEqual(self.got[-1]["percent"], 50.0)


class StreamCopyCallbacksTest(unittest.TestCase):
    def test_check_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            dests = [os.path.join(tmp, "a.part"), os.path.join(tmp, "b.part")]
            data = [b"x" * 1000, b"y" * 500]
            events, read_back = [], []
            sha, n, res = copier.stream_copy(iter(data), dests, fsync=False,
                                             on_bytes=lambda k: events.append("data"),
                                             on_verify=read_back.append,
                                             on_check=lambda: events.append("check"))
            self.assertEqual(n, 1500)
            self.assertEqual(events, ["data", "data", "check"])    # the check after all data
            self.assertEqual(sum(read_back), 3000)                  # both copies read back
            self.assertTrue(all(r.sha256 == sha for r in res))


if __name__ == "__main__":
    unittest.main()

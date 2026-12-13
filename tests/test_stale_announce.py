"""A backup-mode announcement left in the mDNS cache after backup mode was switched off is ignored
(user test 2026-11-24: after the automatic backup the program tried to connect again and again)."""
import socket
import unittest
from unittest import mock

from phonebackup import companion


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class StaleAnnounceTest(unittest.TestCase):
    def setUp(self):
        self.entry = {"phone_id": "p1", "name": "Pixel 10 Pro"}
        self.cfg = {}

    def _find(self, addr):
        with mock.patch.object(companion, "phones", lambda cfg: [self.entry]), \
                mock.patch.object(companion, "discover", lambda: [({"t": "aa"}, addr)]), \
                mock.patch.object(companion, "match_token", lambda entries, tokens: self.entry):
            return companion.find_phone(self.cfg)

    def test_nothing_listens_is_ignored(self):
        self.assertEqual(self._find(f"127.0.0.1:{_free_port()}"), (None, None))

    def test_listening_phone_is_found(self):
        with socket.socket() as srv:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            addr = f"127.0.0.1:{srv.getsockname()[1]}"
            self.assertEqual(self._find(addr), (self.entry, addr))

    def test_silently_dropped_is_still_tried(self):
        # VPN on the phone: no answer at all – the connection attempt then shows the VPN hint
        with mock.patch.object(companion.socket, "create_connection", side_effect=socket.timeout()):
            self.assertFalse(companion._refused("192.0.2.1:47823"))


if __name__ == "__main__":
    unittest.main()

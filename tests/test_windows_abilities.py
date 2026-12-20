"""The Windows version gets the Linux abilities (user request 2026-12-20): finding the phone app by
mDNS without avahi, "nearby" only when the phone answered just now, a phone with only USB debugging
seen on the cable. No network, no PowerShell, no real phone."""
import socket
import struct
import unittest
from unittest import mock

from phonebackup import adbsetup, companion, mdns, presence


def _name(text):
    return mdns._name(text)


def _rr(name, rtype, rdata, ptr=False):
    return (name if ptr else _name(name)) + struct.pack("!HHIH", rtype, 1, 120, len(rdata)) + rdata


def answer_packet(instance="Phone-1", svc="_phonebkp._tcp.local", host="android-1.local",
                  ip="192.168.178.60", port=45123, txt=(b"t=ab12.cd34", b"v=3"), with_a=True):
    full = f"{instance}.{svc}"
    recs = [_rr(svc, mdns.PTR, _name(full)),
            _rr(full, mdns.SRV, struct.pack("!HHH", 0, 0, port) + _name(host)),
            _rr(full, mdns.TXT, b"".join(bytes([len(t)]) + t for t in txt))]
    if with_a:
        recs.append(_rr(host, mdns.A, socket.inet_aton(ip)))
    return struct.pack("!HHHHHH", 0, 0x8400, 0, len(recs), 0, 0) + b"".join(recs)


class MdnsTest(unittest.TestCase):
    def test_parse_answer(self):
        recs = mdns.parse(answer_packet())
        kinds = {t: v for _n, t, v in recs}
        self.assertEqual(kinds[mdns.PTR], "Phone-1._phonebkp._tcp.local")
        self.assertEqual(kinds[mdns.SRV], (45123, "android-1.local"))
        self.assertEqual(kinds[mdns.TXT], {"t": "ab12.cd34", "v": "3"})
        self.assertEqual(kinds[mdns.A], "192.168.178.60")

    def test_compressed_names(self):
        # PTR target as a pointer to the question name (offset 12)
        q = _name("_phonebkp._tcp.local") + struct.pack("!HH", mdns.PTR, 1)
        rdata = bytes([7]) + b"Phone-2" + b"\xc0\x0c"
        pkt = struct.pack("!HHHHHH", 0, 0x8400, 1, 1, 0, 0) + q + b"\xc0\x0c" + struct.pack(
            "!HHIH", mdns.PTR, 1, 120, len(rdata)) + rdata
        self.assertEqual(mdns.parse(pkt), [("_phonebkp._tcp.local", mdns.PTR, "Phone-2._phonebkp._tcp.local")])

    def test_questions_and_garbage_are_ignored(self):
        self.assertEqual(mdns.parse(mdns.query_packet([("_phonebkp._tcp.local", mdns.PTR)])), [])
        self.assertEqual(mdns.parse(b"\x00\x01\x84"), [])
        self.assertEqual(mdns.parse(answer_packet()[:40]), [])

    def test_browse_like_avahi(self):
        got = [(mdns.parse(answer_packet()), "192.168.178.60"),
               (mdns.parse(answer_packet("Phone-3", host="android-3.local", with_a=False)), "192.168.178.68")]
        with mock.patch.object(mdns, "_sockets", lambda ips: []), \
                mock.patch.object(mdns, "_exchange", side_effect=[got, []]):
            res = mdns.browse("_phonebkp._tcp", timeout=0.5, ips=["192.168.178.63"])
        self.assertEqual(res, [({"t": "ab12.cd34", "v": "3"}, "192.168.178.60:45123"),
                               ({"t": "ab12.cd34", "v": "3"}, "192.168.178.68:45123")])  # no A: sender

    def test_adapters_skip_vpn_and_self_assigned(self):
        infos = [(2, 2, 17, "", (ip, 0)) for ip in ("100.67.227.115", "192.168.178.63", "169.254.4.1")]
        with mock.patch.object(socket, "getaddrinfo", return_value=infos):
            self.assertIn("192.168.178.63", mdns.adapter_ips())
            self.assertNotIn("100.67.227.115", mdns.adapter_ips())
            self.assertNotIn("169.254.4.1", mdns.adapter_ips())

    def test_discover_without_avahi_asks_itself(self):
        with mock.patch.object(companion, "shutil_which", return_value=None), \
                mock.patch.object(mdns, "browse", return_value=[({"t": "x"}, "192.168.178.60:45123")]) as b:
            self.assertEqual(companion.discover(), [({"t": "x"}, "192.168.178.60:45123")])
        self.assertEqual(b.call_args[0][0], companion.SERVICE_TYPE)


class NeighboursTest(unittest.TestCase):
    TEXT = ("N 192.168.178.1 E0-28-6D-7E-07-C9 Reachable\r\n"
            "N 192.168.178.60 36-56-2F-D8-E2-D2 Stale\r\n"
            "N 192.168.178.255 FF-FF-FF-FF-FF-FF Permanent\r\n"
            "N 192.168.178.9 00-00-00-00-00-00 Unreachable\r\n")

    def test_states_like_linux(self):
        t = presence.parse_win_neighbours(self.TEXT)
        self.assertEqual(t, {"e0:28:6d:7e:07:c9": ("192.168.178.1", True),
                             "36:56:2f:d8:e2:d2": ("192.168.178.60", False)})
        self.assertIsNone(presence.parse_win_neighbours("PSERROR no access"))

    def test_old_entry_is_not_nearby(self):
        # user 2026-12-20: "another phone is near" – Windows' remembered entry counted as an answer
        t = presence.parse_win_neighbours(self.TEXT)
        with mock.patch.object(presence.sys, "platform", "win32"), \
                mock.patch.object(presence, "_win_neighbours", return_value=t):
            self.assertFalse(presence._reachable("192.168.178.60", "36:56:2f:d8:e2:d2"))
            self.assertTrue(presence._reachable("192.168.178.1", "e0:28:6d:7e:07:c9"))
            self.assertFalse(presence._reachable("192.168.178.2", "e0:28:6d:7e:07:c9"))   # other address

    def test_one_reading_for_several_phones(self):
        from phonebackup import winps
        presence._WIN_TABLE.update(t=-9.0, table=None)
        with mock.patch.object(winps, "run", return_value=(0, self.TEXT)) as run:
            presence._win_neighbours()
            presence._win_neighbours()
        self.assertEqual(run.call_count, 1)
        presence._WIN_TABLE.update(t=-9.0, table=None)


class CablePhoneTest(unittest.TestCase):
    LIST = ("USB\\VID_18D1&PID_4EE7\\5A111FDCH0014T\tUSB Composite Device\tUSB\r\n"
            "USB\\VID_18D1&PID_4EE7&MI_01\\6&1A2B&0&0001\tAndroid Composite ADB Interface\tAndroidUsbDeviceClass\r\n"
            "USB\\VID_17EF&PID_A391\\000000\tThinkPad USB-C Dock\tUSB\r\n"
            "USB\\VID_0781&PID_5581\\4C53\tSanDisk Ultra\tDiskDrive\r\n")

    def test_phone_with_only_usb_debugging(self):
        self.assertEqual(adbsetup._wpd_phones(self.LIST), [])
        self.assertEqual(adbsetup._adb_phones(self.LIST), ["Google phone"])

    def test_file_transfer_phone_in_the_full_list(self):
        text = self.LIST + "USB\\VID_18D1&PID_4EE1\\5A111FDCH0014T\tPixel 10 Pro\tWPD\r\n"
        self.assertEqual(adbsetup._wpd_phones(text), ["Pixel 10 Pro"])

    def test_dock_and_drive_are_no_phones(self):
        text = "\r\n".join(self.LIST.splitlines()[2:])
        self.assertEqual(adbsetup._adb_phones(text), [])
        self.assertEqual(adbsetup._wpd_phones(text), [])


if __name__ == "__main__":
    unittest.main()

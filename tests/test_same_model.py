"""Two phones of the same model (user request 2026-11-24: "two Pixel 10 Pro"): the automatic parts
(check-ins, Auto backup, nearby, per-phone settings) tell them apart by their pairing, not by the
model name. No real phone, network or settings."""
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from phonebackup import phoneid, phonelink, presence

try:
    import PySide6  # noqa: F401
    HAVE_QT = True
except ImportError:
    HAVE_QT = False

KAREN, DAVID = "Pixel 10 Pro - Karen", "Pixel 10 Pro - David"
PAIR_K = {"phone_id": "id-karen", "name": "Pixel 10 Pro", "secret": "ab" * 32, "serial": "SER-K"}
PAIR_D = {"phone_id": "id-david", "name": "Pixel 10 Pro", "secret": "cd" * 32, "serial": "SER-D"}


def _backups(root):
    """Two backups of the same model on one drive, each folder knowing its own phone."""
    cfg = {"companion_phones": [PAIR_K, PAIR_D], "phones": {}}
    for key, owner, pair in ((KAREN, "Karen", PAIR_K), (DAVID, "David", PAIR_D)):
        folder = os.path.join(root, owner, "Pixel 10 Pro")
        phoneid.save(folder, phoneid.Record("Pixel 10 Pro", [pair["serial"]], [pair["phone_id"]]))
        cfg["phones"][key] = {"phone": "Pixel 10 Pro", "model": "Pixel 10 Pro", "owner": owner,
                              "destinations": [root], "when": "2026-11-20T10:00", "status": "COMPLETED",
                              "files": 1, "bytes": 1, "folders": ["DCIM/Camera"]}
    return cfg


def _key(e):
    return f"{e['phone']} - {e['owner']}"


class PhoneLinkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        phonelink._CACHE.clear()
        self.save = mock.patch.object(phonelink.config, "save", lambda c: None)
        self.save.start()
        self.cfg = _backups(self.tmp.name)
        self.entries = list(self.cfg["phones"].values())

    def tearDown(self):
        self.save.stop()
        self.tmp.cleanup()

    def _for(self, pid=None, serial=None):
        return [k for k, _e in phonelink.backups_for(self.cfg, self.entries, "Pixel 10 Pro", pid, serial, _key)]

    def test_each_phone_its_own_backup(self):
        self.assertEqual(sorted(self._for()), sorted([KAREN, DAVID]))       # the name alone: both
        self.assertEqual(self._for("id-karen"), [KAREN])
        self.assertEqual(self._for("id-david"), [DAVID])
        self.assertEqual(self._for(serial="SER-D"), [DAVID])                 # over the cable
        self.assertEqual(self._for("id-new-app", "SER-K"), [KAREN])          # app reinstalled: serial decides

    def test_third_phone_of_the_same_model_gets_none(self):
        stranger = {"phone_id": "id-x", "name": "Pixel 10 Pro", "serial": "SER-X"}
        self.cfg["companion_phones"].append(stranger)
        self.assertEqual(self._for("id-x"), [])

    def test_ids_remembered_without_the_drive(self):
        phonelink.ids_of(self.cfg, KAREN, self.cfg["phones"][KAREN])
        self.cfg["phones"][KAREN]["destinations"] = [os.path.join(self.tmp.name, "gone")]
        phonelink._CACHE.clear()
        self.assertEqual(phonelink.ids_of(self.cfg, KAREN, self.cfg["phones"][KAREN]), (["id-karen"], ["SER-K"]))

    def test_pairing_of_each_backup(self):
        self.assertIs(phonelink.pairing_for_backup(self.cfg, KAREN, self.cfg["phones"][KAREN]), PAIR_K)
        self.assertIs(phonelink.pairing_for_backup(self.cfg, DAVID, self.cfg["phones"][DAVID]), PAIR_D)

    def test_one_phone_unchanged(self):
        # the usual case: one phone of this model – found by its name as before
        cfg = {"companion_phones": [PAIR_K], "phones": {KAREN: dict(self.cfg["phones"][KAREN], destinations=[])}}
        e = cfg["phones"][KAREN]
        self.assertEqual([k for k, _e in phonelink.backups_for(cfg, [e], "Pixel 10 Pro", "id-karen", None, _key)],
                         [KAREN])
        self.assertIs(phonelink.pairing_for_backup(cfg, KAREN, e), PAIR_K)


class PresenceTest(unittest.TestCase):
    def test_two_phones_two_wifi_entries(self):
        cfg = {}
        macs = {"192.0.2.9": "aa:bb:cc:dd:ee:01", "192.0.2.10": "aa:bb:cc:dd:ee:02"}
        with mock.patch.object(presence, "mac_of", macs.get), mock.patch.object(presence.config, "save", lambda c: None):
            presence.remember_wifi(cfg, "Pixel 10 Pro", "192.0.2.9", "id-karen")
            presence.remember_wifi(cfg, "Pixel 10 Pro", "192.0.2.10", "id-david")
        self.assertEqual({e["id"]: e["ip"] for e in cfg["presence_wifi"]},
                         {"id-karen": "192.0.2.9", "id-david": "192.0.2.10"})
        with mock.patch.object(presence, "_neighbours", lambda: {}), mock.patch.object(presence, "_poke", lambda ip: None), \
                mock.patch.object(presence, "_reachable", lambda ip, mac: True):
            self.assertEqual(sorted(presence.check_wifi(cfg, wait=0)),
                             [("Pixel 10 Pro", "id-david"), ("Pixel 10 Pro", "id-karen")])

    def test_old_entry_without_id_is_taken_over(self):
        cfg = {"presence_wifi": [{"name": "Pixel 10 Pro", "ip": "192.0.2.9", "mac": "aa:bb:cc:dd:ee:01"}]}
        with mock.patch.object(presence, "mac_of", lambda ip: "aa:bb:cc:dd:ee:05"), \
                mock.patch.object(presence.config, "save", lambda c: None):
            presence.remember_wifi(cfg, "Pixel 10 Pro", "198.51.100.7", "id-karen")
        self.assertEqual(len(cfg["presence_wifi"]), 2)                       # kept as this phone's other network

    def test_scan_and_nearby_keep_both(self):
        cfg = {"companion_phones": [PAIR_K, PAIR_D]}
        with mock.patch.object(presence, "check_app", lambda c: [(PAIR_K, "192.0.2.9:47825", True, True)]), \
                mock.patch.object(presence, "check_wifi", lambda c: [("Pixel 10 Pro", "id-david")]), \
                mock.patch.object(presence, "wifi_ip", lambda c, n, p=None: None), \
                mock.patch.object(presence, "check_bluetooth", lambda names: []):
            found = presence.scan(cfg)
        self.assertEqual([(f["id"], f["how"]) for f in found], [("id-karen", "app"), ("id-david", "wifi")])
        seen = {}
        self.assertEqual(len(presence.keep_seen(seen, found, now=1000)), 2)
        self.assertEqual(len(presence.keep_seen(seen, [found[0]], now=1060)), 2)   # David missed once: kept

    def test_state_per_pairing(self):
        cfg = {}
        with mock.patch.object(presence.config, "save", lambda c: None):
            presence.note_modes(cfg, phonelink.state_key("Pixel 10 Pro", "id-karen"), allow=True)
            presence.auto_started(cfg, phonelink.state_key("Pixel 10 Pro", "id-karen"), now=10_000)
        self.assertEqual(presence.modes(cfg, "id-david"), {})
        self.assertTrue(presence.auto_due(cfg, "id-david", now=10_001))      # Karen's backup does not block David
        self.assertFalse(presence.auto_due(cfg, "id-karen", now=10_001))


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class WindowTest(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name, "APPDATA": self.tmp.name,
                                                "PHONEBACKUP_NO_PRESENCE": "1", "HOME": self.tmp.name})
        self.env.start()
        from PySide6.QtWidgets import QApplication
        from phonebackup import gui
        self.gui = gui
        self.app = QApplication.instance() or QApplication([])
        self.patches = [mock.patch.object(gui.MainWindow, "_adb_poller", lambda s: None),
                        mock.patch.object(gui, "find_adb", lambda cfg: None)]
        for p in self.patches:
            p.start()
        phonelink._CACHE.clear()
        self.w = gui.MainWindow()
        drive = os.path.join(self.tmp.name, "Backup Disk")
        os.makedirs(drive)
        cfg = _backups(drive)
        self.w.cfg["phones"] = cfg["phones"]
        self.w.cfg["companion_phones"] = cfg["companion_phones"]
        for k in (KAREN, DAVID):
            self.w.cfg.setdefault("backup_profiles", {}).setdefault(k, {})["auto"] = True
        # both phone apps allow it (Auto backup needs "Allow without asking", 2026-12-13)
        self.w.cfg["phone_modes"] = {"id-karen": {"a": True, "w": 1, "b": True},
                                     "id-david": {"a": True, "w": 2, "b": False}}

    def tearDown(self):
        self.w._stop.set()
        self.w.close()
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.tmp.cleanup()

    def _hello(self, pair):
        return SimpleNamespace(name="Pixel 10 Pro", entry=pair, mode="auto", homes=1, unrestricted=True,
                               time=time.time(), trusted=True, address=None, version=2, news=None)

    def test_check_in_goes_to_the_right_backup(self):
        w = self.w
        self.assertEqual(w._auto_target("Pixel 10 Pro", "id-karen"), KAREN)
        self.assertEqual(w._auto_target("Pixel 10 Pro", "id-david"), DAVID)
        self.assertIsNone(w._auto_target("Pixel 10 Pro"))                    # the name alone is not enough
        self.assertTrue(w._hello_decide(self._hello(PAIR_K)))
        self.assertEqual(w._auto_pending["id"], "id-karen")
        w._on_hello(self._hello(PAIR_K))
        self.assertEqual(w.cfg["phone_modes"]["id-karen"], {"a": True, "w": 1, "b": True})
        self.assertEqual(w.cfg["phone_modes"]["id-david"], {"a": True, "w": 2, "b": False})   # David's untouched
        w._auto_pending = None
        presence.auto_started(w.cfg, "id-karen")
        self.assertFalse(w._hello_decide(self._hello(PAIR_K)))              # Karen: less than an hour ago
        self.assertTrue(w._hello_decide(self._hello(PAIR_D)))               # David: not blocked by Karen

    def test_v3_check_in_counts_first_short_pause(self):
        # user request 2026-11-24: back up when something is new, not at most once an hour
        w = self.w
        h = self._hello(PAIR_K)
        h.version, h.news = 3, None
        self.assertTrue(w._hello_decide(h))
        self.assertEqual(h.news[1], ["DCIM/Camera"])                       # the phone counts in these folders
        w._on_hello(h)
        self.assertNotIn("id-karen", w.cfg.get("auto_last", {}))            # no pause yet – maybe nothing new
        w._auto_pending = None
        presence.auto_started(w.cfg, "id-karen", now=time.time() - presence.AUTO_MIN_S - 1)
        h2 = self._hello(PAIR_K)
        h2.version, h2.news = 3, None
        self.assertTrue(w._hello_decide(h2))                                # 10 minutes are enough
        w._auto_pending = None
        old = self._hello(PAIR_K)
        old.version, old.news = 2, None
        self.assertFalse(w._hello_decide(old))                              # an older phone app: the hour
        w.cfg["phones"][KAREN]["status"] = "ABORTED"
        h3 = self._hello(PAIR_K)
        h3.version, h3.news = 3, None
        self.assertFalse(w._hello_decide(h3))                               # last backup failed: the hour

    def test_automatic_cable_backup_keeps_usb_debugging(self):
        # user 2026-11-24: plugged in for an update, the automatic backup switched USB debugging off
        gui = self.gui
        src = gui.AdbSource.__new__(gui.AdbSource)
        src.serial, src.link = "SER-K", object()
        self.assertTrue(gui.MainWindow._keep_on_cable(src, True))
        self.assertFalse(gui.MainWindow._keep_on_cable(src, False))      # started by hand: switched off
        src.link = None
        self.assertFalse(gui.MainWindow._keep_on_cable(src, True))       # no phone app = no guard there
        src.link, src.serial = object(), "192.0.2.9:5555"
        self.assertFalse(gui.MainWindow._keep_on_cable(src, True))       # Wireless debugging: switched off

    def test_requirements_per_phone(self):
        w = self.w
        w.cfg["phone_modes"] = {"id-karen": {"a": True, "w": 1, "b": True}}
        reqs_k = w._auto_reqs(KAREN, w.cfg["phones"][KAREN], True)
        reqs_d = w._auto_reqs(DAVID, w.cfg["phones"][DAVID], True)
        self.assertTrue(all(r.ok for r in reqs_k))
        self.assertFalse(next(r for r in reqs_d if r.id == "allow").ok)     # David has not allowed it


if __name__ == "__main__":
    unittest.main()

"""User test 2026-12-20: a backup over the USB cable was cancelled, "Continue backup" was offered – and
did nothing: the cancel had switched USB debugging off on the phone and the program forgot the phone.
Then "another phone is nearby" appeared although a phone was on the cable, and only one of several
nearby phones was shown. No real phone, network or settings."""
import unittest
from unittest import mock

from tests import test_one_click as oc


@unittest.skipUnless(oc.HAVE_QT, "PySide6 not installed")
class CancelKeepsCableTest(unittest.TestCase):
    setUp = oc.OneClickTest.setUp

    def tearDown(self):
        try:
            oc.OneClickTest.tearDown(self)
        except OSError:                  # Windows: a background thread still holds config.json open
            pass

    def _cable(self):
        src = self.gui.AdbSource.__new__(self.gui.AdbSource)
        src.serial, src.link, src.device_name = "SER-K", object(), "Pixel 10 Pro"
        return src

    def test_cable_backup_keeps_usb_debugging(self):
        # user 2026-12-20: cancelled (continue it) and finished (phone gone although the cable was in)
        keep = self.gui.MainWindow._keep_on_cable
        src = self._cable()
        self.assertTrue(keep(src))
        src.link = None
        self.assertFalse(keep(src))                       # no phone app = no guard there
        src.link, src.serial = object(), "192.0.2.9:5555"
        self.assertFalse(keep(src))                       # Wireless debugging: switched off as before

    def _done(self, status):
        w = self.w
        w.source = self._cable()
        w._running_backup = ("Pixel 10 Pro", "Karen", ["DCIM/Camera"], [self.tmp.name])
        w._auto_mode = False
        with mock.patch.object(w, "_finished"), mock.patch.object(w, "_end_adb_session") as end, \
                mock.patch.object(self.gui.lastbackup, "record"), mock.patch.object(self.gui.ui, "last_transfer", None):
            w._backup_done((status, [], [], "EVERYTHING copied correctly"))
        return end

    def test_finished_and_cancelled_cable_backup_stay_connected(self):
        for status in ("COMPLETED", "CANCELLED by user"):
            end = self._done(status)
            end.assert_not_called()                       # no "/done", no debugging off
            self.assertIsNotNone(self.w.source)           # still connected

    def test_no_nearby_box_while_a_phone_is_connected(self):
        w = self.w
        w._nearby = [dict(self.near, name="Pixel 9")]
        w.source = self._cable()
        w._show_nearby()
        self.assertTrue(w.nearby_box.isHidden())
        w.source = None
        w._show_nearby()
        self.assertFalse(w.nearby_box.isHidden())

    def test_every_nearby_phone_is_shown(self):
        w = self.w
        w.source = None
        w._nearby = [dict(self.near), dict(self.near, name="Pixel 9", ask="192.0.2.10:47825"),
                     dict(self.near, name="Galaxy S25", how="wifi", ask=None)]
        with mock.patch.object(w, "_auto_ask_nearby"):       # no automatic asking in the background
            w._show_nearby()
        self.assertIn("Pixel 10 Pro is nearby", w.nearby_label.text())
        shown = [(lab.text(), btn) for lab, btn in w._nearby_rows if not lab.isHidden()]
        self.assertEqual(len(shown), 2)
        self.assertIn("Pixel 9 is nearby", shown[0][0])
        self.assertIn("Galaxy S25 is nearby", shown[1][0])
        self.assertEqual(shown[1][1].text(), "Connect over Wi-Fi instead")
        # the button of the second row asks THAT phone
        with mock.patch.object(self.gui.presence, "send_ask", return_value="asked") as ask:
            shown[0][1].click()
            self._wait(lambda: getattr(w, "_presence_next", None) is not None)    # its thread is done
        self.assertEqual(ask.call_args[0][2], "192.0.2.10:47825")
        self.assertEqual(w._nearby_info_for, "Pixel 9")                           # its answer on its row
        # fewer phones: the extra rows go away
        w._nearby = [dict(self.near)]
        with mock.patch.object(w, "_auto_ask_nearby"):
            w._show_nearby()
        self.assertFalse(any(not lab.isHidden() for lab, _ in w._nearby_rows))

    _wait = oc.OneClickTest._wait


if __name__ == "__main__":
    unittest.main()

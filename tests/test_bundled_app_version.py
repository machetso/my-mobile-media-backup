"""User bug 2026-12-20: the program 0.9.9.4 carried the phone app 0.9.9.3 – every "update" installed
0.9.9.3 again and was offered again and again. The program now reads the version from the app file;
and a release is stopped while the carried app does not have the program's version."""
import tempfile
import unittest
from pathlib import Path

from phonebackup import __version__, apkinfo, companion

APK = Path(__file__).resolve().parent.parent / "assets" / "companion" / "MediaBackup.apk"


@unittest.skipUnless(APK.is_file(), "no phone app file in assets/companion")
class BundledAppVersionTest(unittest.TestCase):
    def test_version_is_read_from_the_app_file(self):
        name, code = apkinfo.apk_version(APK)
        self.assertRegex(name, r"^\d+\.\d+\.\d+(\.\d+)?$")
        self.assertEqual(code, companion.version_code(name))     # the build.gradle.kts formula
        # what the program offers and installs is the file's version, not the program's
        self.assertEqual((companion.APP_VERSION_NAME, companion.APP_VERSION_CODE), (name, code))

    def test_the_same_version_is_never_an_update(self):
        self.assertFalse(companion.app_outdated(companion.APP_VERSION_NAME))

    def test_release_guard_app_file_has_the_program_version(self):
        # FAILS until the phone app of this version is built and copied to assets/companion – on
        # purpose: a release must carry the phone app of the same version (user request 2026-11-17)
        name, _code = apkinfo.apk_version(APK)
        self.assertEqual(name, __version__,
                         f"assets/companion/MediaBackup.apk is the phone app {name}, the program is "
                         f"{__version__}: build the phone app {__version__} and copy it there")


class UnreadableFileTest(unittest.TestCase):
    def test_not_an_app_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.apk"
            p.write_bytes(b"not a zip")
            self.assertIsNone(apkinfo.apk_version(p))
            self.assertIsNone(apkinfo.apk_version(Path(d) / "missing.apk"))
        self.assertIsNone(apkinfo.manifest_version(b"\x00" * 16))


if __name__ == "__main__":
    unittest.main()

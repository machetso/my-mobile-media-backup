"""Language menu: Hebrew and Klingon carry their name in the current language (user request,
asked twice – 2026-12-24)."""
import unittest

from phonebackup import i18n


class MenuNameTest(unittest.TestCase):
    def names(self, code):
        i18n._current = next(l for l in i18n.languages() if l.code == code)
        try:
            return {l.code: i18n.menu_name(l) for l in i18n.languages()}
        finally:
            i18n._current = i18n.ENGLISH

    def test_english(self):
        n = self.names("en")
        self.assertEqual(n["he"], "עברית (Hebrew)")
        self.assertEqual(n["tlh"], "tlhIngan Hol (Klingon)")
        self.assertEqual(n["de"], "Deutsch")

    def test_german(self):
        n = self.names("de")
        self.assertEqual(n["he"], "עברית (Hebräisch)")
        self.assertEqual(n["tlh"], "tlhIngan Hol (Klingonisch)")

    def test_every_language_has_both(self):
        for lang in i18n.languages():
            n = self.names(lang.code)
            for code in ("he", "tlh"):
                if code != lang.code:
                    self.assertRegex(n[code], r"\(.+\)$", (lang.code, code))
            if lang.code in ("he", "tlh"):
                self.assertNotIn("(", n[lang.code])     # its own name needs no explanation


if __name__ == "__main__":
    unittest.main()

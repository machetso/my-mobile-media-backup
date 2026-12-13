"""The buttons of the left column have ONE font size in every language (user 2026-12-10: in German
"Smartphone-Backups" was smaller than the other buttons) – and every word still fits."""
import os
import unittest

try:
    import PySide6  # noqa: F401
    HAVE_QT = True
except ImportError:
    HAVE_QT = False


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class NavFontTest(unittest.TestCase):
    def test_same_font_size_in_every_language(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtGui import QFontMetrics
        from PySide6.QtWidgets import QApplication, QLabel
        from phonebackup import gui, i18n, theme
        app = QApplication.instance() or QApplication([])
        theme.apply(app, theme.STARSHIP)
        before = i18n.current().code
        try:
            for lang in i18n.languages():
                with self.subTest(language=lang.code):
                    i18n.use(lang.code)
                    nav, lower, bottom = gui.frame_menu()
                    frame = theme.LcarsFrame(QLabel(), "x", "0", nav, lower=lower, bottom=bottom)
                    labels = [b.label for b in frame.buttons.values() if b.label.pixmap().isNull()]
                    sizes = {lab.font().pointSizeF() for lab in labels}
                    self.assertEqual(len(sizes), 1, f"{lang.code}: {sorted(sizes)}")
                    room = theme.LcarsFrame.SIDE - 16
                    for lab in labels:
                        widest = max(QFontMetrics(lab.font()).horizontalAdvance(w)
                                     for w in __import__("re").split(r"\s+|(?<=-)", lab.text()) if w)
                        # a word may be wider only when the font is already at the smallest size
                        if widest > room:
                            self.assertLessEqual(lab.font().pointSizeF(), app.font().pointSizeF(),
                                                 f"{lang.code}: {lab.text()!r} does not fit")
                    frame.deleteLater()
        finally:
            i18n.use(before)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""My Mobile Media Backup - start here.

    python smartphone_media_backup.py            graphical interface (needs PySide6)
    python smartphone_media_backup.py --cli      terminal version (no extra packages)
    python smartphone_media_backup.py backup|export|restore|settings   terminal, direct
"""

import sys

if sys.version_info < (3, 8):
    sys.exit("My Mobile Media Backup needs Python 3.8 or newer.")


def run():
    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if not args:
        try:
            from phonebackup import gui
        except ImportError as e:
            if sys.stdin is None:          # the packaged Windows program has no terminal (2026-12-14)
                raise
            print(f"Graphical interface not available ({e}).\n"
                  "Install it with:  pip install PySide6   - starting the terminal version.\n")
        else:
            return gui.main()
    elif sys.stdin is None:                # no terminal: the terminal version cannot ask anything
        from phonebackup import gui
        return gui.main()
    if args and args[0] == "--cli":
        args = args[1:]
    from phonebackup.app import main
    return main(args)


def _startup_failed(exc):
    """The program could not start: a bug report (if the user wants the bug log) and, without a
    terminal, a plain message instead of the packager's technical window (2026-12-14)."""
    path = None
    try:
        from phonebackup import crashlog
        path = crashlog.startup_crash(exc)
    except Exception:  # noqa: BLE001
        pass
    text = (f"My Mobile Media Backup could not start.\n\n{type(exc).__name__}: {exc}\n\n"
            + (f"A bug report was saved:\n{path}" if path else
               "Please start it again. If this happens again, please download the newest version."))
    if sys.platform.startswith("win") and sys.stdin is None:
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, text, "My Mobile Media Backup", 0x10)
            return
        except Exception:  # noqa: BLE001
            pass
    raise exc


if __name__ == "__main__":
    try:
        sys.exit(run())
    except KeyboardInterrupt:
        print("\nBye.")
    except Exception as e:  # noqa: BLE001
        _startup_failed(e)
        sys.exit(1)

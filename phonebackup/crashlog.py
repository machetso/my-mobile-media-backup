"""Bug and crash log (user request 2026-12-14, for the Windows version; optional – asked at the
first start, a setting afterwards). Everything stays on this computer, nothing is sent.

<data dir>/logs/Bug reports/
    Bug report 2026-12-14 15-30-12.txt   one per crash: what happened (traceback + every
                                         thread's stack), the program, the computer, the
                                         settings (no paths, passwords or names), the last
                                         messages of the program, the window stalls
    Bug log.txt                          every error and warning the program showed, with time
                                         and what it was doing (rotated at 2 MB)
    Hard crashes.txt                     Python's faulthandler: a crash inside Qt / Windows
                                         (no Python exception) still leaves its stacks here

Personal details are taken out of every text that is written: the home folder becomes "~",
the Windows user name and the owner names become "<name>".
No Qt at import time (the startup crash must be written even without PySide6).
"""

import faulthandler
import os
import platform
import re
import sys
import threading
import time
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path

KEY = "bug_log"                 # settings: None = not asked yet, True / False
KEEP_REPORTS = 30
LOG_MAX = 2 * 1024 * 1024
STARTED = time.time()

_recent = deque(maxlen=300)     # (time, level, text) – the last messages of the program
_context = None                 # f() -> {name: value}: what the window is doing (gui sets it)
_cfg = None
_fault_file = None
_installed = False
_lock = threading.Lock()
_writing = threading.local()      # this thread is writing a report right now


def log_dir():
    from .adbdownload import data_dir
    return Path(data_dir()) / "logs" / "Bug reports"


def wanted(cfg):
    return bool((cfg or {}).get(KEY))


def asked(cfg):
    return (cfg or {}).get(KEY) is not None


# ------------------------------------------------------------------ personal details out

def _private_words(cfg):
    words = set()
    for k in ("USERNAME", "USER", "LOGNAME"):
        v = os.environ.get(k)
        if v and len(v) > 2:
            words.add(v)
    cfg = cfg or {}
    if cfg.get("owner"):
        words.add(str(cfg["owner"]))
    for e in (cfg.get("phones") or {}).values():
        if isinstance(e, dict) and e.get("owner"):
            words.add(str(e["owner"]))
    return sorted((w for w in words if len(w.strip()) > 1), key=len, reverse=True)


def scrub(text, cfg=None):
    """Home folder → '~', user and owner names → '<name>' (case ignored)."""
    text = str(text)
    home = str(Path.home())
    for h in {home, home.replace("\\", "/"), home.replace("/", "\\")}:
        if len(h) > 3:
            text = re.sub(re.escape(h), "~", text, flags=re.IGNORECASE)
    for w in _private_words(cfg if cfg is not None else _cfg):
        text = re.sub(r"(?<![A-Za-z0-9])" + re.escape(w) + r"(?![A-Za-z0-9])", "<name>", text,
                      flags=re.IGNORECASE)
    return text


# ------------------------------------------------------------------ facts about the computer

def _memory():
    """(total, free) bytes or None."""
    try:
        if sys.platform.startswith("win"):
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MS()
            m.dwLength = ctypes.sizeof(MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return m.ullTotalPhys, m.ullAvailPhys
        elif Path("/proc/meminfo").is_file():
            vals = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                k, _, v = line.partition(":")
                vals[k] = int(v.split()[0]) * 1024
            return vals.get("MemTotal"), vals.get("MemAvailable")
    except Exception:  # noqa: BLE001
        pass
    return None


def _own_memory():
    try:
        if sys.platform.startswith("win"):
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]
            c = PMC()
            c.cb = ctypes.sizeof(PMC)
            k = ctypes.windll.kernel32
            if ctypes.windll.psapi.GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(c), c.cb):
                return c.WorkingSetSize
        else:
            import resource
            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    except Exception:  # noqa: BLE001
        pass
    return None


def _size(n):
    if n is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return str(n)


def _qt_facts():
    out = []
    try:
        import PySide6
        from PySide6 import QtCore
        out.append(("PySide6 / Qt", f"{PySide6.__version__} / {QtCore.qVersion()}"))
        from PySide6.QtGui import QGuiApplication
        app = QGuiApplication.instance()
        if app is not None:
            out.append(("Qt platform", app.platformName()))
            for i, s in enumerate(app.screens(), 1):
                g = s.geometry()
                out.append((f"Screen {i}", f"{g.width()}×{g.height()}, scale {s.devicePixelRatio():g}, "
                                           f"{s.logicalDotsPerInch():.0f} dpi, {s.refreshRate():.0f} Hz"))
            try:
                out.append(("Style", app.style().name()))
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        out.append(("PySide6 / Qt", "not available"))
    return out


def computer_facts():
    from . import __version__
    rows = [("Program", f"My Mobile Media Backup {__version__}"),
            ("Packaged program", "yes" if getattr(sys, "frozen", False) else "no (started from the source code)"),
            ("Program file", scrub(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(sys.argv[0]))),
            ("Started", datetime.fromtimestamp(STARTED).strftime("%Y-%m-%d %H:%M:%S")),
            ("Running for", f"{int(time.time() - STARTED)} s"),
            ("Operating system", platform.platform())]
    if sys.platform.startswith("win"):
        rel, ver, sp, ptype = platform.win32_ver()
        ed = getattr(platform, "win32_edition", lambda: "")() or ""
        rows.append(("Windows", f"{rel} {ed} – version {ver} {sp} ({ptype})".strip()))
    rows += [("Architecture", f"{platform.machine()} ({'64' if sys.maxsize > 2 ** 32 else '32'}-bit Python)"),
             ("Processor", platform.processor() or "?"),
             ("CPU cores", str(os.cpu_count())),
             ("Python", sys.version.replace("\n", " "))]
    mem = _memory()
    if mem:
        rows.append(("Memory (RAM)", f"{_size(mem[0])} in all, {_size(mem[1])} free"))
    rows.append(("Memory used by the program", _size(_own_memory())))
    try:
        import shutil
        du = shutil.disk_usage(log_dir().anchor or "/")
        rows.append(("Free space on the program's drive", f"{_size(du.free)} of {_size(du.total)}"))
    except OSError:
        pass
    try:
        import locale
        rows.append(("System language / encoding", f"{locale.getlocale()} / {locale.getpreferredencoding(False)}"))
    except Exception:  # noqa: BLE001
        pass
    rows.append(("Time zone", f"{time.strftime('%Z')} (UTC{time.strftime('%z')})"))
    rows.append(("Threads running", ", ".join(sorted(t.name for t in threading.enumerate()))))
    rows += _qt_facts()
    return rows


def settings_facts(cfg):
    """The settings that tell how the program is used – no paths, no names, no passwords."""
    cfg = cfg or {}
    rows = []
    try:
        from . import i18n
        rows.append(("Program language", f"{i18n.current().code} (chosen: {cfg.get('language') or 'system'})"))
    except Exception:  # noqa: BLE001
        pass
    for k in ("connection_mode", "fsync", "keep_awake", "update_check", "export_mode", "gdrive_export_mode",
              "keep_structure", "create_all_month_folders", "companion_auto", "show_log"):
        if k in cfg:
            rows.append((k, str(cfg[k])))
    rows += [("Phones in the list", str(len(cfg.get("phones") or {}))),
             ("Backup drives known", str(len(cfg.get("destinations") or []))),
             ("Safety copy drives known", str(len(cfg.get("export_targets") or []))),
             ("Paired phone apps", str(len(cfg.get("companion_phones") or {}))),
             ("Phones with automatic backup", str(len(cfg.get("auto_phones") or []))),
             ("adb", "own path" if cfg.get("adb_path") else "automatic")]
    return rows


# ------------------------------------------------------------------ writing

def _write(path, text, append=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a" if append else "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _table(rows):
    w = max((len(k) for k, _v in rows), default=0)
    return "\n".join(f"  {k.ljust(w)}  {v}" for k, v in rows)


def _prune():
    try:
        reports = sorted(log_dir().glob("Bug report *.txt"))
        for old in reports[:-KEEP_REPORTS]:
            old.unlink()
    except OSError:
        pass


def write_report(what, exc=None, thread_name=None):
    """A full bug report; returns its path (None if it could not be written)."""
    if getattr(_writing, "on", False):
        # an error while this thread writes a report (e.g. from garbage collection): no report in the
        # report – the lock is not taken twice (it waited for itself, 2026-12-26)
        return None
    _writing.on = True
    try:
        return _write_report(what, exc, thread_name)
    finally:
        _writing.on = False


def _write_report(what, exc, thread_name):
    with _lock:
        now = datetime.now()
        parts = [f"My Mobile Media Backup – bug report {now:%Y-%m-%d %H:%M:%S}",
                 "This file stays on this computer. Home folder, user and owner names are replaced.",
                 "", "WHAT HAPPENED", "  " + what]
        if thread_name:
            parts.append(f"  in the thread: {thread_name}")
        if exc is not None:
            parts += ["", "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()]
        ctx = {}
        if _context:
            try:
                ctx = dict(_context() or {})
            except Exception as e:  # noqa: BLE001
                ctx = {"(could not be read)": repr(e)}
        if ctx:
            parts += ["", "WHAT THE PROGRAM WAS DOING", _table([(k, str(v)) for k, v in ctx.items()])]
        parts += ["", "THE PROGRAM AND THE COMPUTER", _table(computer_facts()),
                  "", "SETTINGS (no paths, names or passwords)", _table(settings_facts(_cfg))]
        parts += ["", "EVERY THREAD AT THAT MOMENT"]
        names = {t.ident: t.name for t in threading.enumerate()}
        for ident, frame in sys._current_frames().items():   # noqa: SLF001 - diagnosis
            parts.append(f"--- {names.get(ident, ident)}")
            parts.append("".join(traceback.format_stack(frame)).rstrip())
        parts += ["", f"THE LAST {len(_recent)} MESSAGES OF THE PROGRAM"]
        parts += [f"  {t:%H:%M:%S} {lvl:5} {msg}" for t, lvl, msg in list(_recent)]
        try:
            from .adbdownload import data_dir
            stalls = Path(data_dir()) / "logs" / "Window stalls.txt"
            if stalls.is_file():
                tail = stalls.read_text(encoding="utf-8", errors="replace")[-6000:]
                parts += ["", "WINDOW STALLS (end of the file)", tail]
        except OSError:
            pass
        text = scrub("\n".join(parts) + "\n")
        path = log_dir() / f"Bug report {now:%Y-%m-%d %H-%M-%S}.txt"
        n = 2
        while path.exists():
            path = log_dir() / f"Bug report {now:%Y-%m-%d %H-%M-%S} ({n}).txt"
            n += 1
        try:
            _write(path, text)
        except OSError:
            return None
        _prune()
        return path


def _log_line(level, msg):
    _recent.append((datetime.now(), level, scrub(msg)))
    if level not in ("warn", "error"):
        return
    try:
        p = log_dir() / "Bug log.txt"
        if p.exists() and p.stat().st_size > LOG_MAX:
            os.replace(p, p.with_name("Bug log (older).txt"))
        doing = ""
        if _context:
            try:
                c = _context() or {}
                doing = f" [{c.get('Job') or c.get('Page') or ''}]" if (c.get("Job") or c.get("Page")) else ""
            except Exception:  # noqa: BLE001
                pass
        _write(p, f"{datetime.now():%Y-%m-%d %H:%M:%S} {level.upper():5}{doing} {scrub(msg)}\n", append=True)
    except OSError:
        pass


# ------------------------------------------------------------------ switching on / off

_on_crash = None        # f(path) – the window shows a message (set by the GUI)


def _excepthook(etype, exc, tb):
    if exc is None:
        exc = etype()
    if exc.__traceback__ is None:
        exc = exc.with_traceback(tb)
    if issubclass(etype, KeyboardInterrupt):
        return sys.__excepthook__(etype, exc, tb)
    path = write_report(f"Unhandled error: {etype.__name__}: {exc}", exc, threading.current_thread().name)
    if sys.stderr is not None:
        traceback.print_exception(etype, exc, tb)
    if _on_crash and path:
        try:
            _on_crash(path)
        except Exception:  # noqa: BLE001
            pass


def _thread_hook(args):
    if args.exc_type is SystemExit:
        return
    exc = args.exc_value if args.exc_value is not None else args.exc_type()
    write_report(f"Unhandled error in a background thread: {args.exc_type.__name__}: {exc}", exc,
                 args.thread.name if args.thread else None)


def _qt_handler(mode, context, message):
    try:
        from PySide6.QtCore import QtMsgType
        level = {QtMsgType.QtWarningMsg: "warn", QtMsgType.QtCriticalMsg: "error",
                 QtMsgType.QtFatalMsg: "error"}.get(mode, "info")
        where = f" ({context.file}:{context.line})" if getattr(context, "file", None) else ""
        _log_line(level, f"Qt: {message}{where}")
        if mode == QtMsgType.QtFatalMsg:
            write_report(f"Qt fatal error: {message}")
    except Exception:  # noqa: BLE001
        pass


def install(cfg, context=None, on_crash=None, qt=True):
    """Switch the bug log on (call only when the user wants it)."""
    global _installed, _context, _cfg, _on_crash, _fault_file
    _cfg, _context, _on_crash = cfg, context or _context, on_crash or _on_crash
    if _installed:
        return
    from . import ui
    ui.listeners.append(_log_line)
    sys.excepthook = _excepthook
    threading.excepthook = _thread_hook
    try:
        log_dir().mkdir(parents=True, exist_ok=True)
        _fault_file = open(log_dir() / "Hard crashes.txt", "a", encoding="utf-8")
        _fault_file.write(f"\n=== started {datetime.now():%Y-%m-%d %H:%M:%S} ===\n")
        _fault_file.flush()
        faulthandler.enable(_fault_file, all_threads=True)
    except OSError:
        _fault_file = None
    if qt:
        try:
            from PySide6.QtCore import qInstallMessageHandler
            qInstallMessageHandler(_qt_handler)
        except Exception:  # noqa: BLE001
            pass
    _installed = True


def uninstall():
    global _installed, _fault_file
    if not _installed:
        return
    from . import ui
    if _log_line in ui.listeners:
        ui.listeners.remove(_log_line)
    sys.excepthook = sys.__excepthook__
    threading.excepthook = threading.__excepthook__
    try:
        faulthandler.disable()
        if _fault_file:
            _fault_file.close()
    except Exception:  # noqa: BLE001
        pass
    _fault_file = None
    try:
        from PySide6.QtCore import qInstallMessageHandler
        qInstallMessageHandler(None)
    except Exception:  # noqa: BLE001
        pass
    _installed = False


def startup_crash(exc):
    """A crash before the window exists (smartphone_media_backup.py): written when the settings
    say so. Returns the path or None."""
    global _cfg
    try:
        from . import config
        cfg = config.load()
    except Exception:  # noqa: BLE001
        return None
    if not wanted(cfg):
        return None
    _cfg = cfg
    return write_report(f"The program could not start: {type(exc).__name__}: {exc}", exc)

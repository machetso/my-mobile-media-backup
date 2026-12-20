"""Keep the computer awake while a job runs.

The computer's power settings are NOT changed. Instead the operating system is told
"a backup is running" for as long as the job takes, and everything returns to normal
automatically when the job ends - even if the program crashes or is killed.

* Linux: a logind inhibitor (systemd-inhibit) blocks suspend/hibernate, closing the laptop
  lid and a normal shutdown/reboot. In addition the desktop's own idle timer is paused via
  D-Bus (org.freedesktop.ScreenSaver.Inhibit, plus org.freedesktop.PowerManagement.Inhibit
  where it exists). This second part is essential: desktops like COSMIC suspend after idle
  by running "systemctl suspend" as the user, and logind lets a user override their own block
  inhibitors - only the desktop idle inhibit stops that. While it is held the screen stays on.
  The D-Bus inhibit is tied to our connection, so it also ends if the program dies.
* Windows: SetThreadExecutionState(ES_SYSTEM_REQUIRED) prevents sleep due to inactivity, and a
  power request (PowerCreateRequest, process-wide, visible in "powercfg /requests") does the
  same; the screen may still switch off – except with Modern Standby (S0 Low Power Idle), where
  screen off = standby: there the screen is kept on during the job. The GUI additionally registers a shutdown-block reason,
  so Windows asks before shutting down. Closing the lid and pressing the power button still
  follow the Windows power settings.
* Drives (all systems): the power setting "Turn off hard disk after …" switches a drive off
  that has not been written for a while – during a long phase on the phone (listing, checking)
  the backup drive can be idle that long (user 2026-12-20). The drives of the job get a tiny
  file written, flushed and deleted every minute; nothing stays on the drive.

Usage:
    with KeepAwake("Backup"):
        ...
"""

import os
import shutil
import subprocess
import sys
import threading

from .i18n import tr

# sent to the operating system (logind / D-Bus / Windows), not translated
WHY = "My Mobile Media Backup is copying files - do not sleep or shut down"
WHO = "My Mobile Media Backup"

# Windows SetThreadExecutionState flags
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
ES_AWAYMODE_REQUIRED = 0x00000040
# PowerSetRequest types
POWER_REQUEST_SYSTEM_REQUIRED = 1
POWER_REQUEST_DISPLAY_REQUIRED = 0
POWER_REQUEST_AWAYMODE_REQUIRED = 2
DISK_BEAT_S = 60          # Windows' shortest "turn off hard disk after" is 1 minute; usual: 20
DISK_BEAT_NAME = ".mmmb-keep-drive-awake.tmp"


class KeepAwake:
    """Context manager. `active` tells whether the protection really works, `how` describes it."""

    def __init__(self, what="Job", enabled=True, disks=None):
        """disks: folders on the drives the job writes to – kept from switching off."""
        self.what = what
        self.enabled = enabled
        self.active = False
        self.how = tr("disabled in the settings")
        self._proc = None
        self._idle = []           # held desktop idle inhibits: (uninhibit function, objects to keep)
        self._request = None      # Windows power request handle
        self.disks = [str(d) for d in (disks or []) if d]
        self._disk_stop = threading.Event()
        self._disk_thread = None

    # ------------------------------------------------------------------ public
    def __enter__(self):
        if self.enabled:
            try:
                if sys.platform.startswith("win"):
                    self._start_windows()
                elif sys.platform.startswith("linux"):
                    self._start_linux()
                else:
                    self.how = tr("not supported on this system")
            except Exception as e:  # noqa: BLE001 - never let this stop a backup
                self.active = False
                self.how = tr("not possible (%s)", e)
            if self.disks:
                self._start_disks()
        return self

    def __exit__(self, *exc):
        self.release()
        return False

    def release(self):
        self._release_idle()
        self._stop_disks()
        self._clear_request()
        if not self.active:
            return
        self.active = False
        if sys.platform.startswith("win"):
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
        elif self._proc is not None:
            try:
                self._proc.stdin.close()
                self._proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    self._proc.kill()
                except Exception:  # noqa: BLE001
                    pass
            self._proc = None

    def message(self):
        if self.active:
            what = tr(self.what)                       # "Backup", "Export", … (English keys)
            # English only: "while the backup runs". Not for a translation that happens to be the
            # same word (German "Backup" became "solange backup läuft" – user 2026-12-20).
            from .i18n import current
            what = what.lower() if current().code == "en" else what
            return tr("Standby/shutdown blocked while the %s runs (%s).", what, self.how)
        return tr("Could not keep the computer awake: %s. Make sure it does not go to standby.",
                  self.how)

    # ------------------------------------------------------------------ platforms
    def _start_windows(self):
        import ctypes
        # Per thread: must be called from the thread that does the work (the GUI worker / CLI).
        # Modern Standby (S0 Low Power Idle, most laptops since ~2020): Windows goes to standby as
        # soon as the screen switches off, and "system required" is not honoured then (user
        # 2026-12-20: a backup broke off by standby). There only a screen kept on prevents it.
        self.modern_standby = windows_modern_standby()
        screen = ES_DISPLAY_REQUIRED if self.modern_standby else 0
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED | screen
        if not ctypes.windll.kernel32.SetThreadExecutionState(flags):
            # Away mode is not available on every edition (never with Modern Standby) - without it.
            if not ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | screen):
                raise OSError("SetThreadExecutionState failed")
        self.active = True
        self.how = (tr("Windows sleep timer paused; this computer uses Modern Standby (standby as soon "
                       "as the screen switches off), so the screen stays on")
                    if self.modern_standby else tr("Windows sleep timer paused"))
        try:
            self._request = _windows_power_request(display=self.modern_standby)
        except Exception:  # noqa: BLE001 - the execution state above already works
            self._request = None

    def _clear_request(self):
        h, self._request = self._request, None
        if h is None:
            return
        try:
            import ctypes
            k = ctypes.windll.kernel32
            for kind in (POWER_REQUEST_SYSTEM_REQUIRED, POWER_REQUEST_AWAYMODE_REQUIRED,
                         POWER_REQUEST_DISPLAY_REQUIRED):
                k.PowerClearRequest(ctypes.c_void_p(h), kind)
            k.CloseHandle(ctypes.c_void_p(h))
        except Exception:  # noqa: BLE001
            pass

    # ---- drives: "turn off hard disk after …"
    def _start_disks(self):
        self._disk_beat()                     # at once: a drive that is already asleep wakes now
        self._disk_thread = threading.Thread(target=self._disk_loop, daemon=True,
                                             name="keep-drives-awake")
        self._disk_thread.start()
        self.how += "; " + trp_drives(len(self.disks))

    def _disk_loop(self):
        while not self._disk_stop.wait(DISK_BEAT_S):
            self._disk_beat()

    def _disk_beat(self):
        for d in self.disks:
            disk_beat(d)

    def _stop_disks(self):
        self._disk_stop.set()
        t, self._disk_thread = self._disk_thread, None
        if t is not None:
            t.join(timeout=5)

    def _start_linux(self):
        idle = self._inhibit_desktop_idle()
        self._start_logind()
        if idle:
            self.how = (self.how + "; " if self.active else "") + tr("desktop idle timer paused (%s)", idle)
            self.active = True
        elif self.active:
            self.how += "; " + tr("desktop idle timer NOT paused (no D-Bus idle inhibit available)")

    def _start_logind(self):
        exe = shutil.which("systemd-inhibit")
        if not exe:
            self.how = tr("%s not found", "systemd-inhibit")
            return
        # Try the full set first; fall back to sleep/idle only if the system refuses some of it.
        for what in ("sleep:idle:handle-lid-switch:shutdown", "sleep:idle"):
            cmd = [exe, f"--what={what}", f"--who={WHO}", f"--why={WHY}", "--mode=block",
                   # The child waits on a pipe that only we hold open: closing it (or our
                   # death) ends it, and logind releases the inhibitor with the process.
                   "sh", "-c", "read _ignored"]
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE)
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                self._proc = proc
                self.active = True
                parts = {"sleep": tr("standby"), "idle": tr("idle suspend"),
                         "handle-lid-switch": tr("lid close"), "shutdown": tr("shutdown")}
                self.how = tr("blocked: %s", ", ".join(parts[p] for p in what.split(":")))
                return
            err = (proc.stderr.read() or b"").decode(errors="replace").strip()
            self.how = err or tr("%s exited with code %d", "systemd-inhibit", proc.returncode)


    # ---- desktop idle timer (D-Bus session bus)
    _IDLE_SERVICES = [("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver",
                       "org.freedesktop.ScreenSaver"),
                      ("org.freedesktop.PowerManagement", "/org/freedesktop/PowerManagement/Inhibit",
                       "org.freedesktop.PowerManagement.Inhibit")]

    def _inhibit_desktop_idle(self):
        """Returns a short description of what was inhibited, or "" if nothing worked."""
        # GUI: Qt's own D-Bus connection. Terminal: dbus-python if installed, else QtDBus anyway.
        backends = ([_qt_dbus_inhibit] if _qt_app_running() else []) + [_py_dbus_inhibit, _qt_dbus_inhibit]
        names = []
        for service, path, iface in self._IDLE_SERVICES:
            held = None
            for backend in backends:
                try:
                    held = backend(service, path, iface)
                except Exception:  # noqa: BLE001 - service missing, no session bus, ...
                    held = None
                if held is not None:
                    break
            if held is not None:
                self._idle.append(held)
                names.append(service.rsplit(".", 1)[-1])
        return ", ".join(names)

    def _release_idle(self):
        while self._idle:
            uninhibit, _keep = self._idle.pop()
            try:
                uninhibit()
            except Exception:  # noqa: BLE001
                pass


def _qt_app_running():
    try:
        from PySide6.QtCore import QCoreApplication
    except ImportError:
        return False
    return QCoreApplication.instance() is not None


def _qt_dbus_inhibit(service, path, iface):
    """Inhibit via PySide6 QtDBus (GUI). Returns (uninhibit function, objects to keep) or None."""
    from PySide6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage
    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return None
    proxy = QDBusInterface(service, path, iface, bus)
    if not proxy.isValid():
        return None
    reply = proxy.call("Inhibit", WHO, WHY)
    if reply.type() != QDBusMessage.ReplyMessage or not reply.arguments():
        return None
    cookie = int(reply.arguments()[0])
    return (lambda: proxy.call("UnInhibit", cookie)), proxy


def _py_dbus_inhibit(service, path, iface):
    """Inhibit via dbus-python (terminal version), if it is installed."""
    try:
        import dbus  # type: ignore
    except ImportError:
        return None
    bus = dbus.SessionBus()
    proxy = dbus.Interface(bus.get_object(service, path), iface)
    cookie = proxy.Inhibit(WHO, WHY)
    return (lambda: proxy.UnInhibit(cookie)), (bus, proxy)


def trp_drives(n):
    from .i18n import trp
    return trp("%d backup drive kept from switching off", "%d backup drives kept from switching off", n, n)


def disk_beat(folder):
    """Write a tiny file into `folder`, push it to the drive and delete it again. A missing or
    read-only folder is skipped – the job itself reports such problems."""
    if not os.path.isdir(folder):
        return False
    path = os.path.join(folder, DISK_BEAT_NAME)
    try:
        with open(path, "wb") as f:
            f.write(b"1")
            f.flush()
            os.fsync(f.fileno())
        return True
    except OSError:
        return False
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def windows_modern_standby():
    """True if this Windows computer uses Modern Standby (S0 Low Power Idle, "AoAc"): read from
    CallNtPowerInformation(SystemPowerCapabilities). False if unknown."""
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes
        buf = ctypes.create_string_buffer(256)       # SYSTEM_POWER_CAPABILITIES (~76 bytes)
        status = ctypes.windll.powrprof.CallNtPowerInformation(4, None, 0, buf, ctypes.sizeof(buf))
        if status != 0:
            return False
        # BOOLEAN fields in order: PowerButtonPresent, SleepButtonPresent, LidPresent, SystemS1–S5,
        # HiberFilePresent, FullWake, VideoDimPresent, ApmPresent, UpsPresent, ThermalControl,
        # ProcessorThrottle, ProcessorMinThrottle, ProcessorMaxThrottle, FastSystemS4, Hiberboot,
        # WakeAlarmPresent, AoAc (byte 20)
        return buf.raw[20] != 0
    except Exception:  # noqa: BLE001
        return False


def _windows_power_request(display=False):
    """Process-wide "system required" + "away mode" (+ "display required" with Modern Standby)
    power request (PowerCreateRequest). Returns the handle or None."""
    import ctypes
    from ctypes import wintypes

    class _Detailed(ctypes.Structure):
        _fields_ = [("LocalizedReasonModule", wintypes.HMODULE), ("LocalizedReasonId", wintypes.ULONG),
                    ("ReasonStringCount", wintypes.ULONG), ("ReasonStrings", ctypes.POINTER(wintypes.LPWSTR))]

    class _Reason(ctypes.Union):
        _fields_ = [("Detailed", _Detailed), ("SimpleReasonString", wintypes.LPWSTR)]

    class REASON_CONTEXT(ctypes.Structure):
        _fields_ = [("Version", wintypes.ULONG), ("Flags", wintypes.DWORD), ("Reason", _Reason)]

    k = ctypes.windll.kernel32
    k.PowerCreateRequest.restype = wintypes.HANDLE
    k.PowerCreateRequest.argtypes = [ctypes.POINTER(REASON_CONTEXT)]
    k.PowerSetRequest.argtypes = [wintypes.HANDLE, ctypes.c_int]
    k.PowerSetRequest.restype = wintypes.BOOL
    ctx = REASON_CONTEXT()
    ctx.Version = 0                           # POWER_REQUEST_CONTEXT_VERSION
    ctx.Flags = 0x1                           # POWER_REQUEST_CONTEXT_SIMPLE_STRING
    ctx.Reason.SimpleReasonString = WHY
    h = k.PowerCreateRequest(ctypes.byref(ctx))
    if not h or h == ctypes.c_void_p(-1).value:
        return None
    if not k.PowerSetRequest(h, POWER_REQUEST_SYSTEM_REQUIRED):
        k.CloseHandle(h)
        return None
    k.PowerSetRequest(h, POWER_REQUEST_AWAYMODE_REQUIRED)   # not on every edition – optional
    if display:
        k.PowerSetRequest(h, POWER_REQUEST_DISPLAY_REQUIRED)
    return h


# ---------------------------------------------------------------------- Windows shutdown dialog

def windows_block_shutdown(hwnd, block):
    """GUI only: show a reason in the Windows 'apps are preventing shutdown' screen."""
    if not sys.platform.startswith("win") or not hwnd:
        return
    try:
        import ctypes
        user32 = ctypes.windll.user32
        if block:
            user32.ShutdownBlockReasonCreate(ctypes.c_void_p(int(hwnd)), ctypes.c_wchar_p(WHY))
        else:
            user32.ShutdownBlockReasonDestroy(ctypes.c_void_p(int(hwnd)))
    except Exception:  # noqa: BLE001
        pass

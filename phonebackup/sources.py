"""Where the files come from.

1. AdbSource          - preferred: fast, available ~1-2 s after plugging in, hashes on the phone.
2. Fallback (MTP):
   - Linux:   GvfsSource (phone mounted by GNOME/gvfs, mounted automatically via `gio`)
   - Windows: WindowsMtpSource (Explorer shell via pywin32)
3. FolderSource       - any folder you type in (card reader, manual mount, test data).
"""

import os
import queue
import re
import shutil
import subprocess
import tempfile
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import phoneguard, ui
from .i18n import tr, N_
from .copier import CHUNK, file_chunks, sha256_file

PHONE_ROOT = "/sdcard"
_NO_WINDOW = 0x08000000 if sys.platform.startswith("win") else 0  # CREATE_NO_WINDOW


@dataclass
class SourceFile:
    rel: str        # path relative to the phone storage root, e.g. "DCIM/Camera/PXL_2026.jpg"
    size: int
    mtime: int
    key: str = ""   # unique id in the backup database (imports: "import:<folder>/<rel>")

    @property
    def source_key(self):
        return self.key or self.rel

    @property
    def name(self):
        return PurePosixPath(self.rel).name


def _hidden(rel):
    return any(part.startswith(".") for part in PurePosixPath(rel).parts)


def _q(s):
    """Quote for the phone's shell."""
    return "'" + s.replace("'", "'\\''") + "'"


# =========================================================================== ADB

def find_adb(cfg):
    exe = "adb.exe" if sys.platform.startswith("win") else "adb"
    if getattr(sys, "frozen", False):       # packaged program: look next to the .exe / binary
        here = Path(sys.executable).resolve().parent
    else:
        here = Path(__file__).resolve().parent.parent
    from .adbdownload import installed_adb
    candidates = [cfg.get("adb_path"), shutil.which("adb"),
                  str(here / "platform-tools" / exe),
                  installed_adb(),                      # downloaded via Settings → Download ADB
                  str(Path.home() / "platform-tools" / exe)]
    if sys.platform.startswith("win"):
        la = os.environ.get("LOCALAPPDATA", "")
        candidates.append(os.path.join(la, "Android", "Sdk", "platform-tools", exe))
    else:
        candidates.append(str(Path.home() / "Android" / "Sdk" / "platform-tools" / exe))
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def _run(args, timeout=30):
    if _is_adb_call(args):
        ensure_adb_server(args[0])
    return subprocess.run(args, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)


# ---- Windows: start the adb server ourselves (user test 2026-12-20). Before an adb command, adb
# connects to its server at 127.0.0.1:5037 and starts the server only when that connection is
# refused. On some Windows computers a connection to a closed local port is not refused but hangs –
# then every adb command waits for ever and the server is never started. So the program looks at
# the port itself, with a short timeout, and starts "adb server nodaemon" in the background.
try:                                     # adb's own setting for another port
    ADB_PORT = int(os.environ.get("ANDROID_ADB_SERVER_PORT") or 5037)
except ValueError:
    ADB_PORT = 5037
_server_ok = [0.0]                       # time of the last successful check
_server_failed = [-1e9]                  # time the server last did not come up
_server_lock = threading.Lock()


def _is_adb_call(args):
    return (sys.platform.startswith("win") and len(args) > 1
            and str(args[0]).replace("\\", "/").rsplit("/", 1)[-1].lower() == "adb.exe"
            and args[1] not in ("server", "kill-server", "version", "start-server"))


def _adb_server_answers(timeout=0.5):
    import socket
    try:
        with socket.create_connection(("127.0.0.1", ADB_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def ensure_adb_server(adb, wait=10.0):
    """Windows: make sure the adb server runs (checked at most every 5 s). True if it answers."""
    if not sys.platform.startswith("win"):
        return True
    with _server_lock:
        if time.monotonic() - _server_ok[0] < 5:
            return True
        if time.monotonic() - _server_failed[0] < 30:   # did not come up: not every command waits again
            return False
        if not _adb_server_answers():
            try:
                subprocess.Popen([adb, "server", "nodaemon"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                                 creationflags=_NO_WINDOW | 0x00000200)  # CREATE_NEW_PROCESS_GROUP
            except OSError:
                _server_failed[0] = time.monotonic()
                return False
            deadline = time.monotonic() + wait
            while not _adb_server_answers():
                if time.monotonic() > deadline:
                    _server_failed[0] = time.monotonic()
                    return False
                time.sleep(0.3)
        _server_ok[0] = time.monotonic()
        return True


class LfRestore:
    """Undo Windows' line-end conversion in the output of `adb shell -T` (user test 2026-12-20:
    every file came about 0.3 % too big and was rejected – adb on Windows writes every LF byte of
    the phone's output as CR LF). The conversion is the same for every byte, so it can be undone
    exactly: every CR LF becomes LF again (a real CR LF arrives as CR CR LF and stays CR LF). A CR
    at the end of a chunk waits for the next chunk. The SHA-256 check of every file stays."""

    def __init__(self):
        self._cr = b""

    def feed(self, data):
        data = self._cr + data
        if data.endswith(b"\r"):
            self._cr, data = b"\r", data[:-1]
        else:
            self._cr = b""
        return data.replace(b"\r\n", b"\n")

    def end(self):
        rest, self._cr = self._cr, b""
        return rest


class AdbStalled(OSError):
    """No data from the phone over ADB for STALL_S seconds (user test 2026-12-20: the backup waited
    45 minutes on one photo, and Cancel did nothing): the backup stops instead of hanging."""
    abort_backup = True


def adb_devices(adb):
    out = _run([adb, "devices"], timeout=15).stdout.decode("utf-8", "replace")
    devs = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            devs.append((parts[0], parts[1]))
    return devs


class AdbSource:
    supports_phone_hash = True
    originals = True               # the files as they are, location included (location.py)
    STALL_S = 45                   # no byte from the phone this long = the connection hangs
    READ = 256 * 1024              # read in big pieces: Windows' pipe gave 4 KB (12 instead of 25 MB/s)

    def __init__(self, adb, serial):
        self.adb = adb
        self.serial = serial
        model = self.shell("getprop ro.product.model").strip()
        self.manufacturer = self.shell("getprop ro.product.manufacturer").strip()
        self.device_name = model or serial
        self.android = self.shell("getprop ro.build.version.release").strip()
        # the phone's own serial number (for Wi-Fi debugging the adb "serial" is only ip:port)
        self.hw_serial = self.shell("getprop ro.serialno").strip() or (
            "" if self.wireless else serial)
        self.fallback_reason = None
        self._has_sha = None
        self._proc = None

    @property
    def wireless(self):
        from .wireless import is_wireless
        return is_wireless(self.serial)

    @property
    def kind(self):
        # kind stays English (compared in code: phoneid, …); show it with tr(src.kind)
        return N_("ADB over Wi-Fi") if self.wireless else "ADB"

    @property
    def description(self):
        how = tr("Wi-Fi (wireless debugging)") if self.wireless else tr("USB debugging")
        return tr("ADB (%s), serial %s, Android %s", how, self.serial, self.android)

    def shell(self, cmd, timeout=120):
        phoneguard.check(cmd)       # read-only commands only, paths inside /sdcard
        r = _run([self.adb, "-s", self.serial, "shell", cmd], timeout=timeout)
        return r.stdout.decode("utf-8", "replace").replace("\r\n", "\n")

    # ---- the few fixed control actions (phoneguard.CONTROL) - never built from data
    def control(self, name, timeout=30):
        cmd = phoneguard.check_control(name)
        r = _run([self.adb, "-s", self.serial, "shell", cmd], timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")

    def companion_state(self, apk=None):
        """'missing' / 'no-permission' (installed, cannot switch debugging yet) / 'outdated'
        (older than the app bundled with this program) / 'ready'.

        apk = the bundled app: then the installed app file is also compared with it (one copy from
        the phone): self.companion_signer_ok (same signer: True / False / None = not checked) and
        self.companion_build_differs – the SAME version number but a different build counts as
        'outdated' (the phone app has the program's version, so builds share it; user 2026-11-17)."""
        self.companion_signer_ok = None
        self.companion_build_differs = False
        _rc, out = self.control("companion_installed")
        if f"package:{phoneguard.COMPANION_PACKAGE}" not in out.split():
            return "missing"
        _rc, out = self.control("companion_granted")
        m = re.search(r"versionName=(\S+)", out)
        self.companion_version = m.group(1) if m else ""
        granted = re.search(r"android\.permission\.WRITE_SECURE_SETTINGS: granted=true", out)
        if not granted:
            return "no-permission"
        from .companion import APP_VERSION_CODE
        m = re.search(r"versionCode=(\d+)", out)
        code = int(m.group(1)) if m else None
        if apk is not None:
            self.companion_signer_ok, same = self.companion_check(apk)
            self.companion_build_differs = same is False and code == APP_VERSION_CODE
        if code is not None and code < APP_VERSION_CODE:
            return "outdated"
        return "outdated" if self.companion_build_differs else "ready"

    def old_companion_copies(self):
        """OLD copies of the phone app on the phone: other packages that open its link
        (phonebackup://) – e.g. from before the package was renamed. [(package, version)].
        Such a copy can keep running and answer instead of the current app (user 2026-11-17)."""
        _rc, out = self.control("companion_copies")
        found = []
        for m in re.finditer(r"^\s*([A-Za-z][\w.]*)/[\w.$]+\s*$", out, re.M):
            pkg = m.group(1)
            if pkg != phoneguard.COMPANION_PACKAGE and pkg not in [p for p, _v in found]:
                r = _run([self.adb, "-s", self.serial, "shell", phoneguard.old_copy_command("version", pkg)],
                         timeout=30)
                v = re.search(r"versionName=(\S+)", (r.stdout or b"").decode("utf-8", "replace"))
                found.append((pkg, v.group(1) if v else ""))
        return found

    def remove_old_companion(self, package):
        """Uninstall one old copy of the phone app – only a package that is listed as an old copy
        right now (never the current app, never anything else). Returns (ok, message)."""
        if package not in [p for p, _v in self.old_companion_copies()]:
            raise phoneguard.ForbiddenPhoneCommand(tr("refused (not an old copy of the phone app): %s",
                                                      str(package)[:80]))
        r = _run([self.adb, "-s", self.serial, "shell", phoneguard.old_copy_command("remove", package)],
                 timeout=60)
        out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
        return ("Success" in out), (out.splitlines()[-1] if out else "")

    def companion_signer_matches(self, apk):
        """Was the phone app installed on the phone signed like the bundled one? True / False /
        None (could not be checked). A different signer = not our app (e.g. a fake APK handed
        out by somebody in the Wi-Fi during the download)."""
        return self.companion_check(apk)[0]

    def companion_check(self, apk):
        """(same signer, same file) of the installed phone app compared with the bundled one –
        each True / False / None (could not be checked). One copy of the app file from the phone."""
        from . import apksig
        try:
            _rc, out = self.control("companion_path")
            paths = [ln[len("package:"):].strip() for ln in out.splitlines() if ln.startswith("package:")]
            base = next((x for x in paths if x.endswith("/base.apk")), None)
            if base is None:
                return None, None
            phoneguard.check_companion_apk(base)
            with tempfile.TemporaryDirectory(prefix="pb-apk-") as tmp:
                local = Path(tmp) / "installed.apk"
                r = _run([self.adb, "-s", self.serial, "pull", base, str(local)], timeout=120)
                if r.returncode != 0 or not local.is_file():
                    return None, None
                same_file = _sha256_file(local) == _sha256_file(apk)
                try:
                    signer = apksig.same_signer(local, apk)
                except apksig.ApkSigError:
                    signer = None
                return signer, same_file
        except (OSError, subprocess.SubprocessError, phoneguard.ForbiddenPhoneCommand):
            return None, None

    def install_companion(self, apk):
        """Install / update the bundled phone app (only this one file) and give it the right to
        switch USB debugging on. Returns (ok, message)."""
        if Path(apk).name != "MediaBackup.apk" or not Path(apk).is_file():
            raise phoneguard.ForbiddenPhoneCommand("refused: only the bundled phone app may be installed")
        r = _run([self.adb, "-s", self.serial, "install", "-r", str(apk)], timeout=180)
        out = (r.stdout + r.stderr).decode("utf-8", "replace")
        if r.returncode != 0 or "Success" not in out:
            return False, out.strip().splitlines()[-1] if out.strip() else tr("install failed")
        rc, out = self.control("companion_grant")
        if rc != 0:
            return False, out.strip() or tr("permission could not be granted")
        return True, tr("installed")

    def forward(self, remote_port):
        """adb forward tcp:<free local port> → the phone app's server. Returns the local port or None."""
        try:
            r = _run([self.adb, "-s", self.serial, "forward", "tcp:0", f"tcp:{int(remote_port)}"], timeout=15)
        except (OSError, subprocess.SubprocessError):
            return None
        out = r.stdout.decode().strip()
        return int(out) if r.returncode == 0 and out.isdigit() else None

    def unforward(self, local_port):
        try:
            _run([self.adb, "-s", self.serial, "forward", "--remove", f"tcp:{int(local_port)}"], timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass

    def switch_off_debugging(self):
        """After a backup: switch USB debugging (and Wireless debugging) off on the phone.
        The connection drops right away, so errors are expected and ignored."""
        # first the connection we are NOT using - switching off our own one cuts the line
        # (tested on a Pixel 10 Pro: USB debugging off keeps Wireless debugging running)
        order = (("usb_debugging_off", "wifi_debugging_off") if self.wireless
                 else ("wifi_debugging_off", "usb_debugging_off"))
        for name in order:
            try:
                self.control(name, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass

    def is_connected(self):
        try:
            r = _run([self.adb, "-s", self.serial, "get-state"], timeout=10)
            return r.stdout.decode().strip() == "device"
        except (OSError, subprocess.SubprocessError):
            return False

    def folder_exists(self, rel):
        return self.shell(f"[ -d {_q(PHONE_ROOT + '/' + rel)} ] && echo YES").strip() == "YES"

    def list_subfolders(self, rel):
        base = PHONE_ROOT + "/" + rel.strip("/")
        out = self.shell(f"find {_q(base)} -mindepth 1 -maxdepth 1 -type d 2>/dev/null")
        res = []
        for line in out.splitlines():
            line = line.strip()
            if line.startswith(PHONE_ROOT + "/"):
                r = line[len(PHONE_ROOT) + 1:]
                if not _hidden(r):
                    res.append(r)
        return sorted(res)

    def list_files(self, folders):
        files, missing = [], []
        for rel in folders:
            rel = rel.strip("/")
            if not self.folder_exists(rel):
                missing.append(rel)
                continue
            base = PHONE_ROOT + "/" + rel
            out = self.shell(f"find {_q(base)} -type f -exec stat -c '%s %Y %n' {{}} + 2>/dev/null",
                             timeout=600)
            for line in out.splitlines():
                parts = line.split(" ", 2)
                if len(parts) != 3 or not parts[0].isdigit():
                    continue
                path = parts[2]
                if not path.startswith(PHONE_ROOT + "/"):
                    continue
                r = path[len(PHONE_ROOT) + 1:]
                if not _hidden(r):
                    files.append(SourceFile(r, int(parts[0]), int(parts[1])))
        return _dedupe(files), missing

    # ---- many small files: one "cat a b c" per group instead of one command per file (each
    # command costs ~65 ms; with 220 KB WhatsApp files that was most of the time). The bytes are
    # split by the known sizes and checked against the phone's SHA-256 like every file.
    def prefetch(self, files):
        from .companion import Prefetcher
        if getattr(self, "_prefetch", None) is not None:
            self._prefetch.stop()
        self._prefetch = Prefetcher(self._fetch_group, files, group_files=64,
                                    group_bytes=16 * 1024 * 1024, workers=2,
                                    max_file=4 * 1024 * 1024)

    @property
    def crlf(self):
        """Does `adb shell -T` on this computer write every LF of the phone's output as CR LF?
        (Windows: yes, Linux: no – see LfRestore.) Asked once with a command of known answer."""
        v = getattr(self, "_crlf", None)
        if v is None:
            if not sys.platform.startswith("win"):
                v = False
            else:
                cmd = "[ -d " + _q(PHONE_ROOT) + " ] && echo YES"
                phoneguard.check(cmd)
                try:
                    out = _run([self.adb, "-s", self.serial, "shell", "-T", cmd], timeout=30).stdout
                except (OSError, subprocess.SubprocessError):
                    return True             # not asked: what adb on Windows does (not remembered)
                if not out.strip():
                    return True
                v = out.endswith(b"\r\n")
            self._crlf = v
        return v

    def _fetch_group(self, group):
        cmd = "cat " + " ".join(_q(PHONE_ROOT + "/" + sf.rel) for sf in group)
        phoneguard.check(cmd)
        ensure_adb_server(self.adb)
        r = subprocess.run([self.adb, "-s", self.serial, "shell", "-T", cmd], capture_output=True,
                           timeout=300, creationflags=_NO_WINDOW)
        data, want = r.stdout, sum(sf.size for sf in group)
        if self.crlf:
            data = data.replace(b"\r\n", b"\n")        # whole output at once: no chunk edges
        if r.returncode != 0 or len(data) != want:
            return {}            # a file changed or is unreadable: stream them one by one
        out, pos = {}, 0
        for sf in group:
            out[sf.rel] = data[pos:pos + sf.size]
            pos += sf.size
        return out

    def has_sha256sum(self):
        if self._has_sha is None:
            self._has_sha = self.shell("command -v sha256sum >/dev/null && echo YES").strip() == "YES"
        return self._has_sha

    def phone_hashes(self, rels):
        """SHA-256 computed on the phone itself. Returns {rel: sha}."""
        if not rels or not self.has_sha256sum():
            return {}
        cmd = "sha256sum " + " ".join(_q(PHONE_ROOT + "/" + r) for r in rels)
        out = self.shell(cmd, timeout=600)
        res = {}
        for line in out.splitlines():
            m = re.match(r"^([0-9a-f]{64})\s+(.*)$", line.strip())
            if m and m.group(2).startswith(PHONE_ROOT + "/"):
                res[m.group(2)[len(PHONE_ROOT) + 1:]] = m.group(1)
        return res

    def open_stream(self, sf):
        pf = getattr(self, "_prefetch", None)
        data = pf.take(sf) if pf is not None else None
        if data is not None:
            for i in range(0, len(data), CHUNK):
                yield data[i:i + CHUNK]
            return
        yield from self._open_stream(sf)

    def _open_stream(self, sf):
        """Yield the file content.

        'adb shell -T cat' (shell protocol, no terminal) measured 5-6x faster than 'adb exec-out
        cat' on a Pixel 10 Pro over USB 3 (~50 vs ~8 MB/s; Windows, USB 2: 25 vs 6.5 MB/s). On
        Windows adb writes every LF as CR LF – LfRestore undoes it (user test 2026-12-20). Every
        file is SHA-256-checked against the phone anyway.

        The pipe is read by a helper thread in big pieces; this generator yields an empty piece
        every second while nothing comes (the copier then sees Cancel) and raises AdbStalled when
        no byte came for STALL_S seconds (the connection hangs – user test 2026-12-20).
        """
        cmd = "cat " + _q(PHONE_ROOT + "/" + sf.rel)
        phoneguard.check(cmd)
        fix = LfRestore() if self.crlf else None
        ensure_adb_server(self.adb)
        proc = subprocess.Popen(
            [self.adb, "-s", self.serial, "shell", "-T", cmd],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=self.READ,
            creationflags=_NO_WINDOW)
        self._proc = proc
        pieces = queue.Queue(maxsize=8)
        end = object()

        def pump():
            try:
                while True:
                    b = proc.stdout.read(self.READ)      # buffered: a full piece, or the rest at the end
                    if not b:
                        break
                    pieces.put(b)
            except (OSError, ValueError) as e:            # pipe closed (cancelled, killed)
                pieces.put(e)
            finally:
                pieces.put(end)

        reader = threading.Thread(target=pump, daemon=True, name="adb-read")
        reader.start()
        last = time.monotonic()
        try:
            while True:
                try:
                    b = pieces.get(timeout=1)
                except queue.Empty:
                    if time.monotonic() - last > self.STALL_S:
                        raise AdbStalled(tr("the phone sends no data over ADB any more – unplug the "
                                            "USB cable and plug it in again, then continue the backup")) from None
                    yield b""                            # nothing yet: lets the copier check Cancel
                    continue
                if b is end:
                    break
                if isinstance(b, Exception):
                    raise b
                last = time.monotonic()
                yield fix.feed(b) if fix else b
            if fix:
                rest = fix.end()
                if rest:
                    yield rest
        finally:
            if proc.poll() is None:
                proc.kill()
            try:
                while True:                              # let the reader finish (it may wait on put)
                    pieces.get_nowait()
            except queue.Empty:
                pass
            reader.join(timeout=2)
            try:
                proc.stdout.close()
            except OSError:
                pass
            proc.wait()
            self._proc = None

    def close(self):
        if getattr(self, "_prefetch", None) is not None:
            self._prefetch.stop()
            self._prefetch = None
        if self._proc and self._proc.poll() is None:
            self._proc.kill()


class PhoneHasher(threading.Thread):
    """Computes SHA-256 on the phone in the background while files are being copied."""

    def __init__(self, source, rels, batch_chars=3000):
        super().__init__(daemon=True)
        self.source = source
        self.rels = list(rels)
        self.batch_chars = batch_chars
        self.results = {}
        self.finished_rels = set()
        self.cond = threading.Condition()
        self._stop_flag = False

    def run(self):
        batch, length = [], 0
        for r in self.rels + [None]:
            if r is not None:
                batch.append(r)
                length += len(r) + 12
            if batch and (r is None or length >= self.batch_chars):
                if self._stop_flag:
                    break
                try:
                    res = self.source.phone_hashes(batch)
                except Exception:  # noqa: BLE001
                    res = {}
                with self.cond:
                    self.results.update(res)
                    self.finished_rels.update(batch)
                    self.cond.notify_all()
                batch, length = [], 0
        with self.cond:
            self.finished_rels.update(self.rels)
            self.cond.notify_all()

    def ready(self, rel):
        with self.cond:
            return rel in self.finished_rels

    def get(self, rel, timeout=600):
        with self.cond:
            self.cond.wait_for(lambda: rel in self.finished_rels, timeout=timeout)
            return self.results.get(rel)

    def stop(self):
        self._stop_flag = True


def connect_adb(cfg):
    """Return (AdbSource, None) or (None, reason why ADB did not work)."""
    adb = find_adb(cfg)
    if not adb:
        return None, tr("the '%s' program was not found (install Android platform-tools, see README)",
                        "adb")
    try:
        _run([adb, "start-server"], timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return None, tr("could not start %s: %s", "adb", e)
    wait = max(1, int(cfg.get("adb_wait_seconds", 20)))
    ui.info(tr("Looking for the phone via ADB (up to %d s) - connect it now if not done yet ...", wait))
    from .wireless import auto_connect, remember, usb_first
    try:
        no_phone = not any(st == "device" for _, st in adb_devices(adb))
    except (OSError, subprocess.SubprocessError):
        no_phone = False
    if no_phone:
        from .wireless import known_serials
        addr = auto_connect(adb, cfg.get("wifi_last_address", ""), known_serials(cfg))
        if addr:
            ui.info("  " + tr("Phone found over Wi-Fi (%s).", addr))
            remember(cfg, addr, adb)
    deadline = time.monotonic() + wait
    told_unauth = False
    while True:
        try:
            devs = adb_devices(adb)
        except (OSError, subprocess.SubprocessError) as e:
            return None, tr("%s error: %s", "adb", e)
        ready = usb_first([s for s, st in devs if st == "device"])
        if ready:
            serial = ready[0]
            if len(ready) > 1:
                idx = ui.choose(tr("Several phones found - which one"), ready)
                serial = ready[idx]
            try:
                return AdbSource(adb, serial), None
            except (OSError, subprocess.SubprocessError) as e:
                return None, tr("%s error: %s", "adb", e)
        if any(st == "unauthorized" for _, st in devs) and not told_unauth:
            ui.warn("  " + tr("Phone found but not authorised: unlock the phone and confirm "
                              "'Allow USB debugging' (tick 'Always allow from this computer')."))
            told_unauth = True
            deadline = max(deadline, time.monotonic() + 60)
        if time.monotonic() > deadline:
            if any(st == "unauthorized" for _, st in devs):
                return None, tr("the phone did not allow USB debugging for this computer")
            if devs:
                return None, tr("phone state is '%s' (not ready)", devs[0][1])
            return None, tr("no phone with USB debugging enabled was found (and no paired phone "
                            "with wireless debugging in this Wi-Fi)")
        time.sleep(0.5)


# =========================================================================== folders / MTP

def _dedupe(files):
    seen, out = set(), []
    for f in files:
        if f.rel not in seen:
            seen.add(f.rel)
            out.append(f)
    return out


# Folders that never contain real photos (thumbnail caches, recycle bins, system folders).
IMPORT_EXCLUDES = {"@eadir", "$recycle.bin", "recycler", "system volume information",
                   ".thumbnails", "thumbs", ".trash", ".trashes", ".picasaoriginals",
                   ".spotlight-v100", ".fseventsd", "lost+found"}


class FolderSource:
    """Any directory tree: the phone mounted via MTP, a card reader, or an old backup (import)."""

    def __init__(self, root, kind=N_("Folder"), device_name="", description="",
                 key_prefix="", verify_source=False, exclude_dirs=()):
        self.root = Path(root)
        self.kind = kind
        self.device_name = device_name
        self.serial = ""
        self.description = description or str(self.root)
        self.fallback_reason = None
        self.key_prefix = key_prefix
        self.supports_phone_hash = verify_source      # hash every source file separately
        self.exclude_dirs = {d.lower() for d in exclude_dirs}

    def put_file(self, local, rel_dir, name):
        """Copy ONE file onto the phone (only used for the phone app into Download/, asked first)."""
        target = self.root / rel_dir
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, target / name)
        return str(PurePosixPath(rel_dir) / name)

    def list_subfolders(self, rel):
        base = self.root / rel
        try:
            return sorted(str(PurePosixPath(rel) / e.name) for e in os.scandir(base)
                          if e.is_dir() and not e.name.startswith("."))
        except OSError:
            return []

    def list_files(self, folders, progress=None):
        """progress(): called for every folder and file looked at (GvfsMtpSource's watchdog)."""
        files, missing = [], []
        for rel in folders:
            rel = rel.strip("/")
            base = self.root / rel
            if not base.is_dir():
                missing.append(rel)
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                if progress:
                    progress()
                dirnames[:] = sorted(d for d in dirnames
                                     if not d.startswith(".") and d.lower() not in self.exclude_dirs)
                for fn in sorted(filenames):
                    if fn.startswith("."):
                        continue
                    full = Path(dirpath) / fn
                    if progress:
                        progress()
                    try:
                        st = full.stat()
                    except OSError:
                        continue
                    r = full.relative_to(self.root).as_posix()
                    files.append(SourceFile(r, st.st_size, int(st.st_mtime),
                                            self.key_prefix + r if self.key_prefix else ""))
        return _dedupe(files), missing

    def phone_hashes(self, rels):
        """Independent SHA-256 of the source files (only used for imports)."""
        if not self.supports_phone_hash:
            return {}
        out = {}
        for r in rels:
            try:
                out[r] = sha256_file(self.root / r)
            except OSError:
                pass
        return out

    def open_stream(self, sf):
        return file_chunks(self.root / sf.rel)

    def local_path(self, sf):
        """The file on this computer (an import: checked against the backup before copying)."""
        return self.root / sf.rel

    def is_connected(self):
        return self.root.is_dir()

    def close(self):
        pass


class MtpStalled(OSError):
    """The phone's file transfer stopped answering: the backup stops at once (backup._copy_one)
    instead of waiting STALL_S for every further file."""
    abort_backup = True


class GvfsMtpSource(FolderSource):
    """The phone over the USB cable in "File transfer" (Linux, gvfs). Every access runs in a helper
    thread under a watchdog (user request 2026-11-20): a hanging MTP mount blocks file accesses for
    good, so without it a backup could hang forever. No answer for STALL_S seconds → MtpStalled
    (the backup stops with a clear message), the mount is reset; the stuck helper is left behind."""
    originals = True               # MTP reads the files as they are (location.py checks each one)

    STALL_S = 45          # no progress this long = hanging (a big video still sends a chunk in time)
    CHECK_S = 8           # quick checks (is it there? which folders?)

    @staticmethod
    def _stalled():
        _unmount_gvfs_mtp()
        return MtpStalled(tr("the phone's file transfer stopped answering – unplug the USB cable and "
                             "plug it in again, then start the backup again"))

    def _call(self, fn, timeout):
        """fn() in a helper thread; MtpStalled if it does not return within `timeout`."""
        box = {}
        done = threading.Event()

        def run():
            try:
                box["v"] = fn()
            except BaseException as e:  # noqa: BLE001 - handed over to the caller
                box["e"] = e
            done.set()
        threading.Thread(target=run, daemon=True).start()
        if not done.wait(timeout):
            raise self._stalled()
        if "e" in box:
            raise box["e"]
        return box.get("v")

    def is_connected(self):
        try:
            return bool(self._call(lambda: self.root.is_dir(), self.CHECK_S))
        except MtpStalled:
            return False

    def folder_exists(self, rel):
        return bool(self._call(lambda: (self.root / rel.strip("/")).is_dir(), self.CHECK_S))

    def list_subfolders(self, rel):
        return self._call(lambda: FolderSource.list_subfolders(self, rel), self.STALL_S)

    def list_files(self, folders):
        """The walk may take long with thousands of files – it only must not stand still."""
        beat = [time.monotonic()]

        def walk():                            # every folder and file looked at counts as progress
            return FolderSource.list_files(self, folders, progress=lambda: beat.__setitem__(0, time.monotonic()))
        box = {}
        done = threading.Event()

        def run():
            try:
                box["v"] = walk()
            except BaseException as e:  # noqa: BLE001
                box["e"] = e
            done.set()
        threading.Thread(target=run, daemon=True).start()
        while not done.wait(1.0):
            if time.monotonic() - beat[0] > self.STALL_S:
                raise self._stalled()
        if "e" in box:
            raise box["e"]
        return box["v"]

    def open_stream(self, sf):
        """The file's chunks, read by a helper thread; a chunk that does not come in time stops."""
        q = queue.Queue(maxsize=4)
        stop = threading.Event()
        path = self.root / sf.rel

        def reader():
            try:
                for chunk in file_chunks(path):
                    while not stop.is_set():
                        try:
                            q.put(("c", chunk), timeout=1)
                            break
                        except queue.Full:
                            continue
                    if stop.is_set():
                        return
                q.put(("end", None))
            except BaseException as e:  # noqa: BLE001
                q.put(("err", e))
        threading.Thread(target=reader, daemon=True).start()
        try:
            while True:
                try:
                    kind, val = q.get(timeout=self.STALL_S)
                except queue.Empty:
                    raise self._stalled() from None
                if kind == "c":
                    yield val
                elif kind == "end":
                    return
                else:
                    raise val
        finally:
            stop.set()


def _gvfs_name(mount_dir_name):
    name = mount_dir_name.split("=", 1)[-1]
    parts = [p for p in name.split("_") if p]
    if len(parts) > 1 and re.fullmatch(r"[0-9A-Za-z]{8,}", parts[-1]) and re.search(r"\d", parts[-1]):
        parts = parts[:-1]
    return " ".join(parts)


def _probe_gvfs(base, timeout=8):
    """Look at the gvfs folder in a separate process with a time limit: a hanging MTP mount makes
    every file access wait for good (uninterruptible) – in the program itself that blocked all
    connection jobs. Returns ([mtp mounts], [DCIM folders]) or None (no answer in time)."""
    if not shutil.which("find"):
        return [], []
    try:
        proc = subprocess.Popen(["find", str(base), "-maxdepth", "3", "(", "-name", "mtp:*", "-o", "-name", "DCIM",
                                 ")", "-print"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return [], []
    deadline = time.monotonic() + timeout
    while proc.poll() is None:
        if time.monotonic() > deadline:
            proc.kill()                  # may not die while the mount hangs: never wait for it
            return None
        time.sleep(0.1)
    mounts, dcims = [], []
    with proc.stdout:
        out = proc.stdout.read().decode("utf-8", "replace")
    for line in out.splitlines():
        p = Path(line)
        try:
            rel = p.relative_to(base).parts
        except ValueError:
            continue
        if len(rel) == 1 and rel[0].startswith("mtp:"):
            mounts.append(p)
        elif len(rel) == 3 and rel[0].startswith("mtp:") and rel[2] == "DCIM":
            dcims.append(p)
    return mounts, dcims


def _unmount_gvfs_mtp(base=None):
    """Unmount the hanging phone mounts: `gio mount -s mtp` (all MTP mounts), as its own process
    that is never waited for – touching the mount here could hang the program."""
    if not shutil.which("gio"):
        return
    try:
        subprocess.Popen(["gio", "mount", "-s", "mtp"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def find_gvfs_mtp():
    """Linux: find (or mount) the phone via gvfs. Returns FolderSource or (None, reason)."""
    if not hasattr(os, "getuid"):
        return None, tr("not Linux")
    base = Path(f"/run/user/{os.getuid()}/gvfs")

    def scan():
        """[(mount, storage)] – or None when the file transfer does not answer."""
        res = _probe_gvfs(base)
        if res is None:
            return None
        mounts, dcims = res
        scan.mounted = bool(mounts)
        return [(d.parent.parent, d.parent) for d in dcims]
    scan.mounted = False

    found = scan()
    if found is None:
        # the phone's file transfer (gvfs MTP) hangs – every access would block for good (found
        # 2026-11-20: the program stayed at "connecting …" and no other connection could start).
        # Unmount it (it is mounted again on the next try) and say what helps.
        _unmount_gvfs_mtp(base)
        return None, tr("the phone's file transfer does not answer – unplug the USB cable and plug it in again")
    mounted = scan.mounted
    if not found and mounted:
        # connected in "File transfer", but no storage visible: the phone is locked (Android shows
        # the storage only when unlocked) – say so at once instead of waiting a minute
        return None, tr("unlock the phone – its storage is shown only while it is unlocked")
    if not found and shutil.which("gio"):
        try:
            out = _run(["gio", "mount", "-li"], timeout=20).stdout.decode("utf-8", "replace")
            for uri in sorted(set(re.findall(r"activation_root=(mtp://\S+)", out))):
                # no line in the log: the status line says "connecting via file transfer" already
                _run(["gio", "mount", uri], timeout=45)
            for _ in range(15):
                found = scan()
                if found is None:
                    _unmount_gvfs_mtp(base)
                    return None, tr("the phone's file transfer does not answer – unplug the USB cable and "
                                    "plug it in again")
                if found:
                    break
                time.sleep(1)
        except (OSError, subprocess.SubprocessError):
            pass
    if not found:
        return None, tr("no phone found via MTP - unlock the phone and choose "
                        "'File transfer' in the USB notification")
    mount, storage = found[0]
    return GvfsMtpSource(storage, kind=N_("MTP (fallback)"), device_name=_gvfs_name(mount.name),
                         description=tr("MTP via gvfs: %s", storage)), None


class _ComWorker:
    """Windows: one thread that owns every Explorer (COM) object of a phone connection – COM objects
    may only be used by the thread that made them. Every step is handed to this thread and waited for
    with a time limit (user request 2026-11-20: the Windows version gets the freeze protection of
    the Linux one). A step without answer in time → MtpStalled; the worker is then given up."""

    def __init__(self):
        self._q = queue.Queue()
        self.dead = False
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            import pythoncom  # type: ignore
            pythoncom.CoInitialize()
        except ImportError:                   # tests, or pywin32 missing (find_windows_mtp says so)
            pass
        while True:
            fn, box, done = self._q.get()
            try:
                box["v"] = fn()
            except BaseException as e:  # noqa: BLE001 - handed over to the caller
                box["e"] = e
            done.set()

    def call(self, fn, timeout):
        if self.dead:
            raise _windows_stalled()
        box, done = {}, threading.Event()
        self._q.put((fn, box, done))
        if not done.wait(timeout):
            self.dead = True
            raise _windows_stalled()
        if "e" in box:
            raise box["e"]
        return box.get("v")


def _windows_stalled():
    return MtpStalled(tr("the phone's file transfer stopped answering – unplug the USB cable and "
                         "plug it in again, then start the backup again"))


class WindowsMtpSource:
    """Windows: read the phone through the Explorer shell (needs: pip install pywin32). All Explorer
    objects live in the connection's own worker thread (_ComWorker) with a watchdog."""
    originals = True               # MTP reads the files as they are (location.py checks each one)
    kind = N_("MTP (fallback)")
    supports_phone_hash = False
    STALL_S = 45          # no progress this long = hanging (like GvfsMtpSource)
    CHECK_S = 8

    def __init__(self, shell, storage_folder, device_name, worker=None):
        self.shell = shell
        self.storage = storage_folder
        self.device_name = device_name
        self.serial = ""
        self.description = tr("MTP via Windows Explorer: %s", device_name)
        self.fallback_reason = None
        self.staging = None
        self._items = {}
        self.worker = worker or _ComWorker()

    def _folder(self, rel):
        f = self.storage
        for part in PurePosixPath(rel).parts:
            nxt = None
            for it in f.Items():
                if it.IsFolder and it.Name == part:
                    nxt = it.GetFolder
                    break
            if nxt is None:
                return None
            f = nxt
        return f

    @staticmethod
    def _fname(item):
        try:
            n = item.ExtendedProperty("System.FileName")
            if n:
                return str(n)
        except Exception:  # noqa: BLE001
            pass
        return item.Name

    def list_subfolders(self, rel):
        def run():
            f = self._folder(rel)
            if f is None:
                return []
            return sorted(str(PurePosixPath(rel) / it.Name) for it in f.Items()
                          if it.IsFolder and not it.Name.startswith("."))
        return self.worker.call(run, self.STALL_S)

    def folder_exists(self, rel):
        return self.worker.call(lambda: self._folder(rel.strip("/")) is not None, self.STALL_S)

    def list_files(self, folders):
        """The walk may take long with thousands of files – it only must not stand still."""
        beat = [time.monotonic()]

        def run():
            files, missing = [], []

            def walk(folder, rel):
                for it in folder.Items():
                    beat[0] = time.monotonic()
                    name = self._fname(it)
                    if name.startswith("."):
                        continue
                    r = f"{rel}/{name}"
                    if it.IsFolder:
                        walk(it.GetFolder, r)
                    else:
                        try:
                            mtime = int(it.ModifyDate.timestamp())
                        except Exception:  # noqa: BLE001
                            mtime = 0
                        self._items[r] = it
                        files.append(SourceFile(r, int(it.Size), mtime))

            for rel in folders:
                rel = rel.strip("/")
                f = self._folder(rel)
                if f is None:
                    missing.append(rel)
                else:
                    walk(f, rel)
            return _dedupe(files), missing

        if self.worker.dead:
            raise _windows_stalled()
        box, done = {}, threading.Event()

        def wrapped():
            try:
                box["v"] = run()
            except BaseException as e:  # noqa: BLE001
                box["e"] = e
            done.set()
        self.worker._q.put((wrapped, {}, threading.Event()))
        while not done.wait(1.0):
            if time.monotonic() - beat[0] > self.STALL_S:
                self.worker.dead = True
                raise _windows_stalled()
        if "e" in box:
            raise box["e"]
        return box["v"]

    def phone_hashes(self, rels):
        return {}

    def put_file(self, local, rel_dir, name):
        """Copy ONE file onto the phone through Explorer (the phone app into Download/)."""
        def run():
            folder = self._folder(rel_dir)
            if folder is None:
                raise RuntimeError(tr("folder %s not found on the phone", rel_dir))
            with tempfile.TemporaryDirectory() as d:
                named = Path(d) / name
                shutil.copyfile(local, named)
                folder.CopyHere(str(named), 4 | 16 | 512 | 1024)
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline:          # CopyHere returns before it is done
                    if any(self._fname(it) == name and int(it.Size) == named.stat().st_size
                           for it in folder.Items()):
                        break
                    time.sleep(0.5)
                else:
                    raise TimeoutError(tr("copy to phone timed out: %s", name))
            return f"{rel_dir}/{name}"
        return self.worker.call(run, 180)

    def open_stream(self, sf):
        """Explorer copies the file into a staging folder (in the worker thread); the copy must keep
        growing – STALL_S without a new byte stops the backup (MtpStalled)."""
        if not self.staging:
            raise RuntimeError(tr("staging folder not set"))
        tmp = Path(self.staging) / uuid.uuid4().hex
        tmp.mkdir(parents=True, exist_ok=True)
        try:
            def start():
                ns = self.shell.NameSpace(str(tmp))
                ns.CopyHere(self._items[sf.rel], 4 | 16 | 512 | 1024)   # silent, no dialogs
            self.worker.call(start, self.STALL_S)
            target, last, stable = None, -1, 0
            moved = time.monotonic()
            while True:
                entries = [p for p in tmp.iterdir() if p.is_file()]
                if entries:
                    target = entries[0]
                    size = target.stat().st_size
                    if size != last:
                        moved = time.monotonic()
                    stable = stable + 1 if size == last else 0
                    last = size
                    if size == sf.size and stable >= 2:
                        try:
                            with open(target, "r+b"):
                                break
                        except OSError:
                            pass
                if time.monotonic() - moved > self.STALL_S:
                    self.worker.dead = True
                    raise _windows_stalled()
                time.sleep(0.25)
            yield from file_chunks(target)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def is_connected(self):
        try:
            return bool(self.worker.call(lambda: self.storage.Items() is not None, self.CHECK_S))
        except MtpStalled:
            return False
        except Exception:  # noqa: BLE001 - the phone is gone
            return False

    def close(self):
        pass


def find_windows_mtp(timeout=60):
    """The phone in "File transfer" through Explorer – looked for in the connection's own worker
    thread (with a time limit: a hanging phone must not block the program)."""
    try:
        import win32com.client  # type: ignore
    except ImportError:
        return None, tr("%s is not installed (run: %s)", "pywin32", "pip install pywin32")
    worker = _ComWorker()

    def look():
        shell = win32com.client.Dispatch("Shell.Application")
        pc = shell.NameSpace(17)   # "This PC"
        for dev in pc.Items():
            if dev.IsFileSystem:
                continue
            try:
                devf = dev.GetFolder
                storages = list(devf.Items())
            except Exception:  # noqa: BLE001
                continue
            for st in storages:
                if not st.IsFolder:
                    continue
                stf = st.GetFolder
                if any(it.Name == "DCIM" for it in stf.Items()):
                    return shell, stf, dev.Name
        return None
    try:
        found = worker.call(look, timeout)
    except MtpStalled:
        return None, tr("the phone's file transfer does not answer – unplug the USB cable and plug it in again")
    except Exception as e:  # noqa: BLE001
        return None, tr("Windows MTP error: %s", e)
    if found:
        shell, stf, name = found
        return WindowsMtpSource(shell, stf, name, worker=worker), None
    return None, tr("no phone found via MTP - unlock the phone and choose "
                    "'File transfer' in the USB notification")


def find_mtp():
    """The phone over the USB cable in "File transfer" mode: (source, None) or (None, reason)."""
    return find_windows_mtp() if sys.platform.startswith("win") else find_gvfs_mtp()


# =========================================================================== entry

def connect_source(cfg):
    """ADB first; if that fails, say so clearly and fall back to MTP / a folder."""
    src, reason = connect_adb(cfg)
    if src:
        ui.ok(tr("Connected via ADB: %s %s (Android %s)", src.manufacturer, src.device_name,
                 src.android))
        return src
    ui.warn("")
    ui.warn("!" * 70)
    ui.warn("  " + tr("ADB is NOT working: %s.", reason))
    ui.warn("  -> " + tr("Using the MTP FALLBACK instead (slower; the hash check then compares "
                         "the received data with the written copies, not with the phone itself)."))
    ui.warn("!" * 70)
    if sys.platform.startswith("win"):
        mtp, why = find_windows_mtp()
    else:
        mtp, why = find_gvfs_mtp()
    if mtp:
        ui.ok(tr("Connected via MTP fallback: %s", mtp.device_name))
        mtp.fallback_reason = reason
        return mtp
    ui.error(tr("MTP fallback did not work either: %s", why))
    path = ui.ask_directory(tr("Choose the folder of the phone storage (the folder that contains DCIM)"))
    if path and Path(path).is_dir():
        src = FolderSource(path, kind=N_("Folder (manual)"), description=path)
        src.fallback_reason = f"ADB: {reason}; MTP: {why}"
        return src
    return None


def _sha256_file(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()

"""Backup over Wi-Fi: Android's built-in "Wireless debugging" (ADB over Wi-Fi, Android 11+).

No app on the phone is needed. Pair once with the 6-digit code from
  Settings → System → Developer options → Wireless debugging → Pair device with pairing code,
afterwards the phone is found automatically (mDNS) whenever Wireless debugging is on and phone and
computer are in the same Wi-Fi.

No router? The computer can open its own Wi-Fi hotspot ("Direct Wi-Fi") and the phone joins it -
a direct phone ↔ computer link, like Wi-Fi Direct (Linux: NetworkManager; Windows: Mobile hotspot).

Everything else (listing, SHA-256 on the phone, copying) is the normal AdbSource.
"""

import re
import secrets
import shutil
import string
import subprocess
import time
import sys
from dataclasses import dataclass

from .i18n import tr
from .sources import _NO_WINDOW, _run

PAIRING = "_adb-tls-pairing._tcp"
CONNECT = "_adb-tls-connect._tcp"
HOTSPOT_CON = "PhoneBackup-Hotspot"
_ADDR = re.compile(r"^(\[[0-9a-fA-F:.]+\]|[0-9]{1,3}(?:\.[0-9]{1,3}){3}|[A-Za-z0-9.-]+):([0-9]{1,5})$")


def is_wireless(serial):
    """ADB serials of Wi-Fi connections: 'ip:port' or 'adb-…._adb-tls-connect._tcp'."""
    return CONNECT in serial or bool(_ADDR.match(serial))


def usb_first(serials):
    return sorted(serials, key=is_wireless)


def valid_address(addr):
    return bool(_ADDR.match(addr.strip()))


@dataclass
class MdnsService:
    name: str       # e.g. adb-PX10TEST000001-AbCdEf
    kind: str       # PAIRING or CONNECT
    address: str    # ip:port


def parse_mdns(out):
    res = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1].rstrip(".") in (PAIRING, CONNECT) and valid_address(parts[2]):
            res.append(MdnsService(parts[0], parts[1].rstrip("."), parts[2]))
    return res


def parse_avahi(out):
    """Parse `avahi-browse -rpt` lines ('=;iface;IPv4;name;type;domain;host;address;port;txt')."""
    res, seen = [], set()
    for line in out.splitlines():
        f = line.split(";")
        if len(f) < 9 or f[0] != "=" or f[4] not in (PAIRING, CONNECT):
            continue
        ip = f[7]
        if ":" in ip:                        # IPv6 address
            if ip.lower().startswith("fe80"):        # link-local needs a zone id - skip
                continue
            ip = f"[{ip}]"
        key = (f[3], f[4])
        if key in seen:
            continue
        addr = f"{ip}:{f[8]}"
        if valid_address(addr):
            seen.add(key)
            res.append(MdnsService(f[3], f[4], addr))
    # IPv4 first
    return sorted(res, key=lambda s: s.address.startswith("["))


def _avahi_services():
    if not shutil.which("avahi-browse"):
        # Windows (and Linux without avahi): the program asks itself (user request 2026-12-20: the
        # same second source as on Linux – adb's own mDNS often finds nothing)
        from . import mdns
        res = []
        for kind in (PAIRING, CONNECT):
            try:
                found = mdns.browse(kind, timeout=2.5, names=True)
            except OSError:
                continue
            res += [MdnsService(name, kind, addr) for name, _txt, addr in found if valid_address(addr)]
        return res
    res = []
    for kind in (PAIRING, CONNECT):
        try:
            r = _run(["avahi-browse", "-rpt", kind], timeout=8)
        except (OSError, subprocess.SubprocessError):
            continue
        res += parse_avahi(r.stdout.decode("utf-8", "replace"))
    return res


def mdns_services(adb):
    """Phones announcing wireless debugging in the Wi-Fi.

    adb's built-in mDNS often finds nothing on Linux (seen with adb 34 and 37 on Pop!_OS), while
    the system's Avahi sees the phone - so Avahi is asked as well.
    """
    res = []
    try:
        r = _run([adb, "mdns", "services"], timeout=10)
        res = parse_mdns(r.stdout.decode("utf-8", "replace"))
    except (OSError, subprocess.SubprocessError):
        pass
    known = {(s.name, s.kind) for s in res}
    res += [s for s in _avahi_services() if (s.name, s.kind) not in known]
    return res


def pair(adb, address, code):
    """Returns (ok, message)."""
    code = code.strip().replace(" ", "")
    if not valid_address(address):
        return False, tr("The address must look like %s (IP address and port).", "192.168.1.23:41234")
    if not code:
        return False, tr("The pairing code is missing.")
    try:
        r = _run([adb, "pair", address.strip(), code], timeout=40)
    except (OSError, subprocess.SubprocessError) as e:
        return False, tr("%s failed: %s", "adb pair", e)
    out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
    if "Successfully paired" in out:
        return True, out
    return False, out or tr("%s ended with code %d", "adb pair", r.returncode)


def connect(adb, address):
    """Returns (ok, message)."""
    try:
        r = _run([adb, "connect", address.strip()], timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        return False, tr("%s failed: %s", "adb connect", e)
    out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
    low = out.lower()
    return ("connected to" in low and "failed" not in low and "cannot" not in low), out


def _port_open(address, timeout=1.0):
    """Quick check so an absent phone does not block for adb's long connect timeout."""
    import socket
    host, _, port = address.rpartition(":")
    try:
        with socket.create_connection((host.strip("[]"), int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def service_serial(name):
    """'adb-PX10TEST000001-AbCdEf' → 'PX10TEST000001' ('' if it does not look like that)."""
    if not name.startswith("adb-"):
        return ""
    return name[4:].rpartition("-")[0]


def auto_connect(adb, last_address="", known_serials=()):
    """Connect phones in the Wi-Fi that THIS computer paired before (and the last used address).

    Only services of known phones are tried (security review 2026-11-06: any device announcing
    "wireless debugging" in the network used to be connected – a fake one could feed files into
    a backup). New phones are added with "Pair over Wi-Fi…". Returns the address or "".
    """
    known = set(known_serials or ())
    candidates = [s.address for s in mdns_services(adb)
                  if s.kind == CONNECT and service_serial(s.name) in known]
    if last_address and last_address not in candidates and _port_open(last_address):
        candidates.append(last_address)
    for addr in candidates:
        ok, _ = connect(adb, addr)
        if ok:
            return addr
    return ""


def new_qr_pairing():
    """(service name, password, QR text) for Android's 'Pair device with QR code'.

    The phone scans the QR code, then announces a pairing service with exactly this name in the
    Wi-Fi; the computer finds it via mDNS and pairs with the password.
    """
    name = "phonebackup-" + secrets.token_hex(4)
    password = secrets.token_hex(6)
    return name, password, f"WIFI:T:ADB;S:{name};P:{password};;"


def remember(cfg, address, adb=None):
    """Remember the address – and the phone behind it (its serial from the Wi-Fi announcement),
    so that only phones this computer connected on purpose are connected automatically."""
    from . import config
    changed = False
    if address and cfg.get("wifi_last_address") != address:
        cfg["wifi_last_address"] = address
        changed = True
    if address and adb:
        try:
            for s in mdns_services(adb):
                serial = service_serial(s.name)
                if s.kind == CONNECT and s.address == address and serial:
                    known = list(cfg.get("wifi_serials", []))
                    if serial not in known:
                        cfg["wifi_serials"] = known + [serial]
                        changed = True
        except Exception:  # noqa: BLE001 - only a convenience for the next automatic connection
            pass
    if changed:
        try:
            config.save(cfg)
        except OSError:
            pass


def known_serials(cfg):
    """Phones this computer may connect over Wireless debugging by itself: paired here with "Pair
    over Wi-Fi…", connected here by USB cable, or already backed up here (serial in the backup's
    phone.json). Fix 2026-11-10: the list was only filled by "Pair over Wi-Fi…" in this program,
    so a phone paired before (or whose Wireless debugging the phone app switched on) was never used."""
    known = list(cfg.get("wifi_serials", []))
    try:
        from .locations import find_backups
        from .phoneid import load
        for parent in find_backups(cfg):
            for sn in load(parent).serials:
                if sn and ":" not in sn and sn not in known:
                    known.append(sn)
    except Exception:  # noqa: BLE001 - drives not there: the saved list only
        pass
    return known


def remember_serial(cfg, serial):
    """A phone connected by USB cable (USB debugging) is a phone of this computer."""
    from . import config
    if serial and ":" not in serial and serial not in cfg.get("wifi_serials", []):
        cfg["wifi_serials"] = list(cfg.get("wifi_serials", [])) + [serial]
        config.save(cfg)


def disconnect_all(adb):
    try:
        _run([adb, "disconnect"], timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


# =========================================================================== direct Wi-Fi (hotspot)

def hotspot_supported():
    """Linux with NetworkManager, and Windows (its "Mobile hotspot", 2026-11-20): the app starts
    the hotspot itself."""
    if sys.platform.startswith("win"):
        return True
    return shutil.which("nmcli") is not None


# ---- Windows: the "Mobile hotspot" through Windows' own interface (user request 2026-11-20: same
# functions as on Linux). It shares this computer's network connection; the normal Wi-Fi stays.
WIN_HOTSPOT_NET = "192.168.137.0/24"      # Windows' fixed network for the Mobile hotspot

_WIN_TETHER = r"""
$null = [Windows.Networking.Connectivity.NetworkInformation,Windows.Networking.Connectivity,ContentType=WindowsRuntime]
$null = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager,Windows.Networking.NetworkOperators,ContentType=WindowsRuntime]
$p = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
if ($p -eq $null) { $p = [Windows.Networking.Connectivity.NetworkInformation]::GetConnectionProfiles() | Select-Object -First 1 }
if ($p -eq $null) { 'NOPROFILE'; exit 0 }
$tm = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($p)
$R = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]
switch ($env:PB_ACTION) {
  'state' { 'STATE ' + [string]$tm.TetheringOperationalState }
  'start' {
    $c = $tm.GetCurrentAccessPointConfiguration()
    $c.Ssid = $env:PB_SSID
    $c.Passphrase = $env:PB_PASS
    AwaitAction ($tm.ConfigureAccessPointAsync($c))
    $r = AwaitOp ($tm.StartTetheringAsync()) $R
    'RESULT ' + [string]$r.Status + ' ' + [string]$r.AdditionalErrorMessage }
  'stop' { $r = AwaitOp ($tm.StopTetheringAsync()) $R; 'RESULT ' + [string]$r.Status }
}
"""
_win_state = {"on": False, "t": -1e9}


def _win_tether(action, **env):
    """(ok, text) – the last line of the script's answer."""
    from . import winps
    try:
        code, out = winps.run(_WIN_TETHER, dict(env, PB_ACTION=action), timeout=90)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    last = out.splitlines()[-1] if out else ""
    return code == 0 and bool(last), last or out


def _win_start_hotspot(ssid, password):
    ok, out = _win_tether("start", PB_SSID=ssid, PB_PASS=password)
    if ok and out.startswith("RESULT Success"):
        _win_state.update(on=True, t=time.monotonic())
        return True, tr("Wi-Fi hotspot '%s' is on (Windows Mobile hotspot).", ssid)
    if out == "NOPROFILE" or out.startswith("PSERROR"):
        if out.startswith("PSERROR"):
            return False, tr("Windows did not start the Mobile hotspot (%s). Switch it on in the settings (button "
                             "below) instead.", out[len("PSERROR"):].strip() or "?")
        return False, tr("Windows starts its Mobile hotspot only while this computer has a network "
                         "connection. Switch it on in the settings (button below) instead.")
    detail = out[len("RESULT "):].strip() if out.startswith("RESULT ") else out
    return False, tr("Windows did not start the Mobile hotspot (%s). Switch it on in the settings (button "
                     "below) instead.", detail or "?")


def _win_stop_hotspot():
    ok, out = _win_tether("stop")
    _win_state.update(on=False, t=time.monotonic())
    return ok and out.startswith("RESULT Success"), "" if ok else out


def _win_hotspot_active(max_age=15.0):
    """Asked at most every `max_age` seconds (each question starts PowerShell)."""
    if time.monotonic() - _win_state["t"] > max_age:
        ok, out = _win_tether("state")
        _win_state.update(on=ok and out == "STATE On", t=time.monotonic())
    return _win_state["on"]


def _win_neighbours():
    """[(ip, mac)] from Windows' neighbour table (arp -a): dynamic entries only."""
    try:
        r = subprocess.run(["arp", "-a"], capture_output=True, timeout=5,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for m in re.finditer(r"^\s*(\d{1,3}(?:\.\d{1,3}){3})\s+([0-9a-f]{2}(?:-[0-9a-f]{2}){5})\s+(\S+)",
                         r.stdout.decode("utf-8", "replace"), re.M | re.I):
        if m.group(2).lower() != "ff-ff-ff-ff-ff-ff" and not m.group(1).endswith(".255"):
            out.append((m.group(1), m.group(2).lower().replace("-", ":")))
    return out


def new_hotspot_credentials():
    ssid = "PhoneBackup-" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(4))
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"     # no 0/O/1/l: easy to type on the phone
    password = "".join(secrets.choice(alphabet) for _ in range(12))
    return ssid, password


def wifi_qr_text(ssid, password):
    """Text for a Wi-Fi QR code (the phone camera joins the network directly)."""
    def esc(s):
        return re.sub(r'([\\;,:"])', r"\\\1", s)
    return f"WIFI:T:WPA;S:{esc(ssid)};P:{esc(password)};;"


def _nmcli(args, timeout=60):
    r = _run(["nmcli"] + args, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace").strip()


def _nmcli_stdin(args, commands, timeout=30):
    """nmcli with commands on stdin (interactive editor) - so secrets never appear in the
    process list (`ps` shows every program's arguments to all users)."""
    r = subprocess.run(["nmcli"] + args, input="\n".join(commands + ["quit", ""]).encode(),
                       capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)
    return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace").strip()


def _hotspot_profile(dev, ssid, password, band):
    """Create the hotspot profile; the password goes in through stdin, not as an argument."""
    if any(c in v for v in (ssid, password, dev) for c in "\r\n"):
        raise ValueError("line break in hotspot settings")
    cmds = [f"set connection.interface-name {dev}", "set connection.autoconnect no",
            f"set 802-11-wireless.ssid {ssid}", "set 802-11-wireless.mode ap",
            "set ipv4.method shared",
            "set 802-11-wireless-security.key-mgmt wpa-psk",
            "set 802-11-wireless-security.proto rsn",
            "set 802-11-wireless-security.pairwise ccmp",
            "set 802-11-wireless-security.group ccmp",
            f"set 802-11-wireless-security.psk {password}",
            "save persistent"]
    if band:
        cmds.insert(4, f"set 802-11-wireless.band {band}")
    code, out = _nmcli_stdin(["connection", "edit", "type", "wifi", "con-name", HOTSPOT_CON], cmds)
    check, _ = _nmcli(["-g", "connection.id", "connection", "show", HOTSPOT_CON], timeout=15)
    return check == 0, out


def wifi_interface():
    code, out = _nmcli(["-t", "-f", "DEVICE,TYPE", "device"], timeout=15)
    if code != 0:
        return None
    for line in out.splitlines():
        dev, _, typ = line.rpartition(":")
        if typ == "wifi" and dev and not dev.startswith("p2p-"):
            return dev
    return None


def hotspot_active():
    if sys.platform.startswith("win"):
        return _win_hotspot_active()
    if not shutil.which("nmcli"):
        return False
    try:
        code, out = _nmcli(["-t", "-f", "NAME", "connection", "show", "--active"], timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return code == 0 and HOTSPOT_CON in out.splitlines()


def hotspot_networks():
    """The IPv4 networks of the running Direct Wi-Fi (e.g. 10.42.0.0/24), [] when it is off."""
    import ipaddress
    if sys.platform.startswith("win"):
        return [ipaddress.ip_network(WIN_HOTSPOT_NET)] if _win_hotspot_active() else []
    if not shutil.which("nmcli"):
        return []
    try:
        code, out = _nmcli(["-g", "IP4.ADDRESS", "connection", "show", HOTSPOT_CON], timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    nets = []
    if code == 0:
        for part in out.replace("|", "\n").split():
            try:
                nets.append(ipaddress.ip_interface(part.strip()).network)
            except ValueError:
                pass
    return nets


def over_hotspot(address, networks):
    """Does the phone address ('10.42.0.23:5555') lie in the Direct Wi-Fi network?"""
    import ipaddress
    host = (address or "").rpartition(":")[0].strip("[]") or (address or "")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in n for n in networks)


def hotspot_clients(networks):
    """IPv4 addresses of devices that joined the Direct Wi-Fi (from the computer's neighbour table)."""
    import ipaddress
    if networks and sys.platform.startswith("win"):
        found = []
        for ip_s, _mac in _win_neighbours():
            try:
                ip = ipaddress.ip_address(ip_s)
            except ValueError:
                continue
            if any(ip in n for n in networks) and ip_s not in found and not ip_s.endswith(".1"):
                found.append(ip_s)         # .1 = this computer itself
        return found
    if not networks or not shutil.which("ip"):
        return []
    try:
        r = subprocess.run(["ip", "-4", "neigh", "show"], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if not parts or parts[-1] in ("FAILED", "INCOMPLETE") or "lladdr" not in parts:
            continue
        try:
            ip = ipaddress.ip_address(parts[0])
        except ValueError:
            continue
        if any(ip in n for n in networks) and parts[0] not in found:
            found.append(parts[0])
    return found


def start_hotspot(ssid, password):
    """Linux: start the hotspot via NetworkManager. Returns (ok, message).

    Tries 5 GHz first (faster), then lets NetworkManager choose. The profile is kept, so the phone
    rejoins the same network automatically next time.
    """
    if sys.platform.startswith("win"):
        return _win_start_hotspot(ssid, password)
    if not shutil.which("nmcli"):
        return False, tr("NetworkManager (nmcli) was not found - start a hotspot in the system "
                         "settings.")
    dev = wifi_interface()
    if not dev:
        return False, tr("No Wi-Fi adapter found.")
    msg = ""
    for band in ("a", ""):
        try:
            _nmcli(["connection", "delete", HOTSPOT_CON], timeout=15)    # our own old profile
            made, msg = _hotspot_profile(dev, ssid, password, band)
            code = 1
            if made:
                code, msg = _nmcli(["connection", "up", HOTSPOT_CON], timeout=60)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            code, msg = 1, str(e)
        if code == 0:
            return True, (tr("5 GHz hotspot '%s' is on (%s).", ssid, dev) if band
                          else tr("Wi-Fi hotspot '%s' is on (%s).", ssid, dev))
        try:      # remove the half-made 5 GHz profile before trying without band
            _nmcli(["connection", "delete", HOTSPOT_CON], timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass
    return False, msg or tr("The hotspot could not be started.")


def stop_hotspot():
    """Returns (ok, message). The normal Wi-Fi reconnects by itself afterwards."""
    if sys.platform.startswith("win"):
        return _win_stop_hotspot()
    try:
        code, msg = _nmcli(["connection", "down", HOTSPOT_CON], timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return code == 0, msg


def open_windows_hotspot_settings():
    import os
    os.startfile("ms-settings:network-mobilehotspot")  # type: ignore[attr-defined]

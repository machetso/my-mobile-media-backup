"""Is a known phone near? (user request 2026-11-17) No Qt here.

Three ways, all only DETECT the phone – nothing is copied and nothing is switched on:

1. Same Wi-Fi: whenever a phone is connected over Wi-Fi (Wireless debugging or the phone app) its
   address and hardware (MAC) address are remembered (cfg["presence_wifi"], one entry per network –
   Android uses another hardware address in every Wi-Fi; also when the phone checks in). Later a single UDP
   packet to that address makes the computer ask the network "who has it?" (ARP); if the phone with
   the same hardware address answers, it is in the Wi-Fi – also with the screen off.
2. Bluetooth: a phone that is paired with this computer over Bluetooth (system settings) and has the
   name of a known phone is asked for its name (Linux: `hcitool name`, no connection is made). It
   only answers when it is in range (about 10 m).
3. Phone app "Backup requests from the computer" (switched on in the app): the app announces itself
   anonymously in the Wi-Fi (_phonebkpask._tcp, tokens like backup mode). The computer can then ask
   for a backup (send_ask); the phone shows "Allow backup?".

A found phone: {"name", "how": "wifi"|"bluetooth"|"app", "entry": paired phone entry or None,
                "ask": "ip:port" when the phone app can be asked,
                "auto": the app allows a backup without asking (one click on the computer),
                "self": the app allows automatic backups (the computer starts them by itself)}.

The phone app also answers "how many photos and videos are new since the last backup?"
(ask_new, user request 2026-11-20) – only a number, no file names.
"""

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.request

from . import companion, config

ASK_TYPE = "_phonebkpask._tcp"
ASK_PORT = 47825
_NO_WINDOW = 0x08000000 if sys.platform.startswith("win") else 0


def _run(args, timeout=10):
    return subprocess.run(args, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)


# =========================================================================== 1. same Wi-Fi

def mac_of(ip):
    """Hardware address of `ip` in the computer's neighbour table ('' if unknown / not answering)."""
    if not ip:
        return ""
    try:
        if sys.platform.startswith("linux"):
            out = _run(["ip", "neigh", "show", ip], timeout=5).stdout.decode("utf-8", "replace")
            for m in re.finditer(r"lladdr\s+([0-9a-f:]{17})\s+(\w+)", out, re.I):   # one line per interface
                if m.group(2).upper() in ("REACHABLE", "DELAY", "PROBE", "STALE", "PERMANENT"):
                    return m.group(1).lower()
            return ""
        out = _run(["arp", "-a", ip], timeout=5).stdout.decode("utf-8", "replace")
        m = re.search(r"([0-9a-f]{2}([-:])(?:[0-9a-f]{2}\2){4}[0-9a-f]{2})", out, re.I)
        return m.group(1).replace("-", ":").lower() if m else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _poke(ip):
    """One small UDP packet: the computer must find the phone's hardware address (ARP) for it."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(b"\0", (ip, 9))
    except OSError:
        pass


WIFI_PER_PHONE = 6       # networks remembered per phone (home, office, …)


def _wkey(e):
    """A remembered Wi-Fi entry's phone: its pairing id (two phones of the same model, 2026-11-24),
    else its name (entries from before)."""
    return e.get("id") or e.get("name")


def remember_wifi(cfg, name, address, pid=None):
    """Called while a phone is connected over Wi-Fi ('ip:port' or 'ip') and when it checks in.
    Android uses another hardware address in every Wi-Fi (user test 2026-11-24: home and office
    differ), so one entry per network is kept: up to WIFI_PER_PHONE per phone, newest first."""
    ip = str(address or "").rsplit(":", 1)[0] if address and address.count(":") == 1 else str(address or "")
    try:
        socket.inet_aton(ip)
    except OSError:
        return False
    mac = mac_of(ip)
    if not mac:
        return False
    old = list(cfg.get("presence_wifi", []))
    rest = [e for e in old if e.get("mac") != mac]
    me = pid or name

    def mine_(e):                          # an entry without id of the same name was this phone before
        return _wkey(e) == me or (pid and not e.get("id") and e.get("name") == name)
    mine = [e for e in rest if mine_(e)][:WIFI_PER_PHONE - 1]
    new = {"name": name, "ip": ip, "mac": mac}
    if pid:
        new["id"] = pid
    lst = [new] + mine + [e for e in rest if not mine_(e)]
    if lst != old:
        cfg["presence_wifi"] = lst
        config.save(cfg)
    return True


_FRESH = ("REACHABLE", "DELAY")

# Windows' neighbour table WITH its states (Reachable, Stale, …) – the same information as Linux'
# `ip neigh`. `arp -a` has no state: every remembered entry looked "just answered", so a phone that had
# left the Wi-Fi still counted as nearby (user 2026-12-20: "another phone is near").
_WIN_NEIGH = r"""
Get-NetNeighbor -AddressFamily IPv4 -ErrorAction Stop | Where-Object { $_.LinkLayerAddress } |
  ForEach-Object { 'N ' + $_.IPAddress + ' ' + $_.LinkLayerAddress + ' ' + $_.State }
"""


def parse_win_neighbours(text):
    """Lines 'N ip mac state' → {mac: (ip, fresh)}; None if the script failed."""
    if "PSERROR" in text or not text.strip():
        return None
    out = {}
    for m in re.finditer(r"^N (\d+\.\d+\.\d+\.\d+) ([0-9a-f]{2}(?:[-:][0-9a-f]{2}){5}) (\w+)\s*$", text, re.I | re.M):
        mac, fresh = m.group(2).replace("-", ":").lower(), m.group(3).upper() in _FRESH
        if mac == "00:00:00:00:00:00" or mac.startswith("01:00:5e") or mac == "ff:ff:ff:ff:ff:ff":
            continue                               # incomplete / multicast / broadcast
        if fresh or mac not in out:
            out[mac] = (m.group(1), fresh)
    return out


_WIN_TABLE = {"t": -9.0, "table": None}


def _win_neighbours(max_age=1.0):
    """Windows' neighbour table; one reading takes ~1.5 s, so the checks of several phones in the same
    moment share it (check_wifi waits longer than max_age between its rounds)."""
    if time.monotonic() - _WIN_TABLE["t"] < max_age:
        return _WIN_TABLE["table"]
    from . import winps
    try:
        _code, text = winps.run(_WIN_NEIGH, timeout=20)
        table = parse_win_neighbours(text)
    except (OSError, subprocess.SubprocessError):
        table = None
    _WIN_TABLE.update(t=time.monotonic(), table=table)
    return table


def _neighbours():
    """{hardware address: (ip, answered just now)} from the computer's neighbour table."""
    out = {}
    try:
        if sys.platform.startswith("linux"):
            text = _run(["ip", "-4", "neigh", "show"], timeout=5).stdout.decode("utf-8", "replace")
            for m in re.finditer(r"^(\S+)\s.*?lladdr\s+([0-9a-f:]{17})\s+(\w+)", text, re.I | re.M):
                mac, fresh = m.group(2).lower(), m.group(3).upper() in _FRESH
                if fresh or mac not in out:
                    out[mac] = (m.group(1), fresh)
        else:
            win = _win_neighbours() if sys.platform.startswith("win") else None
            if win is not None:
                return win
            text = _run(["arp", "-a"], timeout=5).stdout.decode("utf-8", "replace")
            for m in re.finditer(r"(\d+\.\d+\.\d+\.\d+)\s+([0-9a-f]{2}([-:])(?:[0-9a-f]{2}\3){4}[0-9a-f]{2})", text, re.I):
                out[m.group(2).replace("-", ":").lower()] = (m.group(1), True)
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def _reachable(ip, mac):
    """The neighbour entry must be fresh (the phone answered just now) – Linux and Windows."""
    if sys.platform.startswith("win"):
        win = _win_neighbours()
        if win is not None:
            hit = win.get(mac)
            return bool(hit and hit[0] == ip and hit[1])
    if sys.platform.startswith("linux"):
        try:
            out = _run(["ip", "neigh", "show", ip], timeout=5).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError):
            return False
        # one line per interface (user test 2026-11-24: laptop on cable AND Wi-Fi – the cable's line
        # said STALE, the Wi-Fi's REACHABLE; only the first one was read)
        return any(m.group(1).lower() == mac and m.group(2).upper() in _FRESH
                   for m in re.finditer(r"lladdr\s+([0-9a-f:]{17})\s+(\w+)", out, re.I))
    return mac_of(ip) == mac


def check_wifi(cfg, wait=1.5):
    """Remembered phones that answer in the Wi-Fi right now: [(name, pairing id or None)]. Every remembered network of a
    phone is tried; a phone that got a new address in the same network (DHCP) is found by its
    hardware address in the neighbour table."""
    entries = [dict(e) for e in cfg.get("presence_wifi", [])]      # cfg itself is not changed here
    if not entries:
        return []
    table = _neighbours()
    for e in entries:                           # moved inside the same network: poke the new address too
        hit = table.get(e.get("mac", ""))
        if hit and hit[0] != e["ip"]:
            e["ip"] = hit[0]
    for ip in {e["ip"] for e in entries}:
        _poke(ip)
    time.sleep(wait)
    found = {}                                  # phone key → (name, id)
    for _ in range(2):
        for e in entries:
            if _wkey(e) not in found and _reachable(e["ip"], e["mac"]):
                found[_wkey(e)] = (e["name"], e.get("id"))
        if len(found) == len({_wkey(e) for e in entries}):
            break
        for e in entries:
            if _wkey(e) not in found:
                _poke(e["ip"])
        time.sleep(wait)
    return list(found.values())


def wifi_ip(cfg, name, pid=None):
    """The address of `name` in the network it answers in right now (newest remembered first)."""
    table = _neighbours()
    for e in cfg.get("presence_wifi", []):
        hit = table.get(e.get("mac", "")) if (e.get("id") == pid if pid and e.get("id")
                                               else e.get("name") == name) else None
        if hit and hit[1]:
            return hit[0]
    return None


# =========================================================================== 2. Bluetooth

# ---- Windows (user request 2026-11-20: the same functions as on Linux) – Windows' own interfaces
_WIN_PAIRED = r"""
Get-PnpDevice -Class Bluetooth -ErrorAction SilentlyContinue | ForEach-Object { $_.InstanceId + [char]9 + $_.FriendlyName }
"""
_WIN_NEAR = r"""
$null = [Windows.Devices.Bluetooth.BluetoothDevice,Windows.Devices.Bluetooth,ContentType=WindowsRuntime]
$null = [Windows.Devices.Bluetooth.Rfcomm.RfcommDeviceServicesResult,Windows.Devices.Bluetooth,ContentType=WindowsRuntime]
$d = AwaitOp ([Windows.Devices.Bluetooth.BluetoothDevice]::FromBluetoothAddressAsync([uint64]$env:PB_ADDR)) ([Windows.Devices.Bluetooth.BluetoothDevice])
if ($d -eq $null) { 'NONE'; exit 0 }
$r = AwaitOp ($d.GetRfcommServicesAsync([Windows.Devices.Bluetooth.BluetoothCacheMode]::Uncached)) ([Windows.Devices.Bluetooth.Rfcomm.RfcommDeviceServicesResult])
'ERROR ' + [string]$r.Error + ' ' + $r.Services.Count
"""


def _win_paired_bluetooth(text=None):
    """[(address 'AA:BB:…', name)] from Windows' device list ("BTHENUM\\DEV_A0B1C2D3E4F5…")."""
    if text is None:
        from . import winps
        try:
            _code, text = winps.run(_WIN_PAIRED, timeout=20)
        except (OSError, subprocess.SubprocessError):
            return []
    out = []
    for ln in text.splitlines():
        inst, _tab, name = ln.strip().partition("\t")
        m = re.search(r"DEV_([0-9A-F]{12})", inst, re.I)
        if m and name.strip():
            a = m.group(1).upper()
            addr = ":".join(a[i:i + 2] for i in range(0, 12, 2))
            if all(addr != x for x, _n in out):
                out.append((addr, name.strip()))
    return out


def _win_bluetooth_near(addr):
    """The phone answers a service query that is not taken from the cache – only when it is in range
    with Bluetooth on (like Linux's name request). No connection to an app is made."""
    from . import winps
    try:
        _code, out = winps.run(_WIN_NEAR, {"PB_ADDR": int(addr.replace(":", ""), 16)}, timeout=30)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return out.splitlines()[-1].startswith("ERROR Success") if out else False


def paired_bluetooth():
    """[(address, name)] of the devices paired with this computer over Bluetooth (Linux, Windows)."""
    if sys.platform.startswith("win"):
        return _win_paired_bluetooth()
    if not sys.platform.startswith("linux") or not companion.shutil_which("bluetoothctl"):
        return []
    try:
        out = _run(["bluetoothctl", "devices", "Paired"], timeout=5).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return []
    return re.findall(r"^Device\s+([0-9A-F:]{17})\s+(.+?)\s*$", out, re.M | re.I)


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").casefold())


def bluetooth_candidates(names, paired=None):
    """{phone name: bluetooth address} for paired Bluetooth devices whose name contains the name of
    a known phone ("Pixel 10 Pro" matches "Sam's Pixel 10 Pro")."""
    out = {}
    for addr, bt_name in (paired_bluetooth() if paired is None else paired):
        for n in names:
            if _norm(n) and _norm(n) in _norm(bt_name):
                out.setdefault(n, addr)
    return out


def bluetooth_near(addr):
    """True if the device answers a name request (in range, Bluetooth on). No connection is made."""
    if sys.platform.startswith("win"):
        return _win_bluetooth_near(addr)
    if not companion.shutil_which("hcitool"):
        return False
    try:
        r = _run(["hcitool", "name", addr], timeout=12)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(r.stdout.strip())


def check_bluetooth(names):
    return [n for n, addr in bluetooth_candidates(names).items() if bluetooth_near(addr)]


def bluetooth_possible():
    if sys.platform.startswith("win"):
        return True
    return sys.platform.startswith("linux") and bool(companion.shutil_which("hcitool"))


# =========================================================================== 3. phone app asks

def ask_proof(secret, pc_id, nonce, expiry, auto=False):
    msg = f"fmb-ask:{pc_id}:{nonce}:{expiry}" + (":auto" if auto else "")
    return companion._hmac(secret, msg)[:16].hex()


def check_app(cfg):
    """Paired phones whose app waits for backup requests:
    [(entry, 'ip:port', allowed without asking, also starts by itself)]."""
    entries = companion.phones(cfg)
    if not entries:
        return []
    found = []
    for txt, addr in companion.discover(service_type=ASK_TYPE):
        try:
            tokens = [bytes.fromhex(t) for t in txt.get("t", "").split(".") if t]
        except ValueError:
            continue
        hit = companion.match_token(entries, tokens)
        if hit and all(hit is not f[0] for f in found):
            allow = txt.get("a") == "1"
            # app before 0.9.9.0 (v=1): "Automatic backup" meant both
            by_itself = txt.get("s") == "1" if txt.get("v", "1") != "1" else allow
            found.append((hit, addr, allow, by_itself))
    return found


def new_proof(secret, pc_id, nonce, expiry, since, folders, ready=""):
    msg = f"fmb-new:{pc_id}:{nonce}:{expiry}:{int(since)}:" + "|".join(folders) + f":{ready}"
    return companion._hmac(secret, msg)[:16].hex()


def known_proof(secret, pc_id, nonce, expiry, k):
    return companion._hmac(secret, f"fmb-known:{pc_id}:{nonce}:{expiry}:{k}")[:16].hex()


def send_known(cfg, entry, address, k, d, timeout=20):
    """Give the nearby phone the backup's file list (version k, base64 d); returns its counts or None."""
    pc_id, _name = companion.pc_identity(cfg)
    nonce = secrets.token_hex(8)
    expiry = int(time.time()) + 300
    body = json.dumps({"pc": pc_id, "n": nonce, "e": expiry, "k": k, "d": d,
                       "p": known_proof(entry["secret"], pc_id, nonce, expiry, k)}).encode()
    req = urllib.request.Request(f"http://{address}/known", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            ans = json.loads(r.read(4096).decode("utf-8") or "{}")
    except (OSError, ValueError):
        return None
    return counts_of(ans)


def ask_new(cfg, entry, address, since, folders, ready="", timeout=6, known=("", "")):
    """How many photos and videos came onto the phone (into `folders`) after `since` (unix s)?
    ready = can this computer start a backup of it ("" yes, "no_backup", "no_drive", "busy") – the
    phone shows it at its "Back up now" button (user request 2026-11-20).
    known = (version, base64 list) of the backup's file list (knownlist.current): the phone counts
    what is not in it; it is sent only when the phone has another version (user request 2026-11-23).
    Returns (photos, videos, bytes), or None when the phone cannot tell (no access / old app / no answer)."""
    pc_id, _name = companion.pc_identity(cfg)
    nonce = secrets.token_hex(8)
    expiry = int(time.time()) + 300
    folders = [str(f).strip("/") for f in folders if str(f).strip("/")]
    body = json.dumps({"pc": pc_id, "n": nonce, "e": expiry, "s": int(since), "f": folders, "r": ready,
                       "k": known[0],
                       "p": new_proof(entry["secret"], pc_id, nonce, expiry, since, folders, ready)}).encode()
    req = urllib.request.Request(f"http://{address}/new", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            ans = json.loads(r.read(4096).decode("utf-8") or "{}")
    except (OSError, ValueError):
        return None
    if known[0] and ans.get("k", known[0]) != known[0]:     # the phone has another list (or none)
        got = send_known(cfg, entry, address, *known)
        if got is not None:
            return got
    return counts_of(ans)


def counts_of(ans):
    """(photos, videos, bytes) from the phone app's answer, or None (unknown / no access).
    bytes is None for a phone app that does not send the size."""
    p, v, b = ans.get("photos"), ans.get("videos"), ans.get("bytes")
    if isinstance(p, int) and isinstance(v, int) and p >= 0 and v >= 0:
        return p, v, (b if isinstance(b, int) and b >= 0 else None)
    return None


def send_ask(cfg, entry, address, timeout=8, auto=False):
    """Ask the phone for a backup: 'asked' (the phone shows "Allow backup?"), 'running' (backup
    mode is already on); auto=True (automatic backup): 'started' (backup mode switched on without a
    tap) or 'not_auto' (automatic backup is off on the phone – nothing shown there).
    Raises OSError / ValueError if the phone does not accept it."""
    pc_id, _name = companion.pc_identity(cfg)
    nonce = secrets.token_hex(8)
    expiry = int(time.time()) + 300
    body = json.dumps({"pc": pc_id, "n": nonce, "e": expiry, "auto": bool(auto),
                       "p": ask_proof(entry["secret"], pc_id, nonce, expiry, auto)}).encode()
    req = urllib.request.Request(f"http://{address}/ask", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # local network: no proxy
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read(4096).decode("utf-8") or "{}").get("state", "asked")


# =========================================================================== automatic backup

AUTO_EVERY_S = 3600       # at most one automatic backup per phone and hour (user choice 2026-11-17)
# the phone app counts what is new first (check-in version 3, user request 2026-11-24): after a complete
# backup a short pause only; after a backup that did not finish the hour stays (no endless retries)
AUTO_MIN_S = 600


def auto_phones(cfg):
    """Phones whose app allows automatic backup (seen in its announcement): {name: last seen}."""
    return dict(cfg.get("auto_phones") or {})


def note_auto(cfg, name, on):
    lst = auto_phones(cfg)
    if on and name not in lst:
        lst[name] = int(time.time())
    elif not on and name in lst:
        lst.pop(name)
    else:
        return
    cfg["auto_phones"] = lst
    config.save(cfg)


def note_modes(cfg, name, allow=None, homes=None, unrestricted=None):
    """What the phone app last said (Auto backup requirements, 2026-11-23): "Allow without asking",
    number of home Wi-Fis, battery unrestricted. None = not reported this time (kept as it was)."""
    if not name:
        return
    allm = dict(cfg.get("phone_modes") or {})
    cur = dict(allm.get(name) or {})
    new = dict(cur)
    if allow is not None:
        new["a"] = bool(allow)
    if homes is not None:
        new["w"] = int(homes)
    if unrestricted is not None:
        new["b"] = bool(unrestricted)
    if new != cur:
        allm[name] = new
        cfg["phone_modes"] = allm
        config.save(cfg)


def modes(cfg, *names):
    """{"a": allow without asking, "w": home Wi-Fis, "b": battery unrestricted} last reported by
    the phone with one of these keys – pairing id first, then names (phonelink.state_key) ({} = never)."""
    allm = cfg.get("phone_modes") or {}
    for n in names:
        m = allm.get(n) if n else None
        if m:
            return dict(m)
    return {}


def auto_due(cfg, name, now=None, every=AUTO_EVERY_S):
    """May an automatic backup of this phone start now? (last automatic start at least `every` ago)"""
    now = time.time() if now is None else now
    return now - float((cfg.get("auto_last") or {}).get(name, 0)) >= every


def auto_started(cfg, name, now=None):
    cfg.setdefault("auto_last", {})[name] = int(time.time() if now is None else now)
    config.save(cfg)


# =========================================================================== all together

def known_names(cfg):
    """Names of the phones this computer knows (backups, paired phone app, remembered Wi-Fi)."""
    names = []
    for e in (cfg.get("phones") or {}).values():
        for n in (e.get("model"), e.get("phone")):
            if n and n not in names:
                names.append(n)
    for p in companion.phones(cfg):
        if p.get("name") and p["name"] not in names:
            names.append(p["name"])
    for e in cfg.get("presence_wifi", []):
        if e.get("name") and e["name"] not in names:
            names.append(e["name"])
    return names


def scan(cfg, bluetooth=True):
    """Every way at once (takes a few seconds – run it in a thread). [found phone], app first."""
    found = []

    def add(name, how, entry=None, ask=None, auto=False, by_itself=False):
        pid = (entry or {}).get("phone_id")
        for f in found:
            # two phones of the same model (2026-11-24): the pairing tells them apart
            same = f.get("id") == pid if (pid and f.get("id")) else _norm(f["name"]) == _norm(name)
            if same:
                if ask and not f.get("ask"):
                    f.update(how=how, entry=entry, ask=ask, auto=auto, self=by_itself, id=pid or f.get("id"))
                return
        found.append({"name": name, "how": how, "entry": entry, "ask": ask, "auto": auto, "self": by_itself,
                      "id": pid})

    for entry, addr, auto, by_itself in check_app(cfg):
        add(entry.get("name") or "Phone", "app", entry, addr, auto, by_itself)
    pairs = companion.phones(cfg)
    for name, pid in check_wifi(cfg):
        if pid:
            entry = next((p for p in pairs if p.get("phone_id") == pid), None)
        else:                                      # remembered before pairing ids: only a clear name
            named = [p for p in pairs if _norm(p.get("name")) == _norm(name)]
            entry = named[0] if len(named) == 1 else None
        ask = None
        if entry:                                  # mDNS blocked? the app may still listen
            ip = wifi_ip(cfg, name, pid)
            if ip and companion._port_open(f"{ip}:{ASK_PORT}", timeout=0.8):
                ask = f"{ip}:{ASK_PORT}"
        k = (entry or {}).get("phone_id") or name
        on = bool(entry) and (k in auto_phones(cfg) or name in auto_phones(cfg))
        add(name, "wifi", entry, ask, on, on)
    if bluetooth and os.environ.get("PHONEBACKUP_NO_BLUETOOTH") is None:
        for name in check_bluetooth(known_names(cfg)):
            add(name, "bluetooth")
    return found


KEEP_S = 200        # a phone missing from the searches stays shown this long (about 3 searches)


def keep_seen(seen, found, now=None, keep=KEEP_S):
    """Steady "phone is nearby" line (user report 2026-11-20: it vanished and came back while the
    phone lay next to the computer – Wi-Fi/Bluetooth searches miss a phone now and then).
    seen: {norm name: (last seen, entry)} – updated in place. Returns the phones to show: the ones
    found now, plus the ones found within `keep` seconds (their last result)."""
    now = time.time() if now is None else now
    def k(f):                                  # two phones of the same model: by pairing id
        return f.get("id") or _norm(f["name"])
    for f in found:
        seen[k(f)] = (now, f)
    for key in [key for key, (t, _) in seen.items() if now - t > keep]:
        seen.pop(key)
    names = {k(f) for f in found}
    return list(found) + [f for key, (t, f) in seen.items() if key not in names]


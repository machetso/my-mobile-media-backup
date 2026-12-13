"""Which backup belongs to which paired phone (user request 2026-11-24: two phones of the same model,
e.g. two Pixel 10 Pro, must not be mixed up by the automatic parts of the program).

The model name alone cannot tell two phones of the same model apart. Every backup folder remembers
its phone in .phonebackup/phone.json (phoneid: serial numbers + the phone app's ids), and every
pairing knows its phone_id (and, once seen over the cable, its serial). This module joins the two:

* backups_for(cfg, name, pid, serial): the backups of a phone – by name first; when two or more
  backups have that name, only the ones whose folder knows this phone app / serial number;
* pairing_for_backup(cfg, key, e): the paired phone app of a backup;
* state_key(name, pid): the key under which per-phone state (check-ins, "Allow without asking",
  last automatic backup, Wi-Fi address) is kept – the pairing id when there is one.

The ids of a backup are read from phone.json on its connected drives and kept in the settings
(e["app_ids"], e["serials"]), so they are also known while the drives are not connected.
No Qt here.
"""

import os
import time

from . import companion, config, phoneid, setfolders

_CACHE = {}            # backup folder → (time read, Record or None)
_CACHE_S = 60


def _norm(s):
    return (s or "").strip().casefold()


def _same_name(name, e):
    return any(n and (_norm(n) == _norm(name) or companion.same_phone_name(name, n))
               for n in (e.get("model"), e.get("phone")))


def _load(folder):
    now = time.monotonic()
    hit = _CACHE.get(folder)
    if hit and now - hit[0] < _CACHE_S:
        return hit[1]
    rec = phoneid.load(folder) if os.path.isdir(folder) else None
    _CACHE[folder] = (now, rec)
    return rec


def ids_of(cfg, key, e):
    """(app ids, serial numbers) of the phone of backup `key` (entry `e`): from phone.json on its
    connected drives, remembered in the settings for when they are not connected."""
    apps, serials = list(e.get("app_ids") or []), list(e.get("serials") or [])
    changed = False
    for d in e.get("destinations") or []:
        rec = _load(os.path.join(d, setfolders.rel(e.get("phone", ""), e.get("owner", ""))))
        if rec is None:
            continue
        for v in rec.app_ids:
            if v and v not in apps:
                apps.append(v)
                changed = True
        for v in rec.serials:
            if v and ":" not in v and v not in serials:
                serials.append(v)
                changed = True
    if changed:
        stored = (cfg.get("phones") or {}).get(key)
        if stored is not None:
            stored["app_ids"], stored["serials"] = apps, serials
            config.save(cfg)
    return apps, serials


def _pairing(cfg, pid):
    return next((p for p in companion.phones(cfg) if pid and p.get("phone_id") == pid), None)


def _belongs(cfg, key, e, pid, serial):
    """True: the backup's folder knows this phone; False: it knows another phone; None: not known."""
    apps, serials = ids_of(cfg, key, e)
    if serial is None and pid:
        serial = (_pairing(cfg, pid) or {}).get("serial")
    if (pid and pid in apps) or (serial and serial in serials):
        return True
    if serial and serials:                   # the serial number decides when both sides know it
        return False
    return None                              # only app ids differ: a reinstalled app gets a new id


def backups_for(cfg, phones, name, pid=None, serial=None, key_of=None):
    """[(key, entry)] of the backups of phone `name` (pairing id `pid`, serial number `serial`).
    phones: the backup entries (lastbackup.phones); key_of(entry) → its key."""
    hits = [(key_of(e), e) for e in phones if _same_name(name, e)]
    if not (pid or serial) or not hits:
        return hits
    known = [(k, e) for k, e in hits if _belongs(cfg, k, e, pid, serial)]
    if known:
        return known
    if len(hits) == 1:
        # one backup of this model: it is the one – unless its folder certainly knows another phone
        k, e = hits[0]
        return [] if _belongs(cfg, k, e, pid, serial) is False else hits
    # several backups of this model, none known to belong to this phone: only those that may be it
    return [(k, e) for k, e in hits if _belongs(cfg, k, e, pid, serial) is None]


def pairing_for_backup(cfg, key, e):
    """The paired phone app of backup `key`: the pairing its folder knows (app id / serial), else the
    one pairing with its name (None when there are several of that name and none is known)."""
    apps, serials = ids_of(cfg, key, e)
    pairs = companion.phones(cfg)
    known = [p for p in pairs if p.get("phone_id") in apps or (p.get("serial") and p.get("serial") in serials)]
    if known:
        return known[-1]                         # the newest pairing (save_phone appends)
    named = [p for p in pairs if _same_name(p.get("name") or "", e)]
    if len(named) == 1 and _belongs(cfg, key, e, named[0].get("phone_id"), named[0].get("serial")) is not False:
        return named[0]
    return None                                  # none, or several of this model and none known


def state_key(name, pid=None):
    """Per-phone state is kept under the pairing id when there is one, else under the name."""
    return pid or name or ""

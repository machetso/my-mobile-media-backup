"""Which phone took a photo or video – and does it belong to this backup? (user request 2026-12-26)

Photos carry the camera's make and model in their EXIF data ("Google" / "Pixel 10 Pro",
"samsung" / "SM-G930F"); phone videos often in their metadata (com.android.model,
com.apple.quicktime.model, ©mod). There is no serial number of the phone in a photo, so only the
MODEL can be compared – a second phone of the same model cannot be told apart.

Files without a model (screenshots, messenger pictures, many videos) are "unknown" and always
count as belonging to the backup.

What the backup's phone is called in the photos is learned:
  * from the photos the program copied straight from the phone's camera folder (index rows that
    did not come from an import) – these show exactly how this phone names itself;
  * from the names of the backup (its phone name, the model from phone.json / the settings) –
    a photo model that matches one of them belongs to the backup.
If neither gives a model, nothing is checked (e.g. an old hard drive imported like a phone:
its photos come from many cameras).

No Qt here.
"""

from __future__ import annotations

import csv
import os
import sqlite3
import struct
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .i18n import tr
from .index import INTERNAL_DIR, BackupIndex
from .layout import safe_name, unique_path
from .media import PHOTO_EXT, RAW_EXT, VIDEO_EXT, _boxes, _read_ifd

MP4_EXT = {".mp4", ".mov", ".3gp", ".3g2", ".m4v"}


# ------------------------------------------------------------------------------- reading

def _ascii_any(buf, e, entry):
    typ, cnt, val = entry
    if typ not in (2, 7) or cnt <= 0 or cnt > 256:
        return ""
    if cnt <= 4:
        raw = bytes(val[:cnt])
    else:
        o = struct.unpack(e + "I", val)[0]
        raw = bytes(buf[o:o + cnt])
    return raw.split(b"\0")[0].decode("utf-8", "ignore").strip()


def tiff_model(buf):
    """(make, model) from a TIFF/EXIF block – ("", "") if there is none."""
    if len(buf) < 8:
        return "", ""
    e = "<" if buf[:2] == b"II" else ">" if buf[:2] == b"MM" else None
    if e is None or struct.unpack(e + "H", buf[2:4])[0] != 42:
        return "", ""
    ifd0 = _read_ifd(buf, struct.unpack(e + "I", buf[4:8])[0], e)
    make = _ascii_any(buf, e, ifd0[0x010F]) if 0x010F in ifd0 else ""
    model = _ascii_any(buf, e, ifd0[0x0110]) if 0x0110 in ifd0 else ""
    return make, model


def _photo_model(path, limit):
    with open(path, "rb") as f:
        data = f.read(limit)
    view = memoryview(data)
    start = 0
    for _ in range(16):
        k = data.find(b"Exif\0\0", start)
        if k < 0:
            break
        got = tiff_model(view[k + 6:])
        if got[1]:
            return got
        start = k + 6
    for sig in (b"II*\0", b"MM\0*"):
        k = data.find(sig)
        if k >= 0:
            got = tiff_model(view[k:])
            if got[1]:
                return got
    return "", ""


_VIDEO_KEYS = {"com.android.model": "model", "com.android.manufacturer": "make",
               "com.apple.quicktime.model": "model", "com.apple.quicktime.make": "make"}


def _text(raw):
    return raw.split(b"\0")[0].decode("utf-8", "ignore").strip()


def _meta(f, s, e, out):
    """moov/meta (QuickTime: keys + ilst; ISO: the same after 4 bytes version/flags)."""
    f.seek(s)
    head = f.read(8)
    if len(head) == 8 and head[4:8] not in (b"hdlr", b"keys", b"ilst"):
        s += 4                                  # ISO full box
    keys = []
    for typ, cs, ce in _boxes(f, s, e):
        if typ == b"keys":
            f.seek(cs)
            data = f.read(min(ce - cs, 64 * 1024))
            if len(data) < 8:
                continue
            n = struct.unpack(">I", data[4:8])[0]
            p = 8
            for _ in range(min(n, 200)):
                if p + 8 > len(data):
                    break
                size = struct.unpack(">I", data[p:p + 4])[0]
                if size < 8:
                    break
                keys.append(data[p + 8:p + size].decode("utf-8", "ignore"))
                p += size
        elif typ == b"ilst":
            for ityp, is_, ie in _boxes(f, cs, ce):
                idx = struct.unpack(">I", ityp)[0]
                if not 1 <= idx <= len(keys) or keys[idx - 1] not in _VIDEO_KEYS:
                    continue
                for dtyp, ds, de in _boxes(f, is_, ie):
                    if dtyp == b"data" and de - ds > 8:
                        f.seek(ds + 8)
                        out.setdefault(_VIDEO_KEYS[keys[idx - 1]], _text(f.read(min(de - ds - 8, 256))))


def _udta(f, s, e, out):
    for typ, cs, ce in _boxes(f, s, e):
        if typ in (b"\xa9mod", b"\xa9mak") and ce - cs > 4:
            f.seek(cs)
            raw = f.read(min(ce - cs, 260))
            n = struct.unpack(">H", raw[:2])[0]
            val = raw[4:4 + n] if 0 < n <= len(raw) - 4 else raw[4:]
            out.setdefault("model" if typ == b"\xa9mod" else "make", _text(val))


def video_model(path):
    """(make, model) from an MP4/MOV file – ("", "") if it does not say."""
    out = {}
    with open(path, "rb") as f:
        end = os.fstat(f.fileno()).st_size
        for typ, s, e in _boxes(f, 0, end):
            if typ != b"moov":
                continue
            for ctyp, cs, ce in _boxes(f, s, e):
                if ctyp == b"meta":
                    _meta(f, cs, ce, out)
                elif ctyp == b"udta":
                    _udta(f, cs, ce, out)
                    for utyp, us, ue in _boxes(f, cs, ce):
                        if utyp == b"meta":
                            _meta(f, us, ue, out)
            break
    return out.get("make", ""), out.get("model", "")


def file_model(path):
    """The model of the phone/camera that made this file ("Pixel 10 Pro"), "" = unknown."""
    ext = os.path.splitext(str(path))[1].lower()
    try:
        if ext in (".jpg", ".jpeg"):
            make, model = _photo_model(path, 256 * 1024)
        elif ext in PHOTO_EXT or ext in RAW_EXT:
            make, model = _photo_model(path, 2 * 1024 * 1024)
        elif ext in MP4_EXT:
            make, model = video_model(path)
        else:
            return ""
    except (OSError, struct.error, ValueError, IndexError):
        return ""
    return display_name(make, model)


def display_name(make, model):
    """"Pixel 10 Pro"; a bare code gets its maker in front ("samsung SM-G930F" stays the model
    when the maker is already in it)."""
    make, model = " ".join(make.split()), " ".join(model.split())
    if not model:
        return ""
    if make and len(model) <= 3 and make.casefold() not in model.casefold():
        return f"{make} {model}"
    return model


# ------------------------------------------------------------------------------- comparing

_MAKERS = ("google", "samsung", "apple", "xiaomi", "huawei", "oneplus", "motorola", "sony", "lg",
           "nokia", "oppo", "vivo", "realme", "honor", "fairphone", "asus", "htc", "zte", "nothing")


def norm(name):
    s = " ".join(str(name or "").casefold().replace("_", " ").split())
    for m in _MAKERS:
        if s.startswith(m + " "):
            s = s[len(m) + 1:]
    return s


def name_matches(model, name):
    """"Pixel 10 Pro" = "Google Pixel 10 Pro"; "Pixel 7" ≠ "Pixel 7 Pro"."""
    a, b = norm(model), norm(name)
    return bool(a and b) and a == b


@dataclass
class Judge:
    """Decides for a model: True = this backup's phone, False = another phone, None = unknown."""
    models: set = field(default_factory=set)      # normalised models of this backup's phone
    phone: str = ""                               # shown name of it

    @property
    def known(self):
        return bool(self.models)

    def __call__(self, model):
        if not model or not self.models:
            return None
        return norm(model) in self.models


def learn(set_dir, sample=60):
    """Models of the photos the program copied straight from the phone's camera folder."""
    from .layout import is_camera_folder
    p = Path(set_dir) / INTERNAL_DIR / "index.sqlite"
    if not p.is_file():
        return Counter()
    try:
        db = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        try:
            rows = db.execute("SELECT source_path, rel_path FROM files WHERE category IN ('photo', 'raw') "
                              "AND source_path NOT LIKE 'import:%' ORDER BY rowid DESC").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return Counter()
    seen = Counter()
    n = 0
    for sp, rel in rows:
        folder = os.path.dirname(str(sp).replace("\\", "/"))
        if not is_camera_folder(folder):
            continue
        m = file_model(Path(set_dir) / rel)
        if m:
            seen[m] += 1
        n += 1
        if n >= sample:
            break
    return seen


def judge_for(names, set_dirs=(), seen_models=()):
    """The Judge of a backup: learned from its folders, else from the names that one of the
    seen models matches. names: phone name, model from phone.json / settings."""
    names = [n for n in names if n]
    learned = Counter()
    for s in set_dirs:
        learned.update(learn(s))
    # the phone's own name is the one most of its camera photos carry (a friend's photo copied
    # into the camera folder, or the old phone's photos moved over, are fewer)
    top = learned.most_common(1)
    models = {norm(top[0][0])} if top else set()
    for m in seen_models:
        if any(name_matches(m, n) for n in names):
            models.add(norm(m))
    for n in names:                    # a name that IS a model the phone uses (phone.json)
        if norm(n) in {norm(m) for m in learned}:
            models.add(norm(n))
    shown = next((m for m in learned.most_common(1)), None)
    return Judge(models, shown[0] if shown else (names[0] if names else ""))


def names_of(set_dirs, cfg=None, phone=""):
    """Names of a backup's phone: its folder name, the model from phone.json and the settings."""
    from . import phoneid
    out = [phone] if phone else []
    for s in set_dirs:
        out.append(Path(s).name)
        rec = phoneid.load(s) if Path(s).is_dir() else None
        if rec is not None and rec.model:
            out.append(rec.model)
    if cfg is not None:
        from . import setfolders
        for s in set_dirs:
            e = (cfg.get("phones") or {}).get(setfolders.key_of(s)) or {}
            out += [e.get("phone", ""), e.get("model", "")]
    return list(dict.fromkeys(n for n in out if n))


# ------------------------------------------------------------------------------- import

def leave_out(paths, names, set_dirs=(), cancel=None, progress=None):
    """For an import: {path: model} of the files made by another phone – they are left out.
    Returns (left_out, judge). Nothing is left out when the phone's model cannot be told."""
    models = {}
    for i, p in enumerate(paths, 1):
        if cancel is not None and cancel.is_set():
            return {}, Judge()
        models[p] = file_model(p)
        if progress is not None:
            progress(i, len(paths))
    judge = judge_for(names, set_dirs, set(models.values()) - {""})
    if not judge.known:
        return {}, judge
    return {p: m for p, m in models.items() if judge(m) is False}, judge


# ------------------------------------------------------------------------------- existing backups

@dataclass
class Scan:
    set_dir: str
    judge: Judge = field(default_factory=Judge)
    foreign: dict = field(default_factory=dict)    # model -> [(rel, size)]
    checked: int = 0
    unknown: int = 0
    cancelled: bool = False


def scan(set_dir, names, cancel=None, progress=None):
    """Photos and videos of a backup folder made by another phone model."""
    res = Scan(str(set_dir))
    p = Path(set_dir) / INTERNAL_DIR / "index.sqlite"
    if not p.is_file():
        return res
    db = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT rel_path, MAX(size) FROM files WHERE category IN "
                          "('photo', 'raw', 'video', 'other-photo', 'other-video') GROUP BY rel_path").fetchall()
    finally:
        db.close()
    rows = [(rel, size) for rel, size in rows
            if os.path.splitext(rel)[1].lower() in PHOTO_EXT | RAW_EXT | VIDEO_EXT]
    total_b = sum(s or 0 for _r, s in rows)
    found, done_b = {}, 0
    for i, (rel, size) in enumerate(rows, 1):
        if cancel is not None and cancel.is_set():
            res.cancelled = True
            break
        f = Path(set_dir) / rel
        if f.is_file():
            found[rel] = (file_model(f), size or 0)
        done_b += size or 0
        if progress is not None:
            progress(i, len(rows), done_b, total_b, str(f))
    res.checked = len(found)
    res.judge = judge_for(names, [set_dir], {m for m, _s in found.values() if m})
    for rel, (m, size) in found.items():
        verdict = res.judge(m)
        if verdict is None:
            res.unknown += 1
        elif verdict is False:
            res.foreign.setdefault(m, []).append((rel, size))
    return res


@dataclass
class Moved:
    set_dir: str
    target: str = ""
    moved: list = field(default_factory=list)      # (old rel, new rel)
    left: list = field(default_factory=list)       # (rel, why – translated)
    log: str = ""


def target_dir(set_dir, model):
    """The folder of the other phone: next to this one, below the same owner."""
    return Path(set_dir).parent / safe_name(model)


def _moved_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS moved(
        source_path TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT, to_set TEXT NOT NULL,
        rel_path TEXT NOT NULL, moved_at TEXT, PRIMARY KEY(source_path, size))""")


def move(set_dir, model, rels, cfg=None, cancel=None, progress=None):
    """Move these files of a backup folder into the folder of the other phone model – the same
    path inside it (2026/26.11/x.jpg stays 2026/26.11/x.jpg). Only renamed on the same drive;
    nothing is copied or deleted. The other folder becomes a backup of its own (its list, mark and
    model). The backup keeps a note of the moved files, so they are not backed up again from the
    phone."""
    from . import backupid, phoneid, setfolders
    set_dir = Path(set_dir)
    target = target_dir(set_dir, model)
    res = Moved(str(set_dir), str(target))
    if target.resolve() == set_dir.resolve():
        res.left = [(r, tr("this backup is already the folder of %s", model)) for r in rels]
        return res
    owner, phone = set_dir.parent.name, target.name
    if cfg is not None:
        key = setfolders.key(phone, owner)
        bid, conflict = backupid.resolve(cfg, key, [str(target)], create=True)
        mark = backupid.id_of(target) if target.is_dir() else ""
        if conflict or (mark and bid and mark != bid):
            res.left = [(r, tr("%s is another backup (its mark differs)", target)) for r in rels]
            return res
    target.mkdir(parents=True, exist_ok=True)
    if cfg is not None and bid and not backupid.id_of(target):
        backupid.write(target, bid, owner, phone)
    if phoneid.load(target) is None:
        phoneid.save(target, phoneid.Record(model, [], []))
    src_db = sqlite3.connect(str(set_dir / INTERNAL_DIR / "index.sqlite"))
    _moved_table(src_db)
    dst = BackupIndex(target)
    to_set = setfolders.rel(phone, owner)
    try:
        for i, rel in enumerate(rels, 1):
            if cancel is not None and cancel.is_set():
                break
            if progress is not None:
                progress(i, len(rels))
            src = set_dir / rel
            rows = src_db.execute("SELECT * FROM files WHERE rel_path=? ORDER BY rowid", (rel,)).fetchall()
            if not src.is_file() or not rows:
                res.left.append((rel, tr("not found")))
                continue
            sha = rows[-1][3]
            there = dst.find_by_sha(sha)
            if there:
                res.left.append((rel, tr("already in the folder of %s (%s)", model, there)))
                continue
            new = unique_path(target / rel)
            new.parent.mkdir(parents=True, exist_ok=True)
            size = src.stat().st_size
            try:
                os.rename(src, new)                        # same drive: only the folder entry changes
            except OSError as e:
                res.left.append((rel, str(e)))
                continue
            if new.stat().st_size != size:
                os.rename(new, src)
                res.left.append((rel, tr("size changed while moving")))
                continue
            new_rel = new.relative_to(target).as_posix()
            now = datetime.now().isoformat(sep=" ", timespec="seconds")
            for row in rows:
                sp, sz, mtime, rsha, _rel, cat, taken, dsrc, _when = row
                dst.db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?)",
                               (sp, sz, mtime, rsha, new_rel, cat, taken, dsrc, now))
                src_db.execute("INSERT OR REPLACE INTO moved VALUES (?,?,?,?,?,?)",
                               (sp, sz, rsha, to_set, new_rel, now))
            src_db.execute("DELETE FROM files WHERE rel_path=?", (rel,))
            res.moved.append((rel, new_rel))
            if i % 200 == 0:
                src_db.commit()
                dst.commit()
        src_db.commit()
    finally:
        src_db.close()
        dst.close()
    if res.moved:
        _tidy_empty(set_dir, [r for r, _n in res.moved])
        res.log = str(_write_log(set_dir, target, model, res))
    return res


def _tidy_empty(set_dir, rels):
    """Folders that are empty now (folders only, never files)."""
    dirs = {Path(set_dir, r).parent for r in rels}
    for d in sorted(dirs, key=lambda p: -len(p.parts)):
        while d != Path(set_dir) and Path(set_dir) in d.parents:
            try:
                d.rmdir()
            except OSError:
                break
            d = d.parent


def _write_log(set_dir, target, model, res):
    from .report import LOGS_DIR, unique_basename
    when = datetime.now()
    for folder in (Path(set_dir), Path(target)):
        logs = folder / LOGS_DIR
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / (unique_basename(logs, "Moved to other phone", when) + ".csv")
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow([tr("Phone model"), tr("Old location"), tr("New location")])
            for old, new in res.moved:
                w.writerow([model, str(Path(set_dir) / old), str(Path(target) / new)])
            for rel, why in res.left:
                w.writerow([model, str(Path(set_dir) / rel), tr("not moved: %s", why)])
        if folder == Path(set_dir):
            first = path
    return first


def moved_keys(set_dir):
    """{(source_path, size)} of files moved to another phone's folder whose file is still there."""
    p = Path(set_dir) / INTERNAL_DIR / "index.sqlite"
    out = set()
    if not p.is_file():
        return out
    try:
        db = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        try:
            rows = db.execute("SELECT source_path, size, to_set, rel_path FROM moved").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return out
    base = Path(set_dir).parent.parent
    for sp, size, to_set, rel in rows:
        if (base / to_set / rel).is_file():
            out.add((sp, size))
    return out

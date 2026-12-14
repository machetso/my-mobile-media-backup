"""Photos and videos whose location was blanked by Android (user report 2026-12-14). No Qt here.

An Android app without the permission "media location" reads every photo/video with its GPS
position overwritten by ZEROS – same size, other content. Older versions of the phone app read
files that way, so a Wi-Fi backup lacked the location, and a later cable backup (or an import) of
the same photo got "_1" because the content differed.

  blanked(path)  True when the file has a location record whose values are all zero (JPEG/DNG:
                 the EXIF GPS block; MP4/MOV: a zeroed box in moov/udta where "©xyz" was).
  compare(a, b)  how two files of the same size differ: "same", "a_more" (b is a with its
                 location blanked), "b_more" (the other way round) or "other". Only a few
                 bytes may differ, and on one side all of them must be zero – so an edited
                 photo is never taken for the same one.
"""

import os
import struct

MAX_DIFF = 64 * 1024          # differing bytes allowed (a location is ~20–100 bytes)
_CHUNK = 1 << 20


# ----------------------------------------------------------------------------------- compare

def compare(a, b, cancel=None):
    """'same' | 'a_more' | 'b_more' | 'other' (different size, mixed or too many differences)."""
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return "other"
        zero_a = zero_b = True
        diff = 0
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                if cancel is not None and cancel.is_set():
                    return "other"
                xa, xb = fa.read(_CHUNK), fb.read(_CHUNK)
                if not xa and not xb:
                    break
                if xa == xb:
                    continue
                for ca, cb in zip(xa, xb):
                    if ca != cb:
                        diff += 1
                        if ca:
                            zero_a = False
                        if cb:
                            zero_b = False
                        if diff > MAX_DIFF or not (zero_a or zero_b):
                            return "other"
    except OSError:
        return "other"
    if not diff:
        return "same"
    return "b_more" if zero_a else "a_more"


# ----------------------------------------------------------------------------------- blanked

def blanked(path):
    """True: a location record is there but zeroed. False: not found / has values / unknown type."""
    ext = os.path.splitext(str(path))[1].lower()
    try:
        if ext in (".jpg", ".jpeg"):
            return _jpeg(path)
        if ext in (".dng", ".tif", ".tiff"):
            with open(path, "rb") as f:
                return _tiff(f, 0, os.path.getsize(path))
        if ext in (".mp4", ".mov", ".m4v", ".3gp"):
            return _mp4(path)
    except (OSError, struct.error, ValueError):
        return False
    return False


def _jpeg(path):
    with open(path, "rb") as f:
        if f.read(2) != b"\xff\xd8":
            return False
        for _ in range(64):                        # the EXIF block comes first, a few markers at most
            head = f.read(4)
            if len(head) < 4 or head[0] != 0xFF:
                return False
            marker, length = head[1], struct.unpack(">H", head[2:])[0]
            if marker == 0xE1:
                start = f.tell()
                if f.read(6) == b"Exif\x00\x00":
                    return _tiff(f, start + 6, length - 8)
                f.seek(start)
            if marker in (0xDA, 0xD9):             # image data: no EXIF before it
                return False
            f.seek(length - 2, os.SEEK_CUR)
    return False


def _tiff(f, base, size):
    """EXIF/TIFF at `base`: the GPS block (tag 0x8825) – blanked when its latitude reference
    (tag 1, "N"/"S") and latitude (tag 2) are all zero."""
    f.seek(base)
    hdr = f.read(8)
    if hdr[:2] == b"II":
        e = "<"
    elif hdr[:2] == b"MM":
        e = ">"
    else:
        return False
    ifd = struct.unpack(e + "I", hdr[4:8])[0]

    def entries(off):
        f.seek(base + off)
        n = struct.unpack(e + "H", f.read(2))[0]
        if n > 1000:
            raise ValueError("bad IFD")
        raw = f.read(12 * n)
        return [struct.unpack(e + "HHI4s", raw[i * 12:i * 12 + 12]) for i in range(n)]

    gps = None
    for tag, _typ, _cnt, val in entries(ifd):
        if tag == 0x8825:
            gps = struct.unpack(e + "I", val)[0]
    if gps is None or gps >= size:
        return False
    tags = {tag: (typ, cnt, val) for tag, typ, cnt, val in entries(gps)}
    if 1 not in tags and 2 not in tags:
        return False
    ref = tags.get(1)
    if ref and ref[2][:1] not in (b"\x00",):
        return False
    lat = tags.get(2)
    if lat:
        typ, cnt, val = lat
        if typ in (5, 10) and cnt:                  # rationals: stored elsewhere
            f.seek(base + struct.unpack(e + "I", val)[0])
            if any(f.read(8 * cnt)):
                return False
        elif any(val):
            return False
    return True


def _boxes(f, start, end):
    """(type, data start, box end) of the ISO-BMFF boxes between start and end."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        size, typ = struct.unpack(">I4s", f.read(8))
        hdr = 8
        if size == 1:
            size = struct.unpack(">Q", f.read(8))[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr:
            return
        yield typ, pos + hdr, min(pos + size, end)
        pos += size


def _mp4(path):
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        for typ, s, e in _boxes(f, 0, size):
            if typ != b"moov":
                continue
            for t2, s2, e2 in _boxes(f, s, e):
                if t2 != b"udta":
                    continue
                for t3, s3, e3 in _boxes(f, s2, e2):
                    if t3 == b"\xa9xyz":
                        return False                 # the location is there
                    if t3 == b"\x00\x00\x00\x00" and e3 - s3 < 256:
                        f.seek(s3)
                        if not any(f.read(e3 - s3)):
                            return True
    return False


# ------------------------------------------------------------------------------- the backup's rules
# (user 2026-12-14, exactly):
#   * A copy in the backup WITHOUT location, while the phone has the same file WITH location,
#     counts as NOT backed up: the backup copies it again (normal run, verified with SHA-256).
#   * The copy without location is deleted only when the new copy is secured: the verified new
#     copy REPLACES it in one step (os.replace on the same drive). If anything goes wrong before,
#     the copy without location stays – the fallback.
#   * No review/duplicates folder.
#   * "X" (no location) and "X_1" (same file with location, e.g. from an import) in one folder:
#     the copy with location is already secured, so it replaces "X" the same way (its name
#     becomes "X"); "X_1" without location next to "X" with location: "X_1" is deleted.

import json                                         # noqa: E402
import re                                           # noqa: E402
from pathlib import Path                            # noqa: E402

STATE = "location.json"                             # in .phonebackup: what was already checked
MEDIA_EXT = {".jpg", ".jpeg", ".dng", ".tif", ".tiff", ".mp4", ".mov", ".m4v", ".3gp"}
_TWIN = re.compile(r"^(.*)_(\d{1,2})$")      # "_1" … "_99" only – not the time in PXL_20260828_160000222


def originals(source):
    """True: the source reads files as they are (ADB; phone app with "media location").
    False: with the location blanked (older phone app). None: unknown (MTP, folders)."""
    return getattr(source, "originals", None)


def load_state(set_dir):
    from .index import INTERNAL_DIR
    try:
        return json.loads((Path(set_dir) / INTERNAL_DIR / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(set_dir, state):
    from .index import INTERNAL_DIR
    p = Path(set_dir) / INTERNAL_DIR / STATE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def point(db, old_rel, new_rel):
    """Index rows of the place `old_rel` now name `new_rel`."""
    db.execute("UPDATE files SET rel_path = ? WHERE rel_path = ?", (new_rel, old_rel))


def content(db, rel, sha):
    """Index rows of the place `rel` get the SHA-256 of the file now there."""
    db.execute("UPDATE files SET sha256 = ? WHERE rel_path = ?", (sha, rel))


def replace_with(new, old):
    """`new` (secured, with location) takes the place of `old` (without location) in ONE step:
    `old` is gone only when `new` is there. Keeps old's modification time."""
    st = os.stat(old)
    os.replace(new, old)
    try:
        os.utime(old, (st.st_atime, st.st_mtime))
    except OSError:
        pass


def _media(name):
    return os.path.splitext(name)[1].lower() in MEDIA_EXT


def fix_pairs(set_dir, db, cancel=None, where=""):
    """The "X" / "X_1" pairs of a backup folder (see the rules above). Both copies are read
    completely (compare); the copy with location must also match its SHA-256 on record, if any.
    Returns the number of copies without location that were deleted."""
    from .copier import sha256_file
    from .dedupe import _walk
    set_dir = Path(set_dir)
    groups = {}
    for p, _s, _m in _walk(str(set_dir), cancel):
        d, name = os.path.split(p)
        if not _media(name):
            continue
        stem, ext = os.path.splitext(name)
        m = _TWIN.match(stem)
        groups.setdefault((d, (m.group(1) if m else stem) + ext.lower()), []).append(p)
    from . import ui
    from .i18n import tr
    rel = lambda p: os.path.relpath(p, set_dir).replace(os.sep, "/")  # noqa: E731
    on_record = lambda p: {r[0] for r in db.execute(                  # noqa: E731
        "SELECT sha256 FROM files WHERE rel_path = ?", (rel(p),))}
    fixed = 0
    multi = sorted((k, v) for k, v in groups.items() if len(v) > 1)
    for i, ((_d, _key), paths) in enumerate(multi, 1):
        if cancel is not None and cancel.is_set():
            break
        ui.status(tr("Checking photos/videos that were saved twice (“_1”) on %s: %d of %d",
                     where or str(set_dir), i, len(multi)))
        plain = [p for p in paths if not _TWIN.match(os.path.splitext(os.path.basename(p))[0])]
        if len(paths) < 2 or len(plain) != 1:
            continue
        x = plain[0]
        for t in sorted(p for p in paths if p != x):
            try:
                if os.path.getsize(t) != os.path.getsize(x) or not (blanked(x) or blanked(t)):
                    continue
            except OSError:
                continue
            how = compare(x, t, cancel)
            if how not in ("a_more", "b_more"):
                continue
            keep = t if how == "b_more" else x
            known = on_record(keep)
            sha = sha256_file(keep, cancel)
            if known and sha not in known:          # the copy with location is not as secured
                continue
            if how == "b_more":                     # "X_1" has the location: it becomes "X"
                replace_with(t, x)
            else:                                   # "X" has it: "X_1" without location goes
                os.remove(t)
            point(db, rel(t), rel(x))
            content(db, rel(x), sha)
            db.commit()
            fixed += 1
    ui.status("")
    return fixed


def stale(set_dir, db, files, only=None, where=""):
    """{source_key: rel} of the phone's `files` whose copy in this backup folder has its location
    blanked – they count as not backed up. only: places to look at (None: every file)."""
    from . import ui
    from .i18n import tr
    out = {}
    for i, sf in enumerate(files, 1):
        if i % 100 == 1:
            ui.status(tr("Checking which photos/videos on %s lack their location: %d of %d",
                         where or str(set_dir), i, len(files)))
        if not _media(sf.name):
            continue
        row = db.execute("SELECT rel_path FROM files WHERE source_path = ? AND size = ? ORDER BY rowid DESC",
                         (sf.source_key, sf.size)).fetchone()
        if not row or (only is not None and row[0] not in only):
            continue
        p = Path(set_dir) / row[0]
        if p.is_file() and blanked(p):
            out[sf.source_key] = row[0]
    ui.status("")
    return out

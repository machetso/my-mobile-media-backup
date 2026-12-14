"""Versions of one video (Video Boost) – in the month folder with the other files (user decision
2026-12-14, replaces the sub-folder per video of 2026-12-13).

Video Boost (Google Pixel Pro phones) gives one video several files:
  PXL_20261201_100000123.VB-01.COVER.mp4   made by the phone right after recording
  PXL_20261201_100000123.VB-02.MAIN.mp4    processed by Google in the cloud (Google Photos);
                                           a newer processed version gets a higher number (VB-03 …)
A backup never deletes anything, so all of them are kept – also when two versions show the same
video – sorted like every other file, next to them a text file that says what each one is:
  2026/26.12/PXL_20261201_100000123.VB-01.COVER.mp4
  2026/26.12/PXL_20261201_100000123.VB-02.MAIN.mp4
  2026/26.12/PXL_20261201_100000123.txt     ← what each file is (read from the files)

A name that does not start with the phone's own name scheme, e.g. a download from Google Photos
"exported_123456789_PXL_20260101_120000123.VB-03.MAIN.mp4", is renamed so it sorts with its video:
the part in front goes to the end → "PXL_20260101_120000123.VB-03.MAIN_exported_123456789.mp4".

Backups sorted the 2026-12-13 way (a sub-folder per video) are put back into the month folder, the
text file too (plan() finds them).

Facts behind the text (researched 2026-12-14): Google's Video Boost help page
(support.google.com/pixelcamera/answer/14257322) and the Pixel blog/store pages: the phone keeps a
version to watch at once, a copy is uploaded and processed in the cloud with Google Photos, the
processed video comes back later. The text lists what each file REALLY is, read from its own
header, never a guess.

Only for the backup folders the phone's backups write to directly ("simple" plan with a list
.phonebackup/index.sqlite) – never for secured copies (export run folders) or GFS run folders.

plan()   read-only: what moves / is renamed
apply()  os.rename on the same drive + the list entries changed + the description written;
         a manifest in .phonebackup lets undo() put everything back. Nothing is deleted or
         overwritten (a name that is taken → _1).
No Qt here.
"""

import json
import os
import re
import sqlite3
import struct
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .i18n import tr

INTERNAL_DIR = ".phonebackup"
EXPORT_DIR = ".phonebackup-export"
MANIFEST_PREFIX = "video versions "

# PXL_20261201_100000123.VB-02.MAIN.mp4 (also …MAIN_1.mp4: a name that was taken, …MAIN_exported_1.mp4)
VB_NAME = re.compile(r"^(?P<base>.+?)\.VB-(?P<n>\d+)\.(?P<kind>COVER|MAIN)(?P<extra>_[^.]+)?\.(?P<ext>mp4|mov)$",
                     re.IGNORECASE)
# the phone's own name scheme (camera names); a name with something in front of it is renamed
CAMERA = r"(?:PXL|IMG|VID|MVIMG|PANO)_\d{8}_\d{6,9}"
STANDARD = re.compile(rf"^{CAMERA}(?:[._].*)?$", re.IGNORECASE)
PREFIXED = re.compile(rf"^(?P<pre>[^./\\]+?)_(?P<std>{CAMERA})(?P<rest>(?:[._][^/\\]*)?)$", re.IGNORECASE)
MEDIA_EXT = {".mp4", ".mov", ".jpg", ".jpeg", ".heic", ".heif", ".dng", ".png", ".webp", ".3gp", ".mkv"}
DESC_NAME = re.compile(rf"^{CAMERA}\.txt$", re.IGNORECASE)


def standard_name(name):
    """'exported_123456789_PXL_20260101_120000123.VB-03.MAIN.mp4' →
    'PXL_20260101_120000123.VB-03.MAIN_exported_123456789.mp4' (the part in front to the end);
    None when the name already follows the scheme or is no photo/video of a camera."""
    if STANDARD.match(name):
        return None
    stem, ext = os.path.splitext(name)
    if ext.lower() not in MEDIA_EXT:
        return None
    m = PREFIXED.match(stem)
    if not m or not m.group("pre").strip("_ "):
        return None
    return f"{m.group('std')}{m.group('rest')}_{m.group('pre').strip('_ ')}{ext}"


def video_base(name):
    """'PXL_…813.VB-02.MAIN.mp4' → 'PXL_…813'; None for every other name."""
    m = VB_NAME.match(name)
    return m.group("base") if m else None


def is_description(rel):
    """The description file of a video's versions: '<month>/<base>.txt' (since 2026-12-14) or, from
    the 2026-12-13 way, '<…>/<base>/<base>.txt' (not copied from drive to drive as a missing file –
    each drive writes its own)."""
    parts = str(rel).replace("\\", "/").split("/")
    if not parts[-1].lower().endswith(".txt"):
        return False
    return bool(DESC_NAME.match(parts[-1])) or (len(parts) >= 2 and parts[-1][:-4] == parts[-2])


def direct_backup(set_dir):
    """A backup folder the phone's backup writes to directly: it has its list and is neither a
    secured copy nor a Grandfather-Father-Son backup (run folders)."""
    set_dir = Path(set_dir)
    return (set_dir / INTERNAL_DIR / "index.sqlite").is_file() and not (set_dir / EXPORT_DIR).exists()


@dataclass
class Group:
    base: str                              # 'PXL_20261201_100000123' (or the file name: no versions)
    folder: str                            # rel of the month folder the files belong into
    files: list = field(default_factory=list)    # rel of every version (where it is now)
    moves: list = field(default_factory=list)    # [(rel now, rel in the month folder)]
    old_text: str = ""                     # the description in a 2026-12-13 sub-folder (moved too)
    describe: bool = False                 # (re)write '<base>.txt' in the month folder


def _walk(set_dir):
    """rel of every Video Boost file and of every photo/video with a name to put right (not the
    program's folders)."""
    set_dir = Path(set_dir)
    out = []
    for dirpath, dirnames, filenames in os.walk(set_dir):
        rel_dir = Path(dirpath).relative_to(set_dir).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        dirnames[:] = sorted(d for d in dirnames
                             if not d.startswith(".") and not (not rel_dir and d == "Logs")
                             and not d.startswith("Duplicates "))
        for fn in sorted(filenames):
            if VB_NAME.match(fn) or standard_name(fn):
                out.append(f"{rel_dir}/{fn}" if rel_dir else fn)
    return out


def _split(rel):
    return rel.rsplit("/", 1) if "/" in rel else ("", rel)


def _join(folder, name):
    return f"{folder}/{name}" if folder else name


def plan(set_dir, rename=True, every=False):
    """[Group] with something to do: versions in a sub-folder of their own (the 2026-12-13 way) go
    back into the month folder, the text file with them; names with something in front of the
    phone's name scheme are renamed (rename=False: not); videos with two or more versions get their
    text file in the month folder."""
    set_dir = Path(set_dir)
    if not direct_backup(set_dir):
        return []
    groups = {}
    for rel in _walk(set_dir):
        parent, name = _split(rel)
        target = (standard_name(name) if rename else None) or name
        base = video_base(target)
        home = parent
        if base and parent.rsplit("/", 1)[-1] == base:          # in a folder of its own (2026-12-13)
            home = parent.rsplit("/", 1)[0] if "/" in parent else ""
        if not base and target == name:
            continue                                            # only a name not to change (rename=False)
        g = groups.setdefault((home, base or target), Group(base or target, home))
        g.files.append(rel)
        want = _join(home, target)
        if want != rel:
            g.moves.append((rel, want))
    out = []
    for (home, base), g in groups.items():
        versions = [f for f in g.files if video_base(_split(f)[1]) or video_base(standard_name(_split(f)[1]) or "")]
        sub = _join(home, base)
        if (set_dir / sub / f"{base}.txt").is_file():
            g.old_text = f"{sub}/{base}.txt"
        g.describe = len(versions) >= 2 and (bool(g.moves) or bool(g.old_text)
                                              or not (set_dir / _join(home, f"{base}.txt")).is_file())
        if g.moves or g.old_text or g.describe or (every and len(versions) >= 2):
            out.append(g)
    return sorted(out, key=lambda g: (g.folder, g.base))


def count(set_dir):
    """How many videos have something to do (for the drive list)."""
    try:
        return len(plan(set_dir))
    except (OSError, sqlite3.Error):
        return 0


# ------------------------------------------------------------------ what a file is (MP4 header)

def _boxes(f, start, end):
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        h = f.read(16)
        if len(h) < 8:
            return
        size, typ = struct.unpack(">I4s", h[:8])
        hdr = 8
        if size == 1:
            if len(h) < 16:
                return
            size, hdr = struct.unpack(">Q", h[8:16])[0], 16
        elif size == 0:
            size = end - pos
        if size < hdr:
            return
        yield typ, pos + hdr, pos + size
        pos += size


def _child(f, s, e, *path):
    for name in path:
        for typ, cs, ce in _boxes(f, s, e):
            if typ == name:
                s, e = cs, ce
                break
        else:
            return None
    return s, e


CODECS = {b"hvc1": "HEVC (H.265)", b"hev1": "HEVC (H.265)", b"avc1": "H.264", b"avc3": "H.264",
          b"av01": "AV1", b"vp09": "VP9", b"mp4a": "AAC", b"Opus": "Opus", b"ac-3": "AC-3"}
TRANSFER = {1: "SDR (BT.709)", 6: "SDR (BT.601)", 13: "SDR (sRGB)", 16: "HDR (PQ)", 18: "HDR (HLG)"}
PRIMARIES = {1: "BT.709", 5: "BT.601 (PAL)", 6: "BT.601 (NTSC)", 9: "BT.2020", 12: "Display P3"}
MATRIX = {0: "RGB", 1: "BT.709", 5: "BT.601", 6: "BT.601", 9: "BT.2020 (non-constant)", 10: "BT.2020 (constant)"}
AVC_PROFILE = {66: "Baseline", 77: "Main", 88: "Extended", 100: "High", 110: "High 10", 122: "High 4:2:2"}
HEVC_PROFILE = {1: "Main", 2: "Main 10", 3: "Main Still Picture", 4: "Range extensions"}
AV1_PROFILE = {0: "Main", 1: "High", 2: "Professional"}
_EPOCH_1904 = 2082844800              # seconds between 1904-01-01 (MP4) and 1970-01-01


def probe(path):
    """What the file's header tells (missing keys = not known): width, height, codec, profile, bits,
    hdr, primaries, matrix, range, fps, seconds, video_bitrate, rotation, created (UTC), brand,
    audio_codec, audio_channels, audio_rate. Never raises for a damaged file."""
    info = {}
    try:
        with open(path, "rb") as f:
            end = os.fstat(f.fileno()).st_size
            ftyp = _child(f, 0, end, b"ftyp")
            if ftyp:
                f.seek(ftyp[0])
                info["brand"] = f.read(4).decode("latin-1").strip()
            moov = _child(f, 0, end, b"moov")
            if not moov:
                return info
            mvhd = _child(f, *moov, b"mvhd")
            if mvhd:
                f.seek(mvhd[0])
                v = f.read(12)
                t = struct.unpack(">Q", v[4:12])[0] if v[:1] == b"\x01" else struct.unpack(">I", v[4:8])[0]
                if t > _EPOCH_1904:
                    info["created"] = datetime.utcfromtimestamp(t - _EPOCH_1904)
            for typ, ts, te in _boxes(f, *moov):
                if typ != b"trak":
                    continue
                mdia = _child(f, ts, te, b"mdia")
                if not mdia:
                    continue
                hdlr = _child(f, *mdia, b"hdlr")
                if not hdlr:
                    continue
                f.seek(hdlr[0] + 8)
                kind = f.read(4)
                mdhd = _child(f, *mdia, b"mdhd")
                scale = dur = 0
                if mdhd:
                    f.seek(mdhd[0])
                    v = f.read(32)
                    if v[:1] == b"\x01":
                        scale, dur = struct.unpack(">IQ", v[20:32])
                    else:
                        scale, dur = struct.unpack(">II", v[12:20])
                stbl = _child(f, *mdia, b"minf", b"stbl")
                if not stbl:
                    continue
                stsd = _child(f, *stbl, b"stsd")
                if not stsd:
                    continue
                entry = next(_boxes(f, stsd[0] + 8, stsd[1]), None)
                if not entry:
                    continue
                fourcc, es, ee = entry
                if kind == b"vide" and "width" not in info:
                    f.seek(es + 24)
                    info["width"], info["height"] = struct.unpack(">HH", f.read(4))
                    info["codec"] = CODECS.get(fourcc, fourcc.decode("latin-1").strip())
                    tkhd = _child(f, ts, te, b"tkhd")
                    if tkhd:
                        f.seek(tkhd[0])
                        v = f.read(1)
                        f.seek(tkhd[0] + (52 if v == b"\x01" else 40))
                        ma, mb = struct.unpack(">ii", f.read(8))
                        info["rotation"] = {(0, 65536): 90, (-65536, 0): 180, (0, -65536): 270}.get((ma, mb), 0)
                    if scale and dur:
                        info["seconds"] = dur / scale
                        stsz = _child(f, *stbl, b"stsz")
                        if stsz:
                            f.seek(stsz[0] + 4)
                            one, n = struct.unpack(">II", f.read(8))
                            if n:
                                info["fps"] = n / (dur / scale)
                                if one:
                                    total = one * n
                                else:
                                    raw = f.read(4 * n)
                                    total = sum(struct.unpack(f">{len(raw) // 4}I", raw))
                                info["video_bitrate"] = total * 8 / (dur / scale)
                    for ctyp, cs, ce in _boxes(f, es + 78, ee):
                        f.seek(cs)
                        data = f.read(min(ce - cs, 32))
                        if ctyp == b"hvcC" and len(data) > 17:
                            info["bits"] = (data[17] & 7) + 8
                            info["profile"] = HEVC_PROFILE.get(data[1] & 0x1F, str(data[1] & 0x1F))
                            info["level"] = f"{data[12] / 30:g}"
                        elif ctyp == b"av1C" and len(data) > 2:
                            info["bits"] = 12 if data[2] & 0x20 else 10 if data[2] & 0x40 else 8
                            info["profile"] = AV1_PROFILE.get(data[1] >> 5, str(data[1] >> 5))
                            idx = data[1] & 0x1F
                            info["level"] = f"{2 + (idx >> 2)}.{idx & 3}"
                        elif ctyp == b"avcC" and len(data) > 3:
                            info["profile"] = AVC_PROFILE.get(data[1], str(data[1]))
                            info["level"] = f"{data[3] / 10:g}"
                            if data[1] in (66, 77, 88, 100):
                                info["bits"] = 8
                        elif ctyp == b"colr" and data[:4] == b"nclx" and len(data) >= 11:
                            pr, tr_, mx = struct.unpack(">HHH", data[4:10])
                            info["hdr"] = TRANSFER.get(tr_, f"transfer {tr_}")
                            info["primaries"] = PRIMARIES.get(pr, str(pr))
                            info["matrix"] = MATRIX.get(mx, str(mx))
                            info["range"] = "full" if data[10] & 0x80 else "limited"
                elif kind == b"soun" and "audio_channels" not in info:
                    f.seek(es + 16)
                    info["audio_channels"] = struct.unpack(">H", f.read(2))[0]
                    f.seek(es + 24)
                    info["audio_rate"] = struct.unpack(">I", f.read(4))[0] >> 16
                    info["audio_codec"] = CODECS.get(fourcc, fourcc.decode("latin-1").strip())
    except (OSError, struct.error, StopIteration, ValueError, OverflowError):
        pass
    return info


def _length(seconds):
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d} h" if s >= 3600 else f"{s // 60}:{s % 60:02d} min"


def _fps(v):
    return f"{v:.0f}" if abs(v - round(v)) < 0.2 else f"{v:.2f}"


def describe_file(path):
    """One line: '3840 × 2160, AV1, 10-bit, HDR (HLG), 30 frames/s, 0:05 min, sound: stereo, 27.5 MB'."""
    from .ui import human_size
    p = probe(path)
    bits = []
    if "width" in p:
        bits.append(f"{p['width']} × {p['height']}")
    if p.get("codec"):
        bits.append(p["codec"])
    if p.get("bits"):
        bits.append(tr("%d-bit", p["bits"]))
    if p.get("hdr"):
        bits.append(p["hdr"].split(" (")[0] if p["hdr"].startswith("SDR") else p["hdr"])
    if p.get("fps"):
        bits.append(tr("%s frames/s", _fps(p["fps"])))
    if p.get("seconds"):
        bits.append(_length(p["seconds"]))
    ch = p.get("audio_channels")
    if ch:
        bits.append(tr("sound: %s", tr("mono") if ch == 1 else tr("stereo") if ch == 2 else tr("%d channels", ch)))
    elif "width" in p:
        bits.append(tr("no sound"))
    try:
        bits.append(human_size(os.path.getsize(path)))
    except OSError:
        pass
    return ", ".join(bits)


_BASICS = {}


def basics(path):
    """Short, for a list (user 2026-12-14): '1080 × 1920 · HEVC (H.265) · 8-bit · SDR' – the size as
    it is played (turned), the codec, the bit depth, SDR / HDR. "" for a photo or a file without
    an MP4 header. Remembered per file (size + time), so a list can ask again and again."""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    key = (str(path), st.st_size, st.st_mtime_ns)
    if key in _BASICS:
        return _BASICS[key]
    p = probe(path) if str(path).lower().endswith((".mp4", ".mov", ".m4v", ".3gp")) else {}
    bits = []
    if "width" in p:
        w, h = p["width"], p["height"]
        if p.get("rotation") in (90, 270):
            w, h = h, w
        bits.append(f"{w} × {h}")
    if p.get("codec"):
        bits.append(p["codec"])
    if p.get("bits"):
        bits.append(tr("%d-bit", p["bits"]))
    if p.get("hdr"):
        bits.append("SDR" if p["hdr"].startswith("SDR") else p["hdr"])
    elif p.get("bits") == 8:
        bits.append("SDR")                       # 8 bit cannot carry HDR
    out = " · ".join(bits)
    _BASICS[key] = out
    return out


def details(path, sha=None):
    """The technical details of one file, line by line (user request 2026-12-14: more details)."""
    from .copier import sha256_file
    from .ui import human_size
    p = probe(path)
    out = []
    v = []
    if "width" in p:
        v.append(f"{p['width']} × {p['height']}")
    if p.get("codec"):
        c = p["codec"]
        if p.get("profile"):
            c += " (" + tr("profile %s", p["profile"]) + (", " + tr("level %s", p["level"]) if p.get("level") else "") + ")"
        v.append(c)
    if p.get("bits"):
        v.append(tr("%d-bit", p["bits"]))
    if p.get("fps"):
        v.append(tr("%s frames/s", _fps(p["fps"])))
    if p.get("video_bitrate"):
        v.append(tr("%s Mbit/s", f"{p['video_bitrate'] / 1e6:.1f}"))
    if v:
        out.append(tr("Picture: %s", ", ".join(v)))
    col = []
    if p.get("hdr"):
        col.append(p["hdr"])
    if p.get("primaries"):
        col.append(tr("colours %s", p["primaries"]))
    if p.get("matrix"):
        col.append(tr("matrix %s", p["matrix"]))
    if p.get("range"):
        col.append(tr("full range") if p["range"] == "full" else tr("limited range"))
    if col:
        out.append(tr("Colour: %s", ", ".join(col)))
    if p.get("rotation"):
        out.append(tr("Turned by %d° when played", p["rotation"]))
    ch = p.get("audio_channels")
    if ch:
        a = [p.get("audio_codec") or "?", tr("mono") if ch == 1 else tr("stereo") if ch == 2 else tr("%d channels", ch)]
        if p.get("audio_rate"):
            a.append(tr("%s kHz", f"{p['audio_rate'] / 1000:g}"))
        out.append(tr("Sound: %s", ", ".join(a)))
    elif "width" in p:
        out.append(tr("Sound: none"))
    line = []
    if p.get("seconds"):
        line.append(tr("Length: %s", _length(p["seconds"])))
    try:
        size = os.path.getsize(path)
        line.append(tr("Size: %s (%s bytes)", human_size(size), f"{size:,}"))
    except OSError:
        pass
    if line:
        out.append(" · ".join(line))
    meta = []
    if p.get("created"):
        meta.append(tr("Made: %s UTC (from the file)", p["created"].strftime("%Y-%m-%d %H:%M:%S")))
    if p.get("brand"):
        meta.append(tr("Container: MP4 (brand “%s”)", p["brand"]))
    if meta:
        out.append(" · ".join(meta))
    try:
        out.append("SHA-256: " + (sha or sha256_file(path)))
    except OSError:
        pass
    return out


def _role(name):
    m = VB_NAME.match(name)
    if not m:
        return tr("Another version of this video")
    n = int(m.group("n"))
    extra = (m.group("extra") or "").strip("_")
    if m.group("kind").upper() == "COVER":
        role = tr("Made by the phone right after recording (to watch at once)")
    else:
        role = tr("Processed by Google in the cloud (Video Boost), version %d", n)
    if extra and not extra.isdigit():
        role += " – " + tr("downloaded from Google Photos (its name began with “%s”)", extra)
    return role


def _versions(folder, base):
    return sorted(e.name for e in os.scandir(folder) if e.is_file() and VB_NAME.match(e.name)
                  and VB_NAME.match(e.name).group("base") == base)


def description(folder, base=None):
    """The text of '<base>.txt' for the versions of `base` in `folder` (the month folder)."""
    folder = Path(folder)
    base = base or folder.name
    names = _versions(folder, base)
    mains = [n for n in names if VB_NAME.match(n).group("kind").upper() == "MAIN"]
    newest_main = max((int(VB_NAME.match(n).group("n")) for n in mains), default=None)
    lines = [tr("%s – versions of one video (Video Boost)", base), "",
             tr("This video was recorded with Video Boost on a Google Pixel phone. Video Boost works in "
                "two steps:"),
             "  • " + tr("Right after recording, the phone keeps a version you can watch at once "
                         "(“COVER” in the file name)."),
             "  • " + tr("A copy is uploaded with Google Photos and processed in Google's cloud (light, "
                         "colour, stabilisation, less noise). The processed video comes back to the phone "
                         "later – that can take hours (“MAIN” in the file name). When a newer processed "
                         "version arrives, the number after “VB-” is higher."),
             tr("Google's help page: %s", "https://support.google.com/pixelcamera/answer/14257322"), "",
             tr("All versions are kept – also two that show the same video – because the backup never "
                "deletes anything. They are next to this text file, in the same folder."), "",
             tr("The files (read from the files themselves):"), ""]
    for n in names:
        role = _role(n)
        if VB_NAME.match(n).group("kind").upper() == "MAIN" and len(mains) > 1 \
                and int(VB_NAME.match(n).group("n")) == newest_main:
            role += " – " + tr("the newest")
        lines += [n, "    " + role] + ["    " + x for x in details(folder / n)] + [""]
    lines.append(tr("Written by My Mobile Media Backup on %s.", datetime.now().strftime("%Y-%m-%d")))
    return "\n".join(lines) + "\n"


def write_description(folder, base=None):
    """Write (or renew) '<base>.txt' in `folder`. Returns its path."""
    folder = Path(folder)
    base = base or folder.name
    path = folder / f"{base}.txt"
    tmp = path.with_suffix(".txt.tmp")
    tmp.write_text(description(folder, base), encoding="utf-8")
    os.replace(tmp, path)
    return path


# ------------------------------------------------------------------ move / undo

def apply(set_dir, groups, cancel=None, progress=None, renew=True):
    """Move / rename the versions, put the old text file back too, write the descriptions.
    renew=False: a text file brought back from a sub-folder keeps its text (it is only moved).
    Returns (moved, skipped, manifest path)."""
    from .layout import unique_path
    set_dir = Path(set_dir)
    when = datetime.now()
    man_path = set_dir / INTERNAL_DIR / f"{MANIFEST_PREFIX}{when:%Y-%m-%d %H-%M-%S}.json"
    man = {"set_dir": str(set_dir), "when": when.isoformat(timespec="seconds"), "moves": [],
           "descriptions": [], "folders": []}

    def save():
        tmp = man_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(man, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, man_path)
    save()
    db = sqlite3.connect(str(set_dir / INTERNAL_DIR / "index.sqlite"))
    moved, skipped = 0, []
    total = sum(len(g.moves) for g in groups)
    n = 0
    try:
        for g in groups:
            if cancel is not None and cancel.is_set():
                break
            for rel, want in g.moves:
                n += 1
                src, dst = set_dir / rel, set_dir / want
                if not src.is_file():
                    skipped.append((rel, "gone"))
                    continue
                if dst.exists():
                    dst = unique_path(dst)
                new_rel = dst.relative_to(set_dir).as_posix()
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.rename(src, dst)
                except OSError as e:
                    skipped.append((rel, str(e)))
                    continue
                rowids = [r for (r,) in db.execute("SELECT rowid FROM files WHERE rel_path=?", (rel,))]
                with db:
                    db.executemany("UPDATE files SET rel_path=? WHERE rowid=?", [(new_rel, r) for r in rowids])
                man["moves"].append([str(src), str(dst), rel, new_rel, rowids])
                moved += 1
                if progress:
                    progress(n, total, 0, 0, str(dst))
                if n % 50 == 0:
                    save()
            home = set_dir / g.folder if g.folder else set_dir
            text = home / f"{g.base}.txt"
            existed = text.exists()
            if g.old_text:                       # the text file of the sub-folder comes along
                src = set_dir / g.old_text
                if src.is_file() and not text.exists():
                    try:
                        os.rename(src, text)
                        man["moves"].append([str(src), str(text), g.old_text,
                                             text.relative_to(set_dir).as_posix(), []])
                        existed = True
                    except OSError as e:
                        skipped.append((g.old_text, str(e)))
            if g.describe or (g.old_text and renew):
                if _versions(home, g.base):
                    try:
                        p = write_description(home, g.base)
                        man["descriptions"].append([str(p), existed])
                    except OSError as e:
                        skipped.append((f"{g.folder}/{g.base}.txt", str(e)))
            sub = home / g.base                  # the emptied sub-folder of the 2026-12-13 way
            if sub.is_dir():
                try:
                    sub.rmdir()
                    man["folders"].append(str(sub))
                except OSError:
                    pass                          # not empty: other files stay where they are
    finally:
        db.close()
        save()
    return moved, skipped, str(man_path)


def undo(manifest):
    """Put every moved file back where it was (only if the place is free); descriptions this run
    made are removed, folders it removed are made again."""
    man = json.loads(Path(manifest).read_text(encoding="utf-8"))
    set_dir = Path(man["set_dir"])
    for path, existed in man.get("descriptions", []):
        if not existed:
            try:
                os.remove(path)
            except OSError:
                pass
    for d in man.get("folders", []):
        Path(d).mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(set_dir / INTERNAL_DIR / "index.sqlite"))
    back, skipped = 0, []
    try:
        for src, dst, rel, _new_rel, rowids in reversed(man["moves"]):
            src, dst = Path(src), Path(dst)
            if not dst.is_file() or src.exists():
                skipped.append(str(dst))
                continue
            src.parent.mkdir(parents=True, exist_ok=True)
            os.rename(dst, src)
            if rowids:
                with db:
                    db.executemany("UPDATE files SET rel_path=? WHERE rowid=?", [(rel, r) for r in rowids])
            back += 1
    finally:
        db.close()
    return back, skipped


def tidy(set_dir, cancel=None, only=None):
    """After a backup: the videos this backup wrote a file of (`only`) are sorted at once – names put
    right, the text file (re)written when a video has two or more versions. Older videos are left
    to the user's question (2026-12-14). Returns the number of files moved or renamed."""
    if only is not None and not only:
        return 0
    try:
        groups = plan(set_dir, every=only is not None)
        if only is not None:
            new = set(only)
            groups = [g for g in groups if new.intersection(g.files)]
            for g in groups:
                g.describe = True                # a new version: the text file is written again
        return apply(set_dir, groups, cancel)[0] if groups else 0
    except (OSError, sqlite3.Error):
        return 0

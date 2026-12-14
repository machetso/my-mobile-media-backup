"""Versions of phone files downloaded by hand from Google (user request 2026-12-14): e.g. the
video processed by Google Photos (Video Boost "PXL_…813.VB-02.MAIN.mp4") that never came back to
the phone. They are added to the backup next to the phone file they belong to – a video's
versions are sorted with it in its month folder (videoversions.tidy: names put right, the description).

  base_of(name)       the phone name a file belongs to: "PXL_20261201_100000123.VB-02.MAIN.mp4"
                      and "PXL_20261201_100000123 (1).mp4" → "PXL_20261201_100000123"
  match(paths, set)   [Item]: for each chosen file the phone file of the backup it belongs to
  perform(…)          copies them like an import (SHA-256 checked, every connected drive of the
                      backup, files already in it are not copied twice) – the downloaded files
                      are only read, never changed.
Only photos and videos; a file without a phone file of the same name in the backup is not added.
No Qt here.
"""

import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .copier import sha256_file
from .i18n import N_, tr
from .index import INTERNAL_DIR
from .media import category_for
from .sources import SourceFile, file_chunks

_BROWSER_COPY = re.compile(r" ?\(\d+\)$")          # "name (1)" – a second download of the same file
_TWIN = re.compile(r"_\d{1,2}$")                    # "name_1" – a name that was taken in the backup
KEY_PREFIX = "google:"                              # how they are named in the backup's list


def base_of(name):
    """The phone name a file belongs to (without versions, extension, copy numbers)."""
    from .videoversions import standard_name
    stem = os.path.basename(str(name))
    # 'exported_123456789_PXL_….VB-03.MAIN.mp4' (Google Photos download): the phone's name (2026-12-14)
    stem = standard_name(stem) or stem
    stem = stem.split(".", 1)[0] if "." in stem else stem
    return _BROWSER_COPY.sub("", stem).strip()


def _backup_bases(name):
    """The names a backup file can be found under: its own, and without "_1" … "_99"."""
    base = base_of(name)
    return {base, _TWIN.sub("", base)}


@dataclass
class Item:
    path: str                     # the downloaded file
    size: int
    base: str
    phone_rel: str = ""           # the phone file of the backup it belongs to ("" none)
    problem: str = ""             # English (N_), shown with tr(): why it is not added

    @property
    def ok(self):
        return bool(self.phone_rel) and not self.problem


def _backup_names(set_dir):
    """({base: [rel]}, {(name, size)}) of the photos/videos named in the backup's list."""
    out, have = {}, set()
    p = Path(set_dir) / INTERNAL_DIR / "index.sqlite"
    try:
        db = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            rows = set(db.execute("SELECT rel_path, size FROM files"))
        finally:
            db.close()
    except sqlite3.Error:
        return out, have
    rels = {r for r, _s in rows}
    have = {(r.rsplit("/", 1)[-1].lower(), size) for r, size in rows}
    for rel in rels:
        name = rel.rsplit("/", 1)[-1]
        if category_for(name):
            for base in _backup_bases(name):
                out.setdefault(base, []).append(rel)
    return out, have


def collect(paths):
    """The chosen files and folders → photo/video files (a folder: with its sub-folders, e.g. a
    Google Takeout download; hidden ones and a backup's own folders are left out)."""
    out = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            for dirpath, dirnames, filenames in os.walk(p):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != "Logs")
                out += [os.path.join(dirpath, f) for f in sorted(filenames)
                        if not f.startswith(".") and category_for(f)]
        elif p.is_file():
            out.append(str(p))
    seen, uniq = set(), []
    for p in out:
        key = os.path.realpath(p)
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def _home(rel, base):
    """The folder a version goes to: the phone file's folder – or, when the phone file already
    is in its video's folder ".../<base>/", the folder above it (tidy() moves it in)."""
    parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
    if parent.rsplit("/", 1)[-1] == base:
        parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
    return parent


def match(paths, set_dir):
    """[Item] for the downloaded files `paths` against the backup folder `set_dir` (read only)."""
    names, have = _backup_names(set_dir)
    set_dir = Path(set_dir).resolve()
    items = []
    for p in paths:
        try:
            size = os.path.getsize(p)
        except OSError:
            continue
        it = Item(str(p), size, base_of(p))
        rels = names.get(it.base, [])
        homes = {_home(r, it.base) for r in rels}
        if not category_for(os.path.basename(p)):
            it.problem = N_("not a photo or video")
        elif set_dir in Path(p).resolve().parents:
            it.problem = N_("it is in the backup already")
        elif (os.path.basename(p).lower(), size) in have:
            it.problem = N_("already in the backup (same name and size)")
        elif not rels:
            it.problem = N_("no phone file of this name in the backup")
        elif len(homes) > 1:
            it.problem = N_("several phone files of this name in the backup")
        else:
            it.phone_rel = sorted(rels, key=lambda r: (len(r.rsplit("/", 1)[-1]), r))[0]
        items.append(it)
    return items


class VersionsSource:
    """The chosen downloaded files (read only), each placed next to its phone file."""

    kind = N_("Files downloaded from Google")
    skip_text = N_("not a photo/video file")

    def __init__(self, items):
        self.items = [it for it in items if it.ok]
        self.root = Path(os.path.dirname(self.items[0].path)) if self.items else Path(".")
        self.device_name = ""
        self.serial = ""
        self.description = tr("%d files downloaded from Google", len(self.items))
        self.folders_text = "; ".join(sorted({os.path.dirname(it.path) for it in self.items}))
        self.fallback_reason = None
        self.supports_phone_hash = True          # every source file is hashed separately
        self._home = {Path(it.path).as_posix(): _home(it.phone_rel, it.base) for it in self.items}

    def list_files(self, folders=None):
        files = []
        for it in self.items:
            try:
                st = os.stat(it.path)
            except OSError:
                continue
            files.append(SourceFile(Path(it.path).as_posix(), st.st_size, int(st.st_mtime),
                                    KEY_PREFIX + os.path.basename(it.path)))
        return files, []

    def category_of(self, sf):
        return category_for(sf.name)

    def placement(self, sf, taken, cat):
        return Path(self._home.get(sf.rel, ""))

    def phone_hashes(self, rels):
        out = {}
        for r in rels:
            try:
                out[r] = sha256_file(Path(r))
            except OSError:
                pass
        return out

    def open_stream(self, sf):
        return file_chunks(Path(sf.rel))

    def is_connected(self):
        return all(os.path.isfile(it.path) for it in self.items)

    def close(self):
        pass


def perform(items, backup_parents, cfg, interactive=True, cancel=None):
    """Add the matched files to the backup (all its connected copies). Same result as
    perform_backup: (status, report paths, results, verdict)."""
    from . import setfolders
    from .backup import perform_backup
    src = VersionsSource(items)
    if not src.items:
        raise ValueError(tr("None of the chosen files belongs to a phone file of this backup."))
    parents = [Path(p) for p in backup_parents]
    return perform_backup(src, None, None, [""], [p.parent.parent for p in parents], cfg,
                          interactive=interactive, cancel=cancel,
                          parent_name=setfolders.rel_of(parents[0]), mode="import",
                          source_label="Google downloads")

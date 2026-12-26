"""An import: files that are already in the backup are recognised BEFORE anything is copied
(user request 2026-12-26 – a 90 GB import took an hour for one new photo).

A file imported from a folder carries another key than the same file backed up from the phone
("import:<path>" against the phone path), so the backup's list did not know it: every file was
copied onto the drive, read back, and only then dropped as a duplicate. Now, in stages – only
what is still open goes on to the next one:

1. size: no file of exactly this size in the backup → certainly new (nothing is read);
2. full check (default): the source file is read ONCE and its SHA-256 is compared with the
   SHA-256 the backup's list keeps for the files of that size – the backup drive is not read;
   quick check (the user's choice, a small risk): same name and same size as a file in the
   backup counts as the same file without reading it; a file whose size matches but not its
   name still gets the full check.

A recognised file only gets its line in the backup's list (so the next import knows it at once).
"""

import os
import sqlite3
from datetime import datetime
from pathlib import Path

from .copier import HashCancelled, sha256_file
from .layout import safe_name

FULL, QUICK = "full", "quick"


class _Known:
    """The files of one backup folder by size: {size: [(rel, sha, taken, date_source)]} – the
    newest line of every place only (an older line of a place written again does not count)."""

    def __init__(self, d):
        self.d = d
        self.by_size = {}
        try:
            rows = d.index.db.execute(
                "SELECT rel_path, size, sha256, taken, date_source FROM files WHERE rowid IN "
                "(SELECT MAX(rowid) FROM files GROUP BY rel_path)").fetchall()
        except sqlite3.Error:
            rows = []
        for rel, size, sha, taken, how in rows:
            self.by_size.setdefault(size, []).append((rel, sha, taken, how))
        self._there = {}

    def there(self, rel):
        if rel not in self._there:
            self._there[rel] = os.path.isfile(os.path.join(self.d.parent, rel))
        return self._there[rel]

    def candidates(self, size):
        return self.by_size.get(size, ())


def _taken(text):
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None


def match(source, todo, dests, mode=FULL, cancel=None, progress=None):
    """todo [(sf, cat, need)] → (rest, found): rest without the files every drive of `need`
    already has; found = {"by_hash": n, "by_name": n} – how many files were recognised.
    Only for sources whose files are local (source.local_path); only simple drives."""
    from .reconcile import simple
    local = getattr(source, "local_path", None)
    found = {"by_hash": 0, "by_name": 0}
    if local is None or not todo:
        return todo, found
    known = {d: _Known(d) for d in dests if simple(d) and d.alive}
    if not known:
        return todo, found
    rest = []
    n = len(todo)
    for i, (sf, cat, need) in enumerate(todo, 1):
        if cancel is not None and cancel.is_set():
            from .copier import Cancelled
            raise Cancelled()
        if progress:
            progress(i, n)
        still = []
        sha = None                          # the source file's SHA-256, read at most once
        how_found = None
        for d in need:
            k = known.get(d)
            cands = [c for c in (k.candidates(sf.size) if k else ()) if k.there(c[0])]
            if not cands:
                still.append(d)
                continue
            hit = None
            if mode == QUICK:
                name = safe_name(sf.name).casefold()
                hit = next((c for c in cands if c[0].rsplit("/", 1)[-1].casefold() == name), None)
                if hit:
                    how_found = how_found or "by_name"
            if hit is None:
                if sha is None:
                    try:
                        sha = sha256_file(Path(local(sf)), cancel)
                    except HashCancelled:
                        raise
                    except OSError:
                        sha = ""
                hit = next((c for c in cands if sha and c[1] == sha), None)
                if hit:
                    how_found = "by_hash"
            if hit is None:
                still.append(d)
                continue
            rel, there_sha, taken, how = hit
            d.index.add(sf.source_key, sf.size, sf.mtime, sha or there_sha, rel, cat, _taken(taken),
                        how or "")
        if still:
            rest.append((sf, cat, still))
        elif how_found:
            found[how_found] += 1
    for d in known:
        d.index.commit()
    return rest, found

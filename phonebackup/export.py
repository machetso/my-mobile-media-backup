"""Second backup: export a backup folder to another drive as full / differential / incremental
runs, and restore a complete copy from such a chain.

Target layout:
  <target base>/<Phone - Owner>/2026-11-02_14-30-00_full/2026/26.01/...
                               /2026-11-20_09-12-45_incremental/...
                               /2026-12-01_18-03-10_differential/...
                               /.phonebackup-export/catalog.sqlite

full          = everything
differential  = everything new/changed since the last FULL export
incremental   = everything new/changed since the last export of ANY type
"""

import hashlib
import os
import re
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import gfs, ui
from .copier import Cancelled, file_chunks, stream_copy
from .i18n import tr, trp
from .index import INTERNAL_DIR, open_readonly_lookup
from .media import category_for
from .migrate import NO_KEEP, convert_rel, decision
from .report import both, logs_dir, unique_basename, write_reports
from .safety import inside, safe_rel, valid_run_folder

EXPORT_DIR = ".phonebackup-export"
MODES = ("full", "differential", "incremental")
# a run that did not finish – the next safety copy to the same target continues it (user request
# 2026-12-14: resume when the connection to a drive, network drive or the cloud breaks off)
UNFINISHED = ("RUNNING", "CANCELLED", "STOPPED", "INTERRUPTED")
RECONNECT_WAIT = 120          # seconds to wait for a lost target/source before the run is interrupted


def unfinished(run):
    return bool(run.status) and run.status.startswith(UNFINISHED)


class Interrupted(Exception):
    """The connection to the target or the source is gone (and did not come back in time)."""


@dataclass
class Run:
    id: int
    type: str
    folder: str
    started: str
    finished: str
    status: str


class Catalog:
    def __init__(self, target_parent):
        self.parent = Path(target_parent)
        self._open()

    def _open(self):
        d = self.parent / EXPORT_DIR
        d.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(d / "catalog.sqlite"))
        try:        # a catalog from a drive / Google Drive is not trusted: no triggers/views run
            self.db.execute("PRAGMA trusted_schema=OFF")
        except sqlite3.Error:
            pass
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT,
                folder TEXT, started TEXT, finished TEXT, status TEXT);
            CREATE TABLE IF NOT EXISTS files(run_id INTEGER, rel TEXT, size INTEGER,
                mtime INTEGER, sha256 TEXT, PRIMARY KEY(run_id, rel));
            -- a file moved inside the backup (2026-12-14): not copied again – its entry in the new
            -- run points to where its bytes already are (refs), its old place is gone from then on
            CREATE TABLE IF NOT EXISTS refs(run_id INTEGER, rel TEXT, stored_run INTEGER,
                stored_rel TEXT, PRIMARY KEY(run_id, rel));
            CREATE TABLE IF NOT EXISTS gone(run_id INTEGER, rel TEXT, PRIMARY KEY(run_id, rel));""")
        self.db.commit()
        self._last_commit = time.monotonic()

    def reopen(self):
        """After the target came back (a drive plugged in again): a new connection – the old one
        points to a device that is gone. What was not committed is lost: the caller adds it again."""
        try:
            self.db.close()
        except sqlite3.Error:
            pass
        self._open()

    def resumable(self):
        """The newest run if it did not finish (interrupted, cancelled …) – the next safety copy
        continues it in its own folder instead of starting again."""
        runs = gfs.active(self.runs())
        if runs and unfinished(runs[-1]) and valid_run_folder(runs[-1].folder):
            return runs[-1]
        return None

    def continue_run(self, run_id):
        self.db.execute("UPDATE runs SET status='RUNNING', finished=NULL WHERE id=?", (run_id,))
        self.db.commit()

    def runs(self):
        return [Run(*r) for r in self.db.execute(
            "SELECT id,type,folder,started,finished,status FROM runs ORDER BY id")]

    def last_full(self):
        fulls = [r for r in self.runs() if r.type == "full" and r.status == "COMPLETED"]
        return fulls[-1] if fulls else None

    def state(self, run_ids):
        """rel -> (size, mtime, sha, run id, stored run id, stored rel) after the runs in this order:
        later runs win, a place a run marks as gone (moved away) disappears. stored = where the
        bytes are: the run's own folder, or – for a moved file – an earlier run's folder."""
        out = {}
        for rid in run_ids:
            for (rel,) in self.db.execute("SELECT rel FROM gone WHERE run_id=?", (rid,)):
                out.pop(rel, None)
            refs = {rel: (sr, srel) for rel, sr, srel in self.db.execute(
                "SELECT rel, stored_run, stored_rel FROM refs WHERE run_id=?", (rid,))}
            for rel, size, mtime, sha in self.db.execute(
                    "SELECT rel,size,mtime,sha256 FROM files WHERE run_id=?", (rid,)):
                sr, srel = refs.get(rel, (rid, rel))
                out[rel] = (size, mtime, sha, rid, sr, srel)
        return out

    def files_of(self, run_ids):
        return {rel: v[:3] for rel, v in self.state(run_ids).items()}

    def baseline_state(self, mode, without=None):
        """Like baseline(), with where every file is stored (see state). without = a run that is
        being continued (its own files are not the baseline)."""
        if mode == "full":
            return {}
        full = self.last_full()
        if full is None:
            return None
        if mode == "differential":
            return self.state([full.id])
        runs = [r for r in gfs.active(self.runs()) if r.id != without]
        return self.state([r.id for r in gfs.chain(runs, runs[-1].id)]) if runs else {}

    def add_ref(self, run_id, rel, stored_run, stored_rel):
        self.db.execute("INSERT OR REPLACE INTO refs VALUES (?,?,?,?)", (run_id, rel, stored_run, stored_rel))

    def add_gone(self, run_id, rel):
        self.db.execute("INSERT OR REPLACE INTO gone VALUES (?,?)", (run_id, rel))

    def moved_in(self, run_id):
        """[(old rel, new rel)] a run recorded as moved."""
        gone = {r for (r,) in self.db.execute("SELECT rel FROM gone WHERE run_id=?", (run_id,))}
        return [(srel, rel) for rel, srel in self.db.execute(
            "SELECT rel, stored_rel FROM refs WHERE run_id=?", (run_id,)) if srel in gone]

    def baseline(self, mode):
        """Files the new run can skip. None = not possible (no full export yet)."""
        if mode == "full":
            return {}
        full = self.last_full()
        if full is None:
            return None
        if mode == "differential":
            return self.files_of([full.id])
        runs = gfs.active(self.runs())
        # incremental: the current state = the restore chain of the newest export
        return self.files_of([r.id for r in gfs.chain(runs, runs[-1].id)]) if runs else {}

    def drop_run(self, run_id):
        """Forget an empty run (nothing was written)."""
        self.db.execute("DELETE FROM files WHERE run_id=?", (run_id,))
        self.db.execute("DELETE FROM refs WHERE run_id=?", (run_id,))
        self.db.execute("DELETE FROM gone WHERE run_id=?", (run_id,))
        self.db.execute("DELETE FROM runs WHERE id=?", (run_id,))
        self.db.commit()

    def mark_removed(self, run_id):
        self.db.execute("UPDATE runs SET status=? WHERE id=?", (gfs.REMOVED, run_id))
        self.db.commit()

    def new_run(self, mode, folder, started):
        cur = self.db.execute("INSERT INTO runs(type,folder,started,status) VALUES (?,?,?,?)",
                              (mode, folder, started.isoformat(sep=" ", timespec="seconds"), "RUNNING"))
        self.db.commit()
        return cur.lastrowid

    def add_file(self, run_id, rel, size, mtime, sha):
        self.db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?)", (run_id, rel, size, mtime, sha))
        now = time.monotonic()                 # at most one commit (= several fsyncs) per second
        if now - self._last_commit >= 1.0:
            self.db.commit()
            self._last_commit = now

    def finish_run(self, run_id, status):
        self.db.execute("UPDATE runs SET finished=?, status=? WHERE id=?",
                        (datetime.now().isoformat(sep=" ", timespec="seconds"), status, run_id))
        self.db.commit()

    def close(self):
        self.db.commit()          # sqlite3 throws away what is not committed when closing
        self.db.close()


def has_catalog(path):
    return (Path(path) / EXPORT_DIR / "catalog.sqlite").is_file()


def scan_backup(parent):
    """All files of a backup folder (without internal data). rel -> (size, mtime)."""
    parent = Path(parent)
    out = {}
    for dirpath, dirnames, filenames in os.walk(parent):
        dirnames[:] = sorted(d for d in dirnames if d not in (INTERNAL_DIR, EXPORT_DIR))
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            try:
                st = p.stat()
            except OSError:
                continue
            out[p.relative_to(parent).as_posix()] = (st.st_size, int(st.st_mtime))
    return out


def _category(rel):
    """photo / video / raw for files in the year/month folders (by the file type, since photos and
    videos share the month folder), other for everything else."""
    parts = rel.replace("\\", "/").split("/")
    if len(parts) < 3 or not re.fullmatch(r"\d{4}", parts[0]) or parts[1].lower() == "other":
        return "other"
    return category_for(parts[-1]) or "other"


def find_moves(todo, baseline, current, known, target_parent, folders):
    """{rel: (stored run id, stored rel, old rel or None)} – files of `todo` whose content (size +
    SHA-256 from the backup's list) the safety copy already holds at another place (user
    2026-12-14: the versions of a video were put into one folder – not copied again). old rel =
    the place the file left (no longer in the backup): it is recorded as gone, so a restore puts
    the file only at its new place. A stored file that is missing or has another size on the
    drive is not used (then the file is copied as before)."""
    if not baseline:
        return {}
    by_content = {}
    for orel, v in baseline.items():
        if v[2]:
            by_content.setdefault((v[0], v[2]), []).append(orel)
    out, used = {}, set()
    for rel, sz, _mt in todo:
        if rel in baseline:                  # changed at its place: copied as before
            continue
        k = known.get(rel)
        sha = k[1] if k and k[0] == sz else None
        if not sha:
            continue
        # an old place that is no longer in the backup first (= moved), then any copy
        for orel in sorted(by_content.get((sz, sha), []), key=lambda o: (o in current or o in used, o)):
            v = baseline[orel]
            folder, srel = folders.get(v[4]), v[5]
            if not folder or not valid_run_folder(folder) or safe_rel(srel) is None:
                continue
            p = inside(Path(target_parent) / folder, srel)
            try:
                ok = p is not None and p.is_file() and p.stat().st_size == sz
            except OSError:
                ok = False
            if not ok:
                continue
            old = orel if orel not in current and orel not in used else None
            if old:
                used.add(old)
            out[rel] = (v[4], srel, old)
            break
    return out


def _verified_copy(src, dst_dir_tmp, final, expected_sha, cfg, prog, cancel=None, overwrite=False):
    """Copy one file with read-back verification. Returns (status, sha).
    Never raises for a single file (a too long name, a disk error … becomes an ERROR row) and,
    unless `overwrite`, never replaces an existing file (e.g. IMG.jpg vs IMG.JPG on exFAT)."""
    final = Path(final)
    if not overwrite and final.exists():
        return both.tr("ERROR: a file with this name is already there (names that differ only in "
                       "upper/lower case?) - not overwritten"), None
    tmp = Path(dst_dir_tmp) / f"{uuid.uuid4().hex}.part"
    try:
        sha, n, (w,) = stream_copy(file_chunks(src), [tmp], fsync=cfg.get("fsync", True),
                                   on_bytes=lambda b: prog.update(add_bytes=b), cancel=cancel)
    except OSError as e:
        return both.tr("ERROR: cannot read source (%s)", e), None
    if w.error or w.sha256 != sha:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return (both.tr("ERROR: write failed: %s", w.error) if w.error
                else both.tr("ERROR: verification failed")), None
    try:
        final.parent.mkdir(parents=True, exist_ok=True)
        if not overwrite and final.exists():
            raise FileExistsError(tr("a file with this name is already there - not overwritten"))
        os.replace(tmp, final)
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return both.tr("ERROR: cannot write the file (%s)", e), None
    try:
        st = os.stat(src)
        os.utime(final, (st.st_atime, st.st_mtime))
    except OSError:
        pass
    if expected_sha and expected_sha != sha:
        return both.tr("WARNING: copied, but the source file differs from the SHA-256 recorded when "
                       "it was backed up - the source drive may be damaged"), sha
    return both.tr("OK - copied and verified"), sha


def perform_export(source_parent, target_base, mode, cfg, cancel=None, now=None):
    from . import migrate, setfolders
    source_parent = Path(source_parent)
    setfolders.relocate(target_base, cfg)             # old 'Phone - Owner' exports -> Owner/Phone
    target_parent = Path(target_base) / setfolders.rel_of(source_parent)
    keep = migrate.effective_keep(cfg, source_parent)   # old month folders -> 2026/26.02 (both
    migrate.ensure_converted(source_parent, keep=keep)  # sides, the same folders kept)
    migrate.ensure_converted(target_parent, keep=keep)
    cat = Catalog(target_parent)
    chosen_by = None
    resume = cat.resumable()
    if resume is not None and mode not in ("auto", resume.type):
        resume = None                          # another type chosen by hand: a new run
    if resume is not None:
        mode = resume.type
        chosen_by = tr("continues the interrupted safety copy of %s (%s)", resume.started, resume.folder)
        ui.info(tr("The safety copy of %s did not finish - it is continued now; files secured already are "
                   "not copied again.", resume.started))
    elif mode == "auto":                       # Grandfather-Father-Son decides
        mode, why = gfs.choose(cat.runs(), now)
        chosen_by = tr("Grandfather-Father-Son scheme: %s (%s) because %s", tr(gfs.ROLE[mode]),
                       gfs.mode_name(mode), why)
        ui.info(chosen_by)
    baseline = cat.baseline_state(mode, without=resume.id if resume else None)
    if baseline is None:
        cat.close()
        raise ValueError(tr("A differential or incremental safety copy needs a full safety copy first."))
    full = cat.last_full()
    started = datetime.now()
    t0 = time.monotonic()
    if resume is not None:
        folder = resume.folder
        done = {rel: v[:2] for rel, v in cat.state([resume.id]).items()}
    else:
        folder = f"{started:%Y-%m-%d_%H-%M-%S}_{mode}"
        n = 2
        while (target_parent / folder).exists():
            folder = f"{started:%Y-%m-%d_%H-%M-%S}_{mode}_{n}"
            n += 1
        done = {}
    run_dir = target_parent / folder
    tmp = target_parent / EXPORT_DIR / "tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)

    ui.info(tr("Scanning the backup folder ..."))
    current = scan_backup(source_parent)
    known = open_readonly_lookup(source_parent)
    todo = [(rel, sz, mt) for rel, (sz, mt) in sorted(current.items())
            if rel not in baseline or baseline[rel][0] != sz or baseline[rel][1] != mt]
    before = 0
    if done:                                   # continued run: what it secured already is skipped
        left = [t for t in todo if done.get(t[0]) != (t[1], t[2])]
        before = len(todo) - len(left)
        todo = left
        ui.info("  " + trp("%d file was secured before the interruption.",
                           "%d files were secured before the interruption.", before, before))
    folders = {r.id: r.folder for r in cat.runs()}
    moves = find_moves(todo, baseline, current, known, target_parent, folders)
    if moves:
        n_gone = sum(1 for m in moves.values() if m[2])
        ui.info("  " + trp("%d of them is already in the safety copy (moved or copied inside the backup) – "
                           "recorded, not copied again.",
                           "%d of them are already in the safety copy (moved or copied inside the backup) – "
                           "recorded, not copied again.", len(moves), len(moves))
                + (" " + trp("(%d moved)", "(%d moved)", n_gone, n_gone) if n_gone else ""))
    total = sum(sz for rel, sz, _ in todo if rel not in moves)
    ui.info("  " + trp("%d file in the backup, %d to copy (%s).", "%d files in the backup, %d to copy (%s).",
                       len(current), len(current), len(todo), ui.human_size(total)))
    if todo:
        free = shutil.disk_usage(target_parent).free
        if total > free:
            cat.close()
            raise OSError(tr("not enough space on the target: %s free, %s needed",
                             ui.human_size(free), ui.human_size(total)))

    if resume is not None:
        run_id = resume.id
        cat.continue_run(run_id)
    else:
        run_id = cat.new_run(mode, folder, started)
    run_dir.mkdir(parents=True, exist_ok=True)
    prog = ui.Progress(len(todo) - len(moves), total)
    rows, status, errors, warnings = [], "COMPLETED", 0, 0
    linked = 0
    by_cat = {}
    journal = []          # what this run recorded – added again if the catalog had to be reopened
    taken = {r.casefold() for r in done}       # names in the run folder that belong to other files

    def record(kind, *args):
        journal.append((kind, args))
        {"file": cat.add_file, "ref": cat.add_ref, "gone": cat.add_gone}[kind](run_id, *args)

    def reconnect(err):
        """The copy failed: if the target or the source is gone, wait for it (a network drive that
        drops for a moment, a cable that was pulled) – True = it is back, try the file again."""
        if _reachable(target_parent) and _reachable(source_parent):
            return False                      # a problem of this one file
        wait = cfg.get("reconnect_wait", RECONNECT_WAIT)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            lost = tr("the target") if not _reachable(target_parent) else tr("the backup (source)")
            ui.status(tr("The connection to %s is lost - waiting for it (%d s) ...", lost,
                         int(end - time.monotonic())))
            time.sleep(1)
            if _reachable(target_parent) and _reachable(source_parent):
                ui.status("")
                ui.warn(tr("The connection is back - the safety copy goes on."))
                cat.reopen()
                for kind, args in journal:
                    {"file": cat.add_file, "ref": cat.add_ref, "gone": cat.add_gone}[kind](run_id, *args)
                tmp.mkdir(parents=True, exist_ok=True)
                return True
        ui.status("")
        lost = tr("the target") if not _reachable(target_parent) else tr("the backup (source)")
        raise Interrupted(both.tr("the connection to %s was lost (%s)", lost, err))

    try:
        for i, (rel, sz, mt) in enumerate(todo, 1):
            k = known.get(rel)
            expected = k[1] if k and k[0] == sz else None
            if rel in moves:                     # bytes already in the safety copy (2026-12-14)
                stored_run, stored_rel, old = moves[rel]
                record("file", rel, sz, mt, expected)
                record("ref", rel, stored_run, stored_rel)
                if old:
                    record("gone", old)
                st = (both.tr("OK - moved inside the backup; already in the safety copy (%s), not copied again",
                              folders.get(stored_run, "")) if old else
                      both.tr("OK - the same content is already in the safety copy (%s), not copied again",
                              folders.get(stored_run, "")))
                prog.update(files_done=i, current=Path(rel).name)
                rows.append([i, Path(rel).name, tr(_category(rel)), ui.human_size(sz), sz, rel, st,
                             expected, f"{folders.get(stored_run, '')}/{stored_rel}"])
                linked += 1
                continue
            token = prog.begin(Path(rel).name)
            try:
                st, sha = None, None
                if resume is not None and rel.casefold() not in taken:
                    st, sha = _secured_before(run_dir / rel, sz, expected)
                while st is None:
                    st, sha = _verified_copy(source_parent / rel, tmp, run_dir / rel, expected, cfg, prog,
                                             cancel, overwrite=resume is not None and rel.casefold() not in taken)
                    if st.startswith("ERROR") and reconnect(st):
                        st, sha = None, None       # back again: this file once more
            finally:
                prog.end(token)
            if sha:
                record("file", rel, sz, mt, sha)
                taken.add(rel.casefold())
                c = _category(rel)
                by_cat.setdefault(c, [0, 0])
                by_cat[c][0] += 1
                by_cat[c][1] += sz
            if st.startswith("ERROR"):
                errors += 1
            elif st.startswith("WARNING"):
                warnings += 1
            rows.append([i, Path(rel).name, tr(_category(rel)), ui.human_size(sz), sz, rel, st,
                         sha or "", f"{folder}/{rel}" if sha else ""])
    except (KeyboardInterrupt, Cancelled):
        status = "CANCELLED by user"
    except Interrupted as e:
        status = f"INTERRUPTED - {e}"
        ui.error(tr("Safety copy interrupted: %s", e))
    except Exception as e:  # noqa: BLE001 - the run must never stay RUNNING without a report
        if not (_reachable(target_parent) and _reachable(source_parent)):
            status = f"INTERRUPTED - {both.tr('the connection to the target or the source was lost')} ({e})"
        else:
            status = f"STOPPED - {type(e).__name__}: {e}"
        ui.error(tr("Safety copy stopped: %s", e))
    finally:
        prog.finish()
        shutil.rmtree(tmp, ignore_errors=True)
    if status == "COMPLETED" and errors:
        status = "COMPLETED WITH ERRORS"
    try:
        cat.finish_run(run_id, status)
        _remember_generations(cfg, source_parent, target_base, cat)
        cat.close()
    except (sqlite3.Error, OSError):           # the target is gone: the run stays RUNNING there and
        pass                                   # is continued by the next safety copy

    duration = time.monotonic() - t0
    ok = status == "COMPLETED" and not warnings
    n = sum(v[0] for v in by_cat.values())
    b = sum(v[1] for v in by_cat.values())
    verdict = (both.trp("EVERYTHING SECURED CORRECTLY - %d file (%s) verified with SHA-256.",
                        "EVERYTHING SECURED CORRECTLY - %d files (%s) verified with SHA-256.",
                        n, n, ui.human_size(b))
               if ok else _attention(status, errors, warnings))
    if status.startswith(UNFINISHED):
        verdict = both.tr("%s The next safety copy to this target continues where this one stopped.", verdict)
    if mode == "full":
        basis = tr("none (full safety copy of everything)")
    elif mode == "differential":
        basis = tr("last full safety copy: %s", full.folder)
    else:
        basis = tr("the current state since the last full safety copy (%s)", full.folder)

    def files_size(k, size):
        return trp("%d file, %s", "%d files, %s", k, k, ui.human_size(size))

    sections = [
        (tr("General"), [(tr("Safety copy type"), tr("%s – %s", gfs.mode_name(mode), tr(gfs.ROLE[mode]))),
                         (tr("Chosen by"), chosen_by or tr("manual choice")), (tr("Status"), status),
                         (tr("Source (backup folder)"), str(source_parent)),
                         (tr("Target folder of this run"), str(run_dir)),
                         (tr("Compared with"), basis),
                         (tr("Started"), f"{started:%Y-%m-%d %H:%M:%S}"),
                         (tr("Duration"), ui.human_duration(duration)),
                         (tr("Average speed"), tr("%s/s", ui.human_size(b / duration if duration > 0 else 0)))]),
        (tr("Data copied"), [(tr("Total"), files_size(n, b))] +
         [(tr(c.capitalize()), files_size(v[0], v[1])) for c, v in sorted(by_cat.items())] +
         [(tr("Files in backup"), str(len(current))),
          (tr("Unchanged (not copied)"), str(len(current) - len(todo) - before)),
          (tr("Secured before the interruption (continued run)"), str(before)),
          (tr("Moved or copied inside the backup (recorded, not copied again)"), str(linked)),
          (tr("Errors"), str(errors)), (tr("Warnings"), str(warnings))]),
    ]
    columns = [tr("Nr"), tr("File"), tr("Type"), tr("Size"), tr("Bytes"), tr("Path in backup"), tr("Status"),
               tr("SHA-256"), tr("Location")]
    # file name English, title inside translated
    set_key = setfolders.key_of(source_parent)
    title = tr("Safety copy (%s) %s - %s", gfs.mode_name(mode), set_key, f"{started:%Y-%m-%d %H:%M}")
    try:
        rdir = logs_dir(run_dir)
        base = unique_basename(rdir, f"Export {set_key} {mode}", started)
        paths = write_reports(rdir, base, title, ok, verdict, sections, columns, rows)
    except OSError:                            # the target is gone: the report stays on this computer
        from .adbdownload import data_dir
        rdir = Path(data_dir()) / "safety-copy-reports" / set_key
        rdir.mkdir(parents=True, exist_ok=True)
        base = unique_basename(rdir, f"Export {set_key} {mode}", started)
        paths = write_reports(rdir, base, title, ok, verdict, sections, columns, rows)
    (ui.ok if ok else ui.error)(verdict)
    return status, paths, verdict


def _reachable(path):
    """The folder can still be reached (a drive pulled out, a network drive that dropped: no)."""
    try:
        return os.path.isdir(path) and os.access(path, os.R_OK)
    except OSError:
        return False


def _secured_before(final, size, expected):
    """A continued run: the file may be in the run folder already (copied, but the interruption came
    before it was recorded). Kept if it is complete and has the SHA-256 of the backup – (status,
    sha) or (None, None) = copy it (again)."""
    try:
        if not expected or not final.is_file() or final.stat().st_size != size:
            return None, None
        h = hashlib.sha256()
        with open(final, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return None, None
    if h.hexdigest() != expected:
        return None, None
    return both.tr("OK - secured before the interruption (checked with SHA-256)"), expected


def _remember_generations(cfg, source_parent, target, cat):
    """For Manage backups → Overview: which generations this storage has (user request 2026-11-17)."""
    from . import generations, setfolders
    try:
        generations.remember(cfg, setfolders.key_of(source_parent), str(target), cat.runs())
    except Exception:  # noqa: BLE001 - the export itself is done
        pass


def _attention(status, errors, warnings):
    """Verdict of an export that did not go perfectly (English value + shown text)."""
    return both.tr("ATTENTION - %s", both.tr("%s, %s, %s", status,
                                             both.trp("%d error", "%d errors", errors, errors),
                                             both.trp("%d warning", "%d warnings", warnings, warnings)))


def restore_chain(cat, upto_id):
    """Exports needed to restore the state of export `upto_id`. Each file is restored only once
    (from the newest export that contains it)."""
    return gfs.chain(cat.runs(), upto_id)


def remove_runs(target_parent, run_ids, keep=None):
    """Delete retired exports (GFS cleanup, only after the user confirmed). Never deletes an
    export that a remaining export needs. Returns (removed folders, problems – shown text)."""
    target_parent = Path(target_parent).resolve()
    cat = Catalog(target_parent)
    try:
        allowed = {r.id: r for r in gfs.to_retire(cat.runs(), keep)}
        removed, problems = [], []
        for rid in run_ids:
            r = allowed.get(rid)
            if r is None:
                problems.append(tr("safety copy %s is still needed - not removed", rid))
                continue
            folder = (target_parent / str(r.folder)).resolve()
            # only a real run folder, directly in this export folder (the catalog may be tampered)
            if not valid_run_folder(r.folder) or folder.parent != target_parent:
                problems.append(tr("%s: unexpected folder - not removed", r.folder))
                continue
            try:
                if folder.exists():
                    shutil.rmtree(folder)
                cat.mark_removed(rid)
                removed.append(r.folder)
            except OSError as e:
                problems.append(f"{r.folder}: {e}")
        return removed, problems
    finally:
        cat.close()


def folder_size(path):
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.stat(os.path.join(dirpath, fn)).st_size
            except OSError:
                pass
    return total


def perform_restore(target_parent, upto_id, restore_dir, cfg, cancel=None):
    target_parent = Path(target_parent)
    restore_dir = Path(restore_dir)
    cat = Catalog(target_parent)
    chain = restore_chain(cat, upto_id)
    if not chain:
        cat.close()
        raise ValueError(tr("No completed full safety copy found - nothing to restore from."))
    from .setfolders import key_of
    keep = decision(cfg, key_of(target_parent)) or NO_KEEP     # restored in the new layout
    plan, refused = {}, []
    by_id = {r.id: r for r in cat.runs()}
    # later runs win; a moved file is restored only at its new place, from where its bytes are
    for rel, (sz, _mt, sha, _rid, stored_run, stored_rel) in cat.state([r.id for r in chain]).items():
        run = by_id.get(stored_run)
        if (run is None or safe_rel(rel) is None or safe_rel(stored_rel) is None
                or not valid_run_folder(run.folder)):
            refused.append(rel)                        # would leave the restore folder
            continue
        plan[rel] = (run, sz, sha, stored_rel)
    cat.close()
    for rel in refused:
        ui.error(tr("Refused (the catalog points outside the folders): %s", repr(rel)))
    started = datetime.now()
    t0 = time.monotonic()
    tmp = restore_dir / ".restore-tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    total = sum(v[1] for v in plan.values())
    ui.info(trp("Restoring %d file (%s) from: %s", "Restoring %d files (%s) from: %s", len(plan),
                len(plan), ui.human_size(total), " + ".join(r.folder for r in chain)))
    prog = ui.Progress(len(plan), total)
    rows, errors, status = [], 0, "COMPLETED"
    try:
        for i, (rel, (run, sz, sha, stored_rel)) in enumerate(sorted(plan.items()), 1):
            # an export from before 2026-11-09 is restored in the new layout (2026/26.02)
            src = inside(target_parent / run.folder, stored_rel)
            dst = inside(restore_dir, convert_rel(rel, keep) or rel)
            if src is None or dst is None:
                st, got = both.tr("ERROR: path outside the safety copy or restore folder - refused"), None
            else:
                st, got = _verified_copy(src, tmp, dst, sha, cfg, prog, cancel, overwrite=True)
            if not st.startswith("OK"):
                errors += 1
            rows.append([i, Path(rel).name, ui.human_size(sz), rel, run.folder, st, got or ""])
            prog.update(files_done=i, current=Path(rel).name)
    except (KeyboardInterrupt, Cancelled):
        status = "CANCELLED by user"
    finally:
        prog.finish()
        shutil.rmtree(tmp, ignore_errors=True)
    errors += len(refused)
    ok = status == "COMPLETED" and not errors
    verdict = (both.trp("RESTORE OK - %d file restored and verified.",
                        "RESTORE OK - %d files restored and verified.", len(rows), len(rows)) if ok
               else both.tr("ATTENTION - %s", both.trp("%s, %d file with problems", "%s, %d files with problems",
                                                       errors, status, errors)))
    sections = [(tr("General"), [(tr("Restored from"), str(target_parent)),
                                 (tr("Used safety copies"), "\n".join(f"{gfs.mode_name(r.type)}: {r.folder}"
                                                                for r in chain)),
                                 (tr("Restored to"), str(restore_dir)),
                                 (tr("Duration"), ui.human_duration(time.monotonic() - t0)),
                                 (tr("Average speed"),
                                  tr("%s/s", ui.human_size(prog.bytes / max(time.monotonic() - t0, 0.001))))])]
    base = unique_basename(logs_dir(restore_dir), "Restore report", started)   # file name: English
    paths = write_reports(logs_dir(restore_dir), base, tr("Restore %s - %s", target_parent.name,
                                                f"{started:%Y-%m-%d %H:%M}"),
                          ok, verdict, sections,
                          [tr("Nr"), tr("File"), tr("Size"), tr("Path"), tr("Taken from safety copy"), tr("Status"),
                           tr("SHA-256")], rows)
    (ui.ok if ok else ui.error)(verdict)
    return status, paths, verdict

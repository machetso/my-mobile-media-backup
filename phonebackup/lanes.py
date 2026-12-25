"""Copying over several connections at the same time (user request 2026-12-24): e.g. the USB cable
AND the phone app over Wi-Fi. Each connection ("lane") has its own thread and takes the next file
from a shared list – the cable from the front, a slower lane from the back, so they meet near the
end. A lane only moves the file from the phone into checked temporary copies (backup._transfer);
the copies take their place in the backup in the backup's own thread (backup._place), so the index
and the names work exactly as with one connection.

A lane whose connection is lost gives its file back and ends – the other lanes go on. Only when no
lane is left the backup waits for another connection (SourceSwitch.wait_for_new), exactly as
before.

Also here: the speed log of a run (SpeedLog) – the curve in the report."""

import collections
import threading
import time

from . import ui
from .i18n import tr


# =========================================================================== SHA-256 on the phone

class SharedHashes:
    """The phone's SHA-256 of every file, whichever connection asked for it."""

    def __init__(self):
        self.results = {}
        self.cond = threading.Condition()

    def put(self, res):
        with self.cond:
            self.results.update(res)
            self.cond.notify_all()

    def get(self, rel):
        with self.cond:
            return self.results.get(rel)


class LaneHasher(threading.Thread):
    """Like sources.PhoneHasher, for one lane: hashes ahead in the lane's own order and skips the
    files another lane has taken. A file it did not plan (given back by a lost lane) is hashed on
    demand."""

    def __init__(self, source, rels, shared, skip, batch_chars=3000):
        super().__init__(daemon=True)
        self.source, self.rels, self.shared, self.skip = source, list(rels), shared, skip
        self.planned = set(self.rels)
        self.batch_chars = batch_chars
        self.finished = set()
        self.skipped = set()
        self.cond = threading.Condition()
        self._stop_flag = False

    def run(self):
        batch, length = [], 0
        for r in self.rels + [None]:
            if r is not None:
                if self.skip(r) or self.shared.get(r) is not None:
                    with self.cond:
                        self.skipped.add(r)
                        self.cond.notify_all()
                else:
                    batch.append(r)
                    length += len(r) + 12
            if batch and (r is None or length >= self.batch_chars):
                if self._stop_flag:
                    break
                try:
                    res = self.source.phone_hashes(batch)
                except Exception:  # noqa: BLE001 - "n/a" for these files, the copies are still compared
                    res = {}
                self.shared.put(res)
                with self.cond:
                    self.finished.update(batch)
                    self.cond.notify_all()
                batch, length = [], 0
        with self.cond:
            if not self._stop_flag:
                self.finished.update(r for r in self.rels if r not in self.skipped)
            self.cond.notify_all()

    def _known(self, rel):
        return (self._stop_flag or rel in self.finished or rel in self.skipped
                or rel not in self.planned)

    def ready(self, rel):
        with self.cond:
            return self._known(rel) or self.shared.get(rel) is not None

    def get(self, rel, timeout=600):
        with self.cond:
            self.cond.wait_for(lambda: self._known(rel) or self.shared.get(rel) is not None, timeout=timeout)
            in_plan = rel in self.finished
        got = self.shared.get(rel)
        if got is not None or in_plan:
            return got
        try:                                   # not hashed by this lane: ask the phone now
            res = self.source.phone_hashes([rel]) or {}
        except Exception:  # noqa: BLE001
            res = {}
        self.shared.put(res)
        return res.get(rel)

    def stop(self):
        """Stopped (the lane changed its order): a file asked for later is hashed on demand."""
        with self.cond:
            self._stop_flag = True
            self.cond.notify_all()


# =========================================================================== speed log

def _short_kind(kind):
    k = (kind or "").lower()
    if "wi-fi" in k or "wifi" in k or "wireless" in k:
        return "wifi"
    return "cable"


class SpeedLog:
    """Which connection moved how many bytes when (start, end, bytes, connection) per file."""

    def __init__(self):
        self.t0 = time.monotonic()
        self.items = []
        self._lock = threading.Lock()

    def add(self, start, end, nbytes, kind):
        if nbytes > 0 and end >= start:
            with self._lock:
                self.items.append((start - self.t0, end - self.t0, nbytes, kind))

    def kinds(self):
        seen = []
        for _s, _e, _b, k in self.items:
            if k not in seen:
                seen.append(k)
        return seen

    def bins(self, max_bins=40, min_width=5.0):
        """[(from_s, to_s, {kind: MB/s})] – each file's bytes spread over the time it took."""
        if not self.items:
            return []
        end = max(e for _s, e, _b, _k in self.items)
        width = max(min_width, end / max_bins)
        n = max(1, int(end / width + 0.999))
        out = [collections.defaultdict(float) for _ in range(n)]
        for s, e, b, k in self.items:
            dur = max(e - s, 0.001)
            first, last = int(s / width), min(int(e / width), n - 1)
            for i in range(first, last + 1):
                lo, hi = max(s, i * width), min(e, (i + 1) * width)
                if hi > lo or dur <= 0.001:
                    out[i][k] += b * (hi - lo) / dur if dur > 0.001 else b
        return [(i * width, min((i + 1) * width, end), {k: v / width / 1e6 for k, v in d.items()})
                for i, d in enumerate(out)]

    def per_kind(self):
        """{kind: (files, bytes, seconds busy)}"""
        out = {}
        for s, e, b, k in self.items:
            f, by, sec = out.get(k, (0, 0, 0.0))
            out[k] = (f + 1, by + b, sec + (e - s))
        return out


# =========================================================================== the lanes

class _Work:
    """The files still to copy, shared by the lanes."""

    def __init__(self, todo):
        self.items = collections.deque(enumerate(todo))
        self.lock = threading.Lock()
        self.left_bytes = sum(sf.size for sf, _c, _n in todo)
        self.claimed = {}                           # rel -> lane

    def take(self, lane, lanes):
        with self.lock:
            if not self.items:
                return None
            item = self.items[0] if lane.front else self.items[-1]
            size = item[1][0].size
            others = [ln for ln in lanes if ln is not lane and ln.alive and ln.speed]
            # a slower lane leaves a file to the others when they would finish everything sooner
            # than it finishes this one file (no big video on Wi-Fi at the very end)
            if lane.speed and others and len(self.items) > 0:
                if size / lane.speed > self.left_bytes / sum(ln.speed for ln in others):
                    return "wait"
            (self.items.popleft if lane.front else self.items.pop)()
            self.left_bytes -= size
            self.claimed[item[1][0].rel] = lane
            return item

    def give_back(self, item):
        with self.lock:
            self.items.appendleft(item)
            self.left_bytes += item[1][0].size
            self.claimed.pop(item[1][0].rel, None)

    def empty(self):
        with self.lock:
            return not self.items


class Lane:
    def __init__(self, source, front):
        self.source, self.front = source, front
        self.alive = True
        self.lost = False
        self.hard = False             # stopped answering (abort_backup), not just disconnected
        self.busy = False
        self.speed = 0.0              # bytes/s of its transfers (smoothed)
        self.thread = None
        self.hasher = None


def run(source, todo, dests, cfg, prog, cancel, placement, switch, speedlog, results_out, switches,
        mode="backup"):
    """Copies `todo` over one or more connections. Returns (status, source used last).
    results_out: list the FileResults are appended to (in the order of `todo`)."""
    from .backup import Cancelled, FileResult, _place, _transfer, both

    work = _Work(todo)
    shared = SharedHashes()
    done_q = collections.deque()          # (index, item, res, sha, wres, err, lane)
    cond = threading.Condition()
    lanes = []
    stop = threading.Event()
    failure = []                          # an unexpected error of a lane thread: raised here
    results = {}
    files_done = [0]

    def other_prefetchers_forget(lane, rel):
        for ln in lanes:
            pf = getattr(ln.source, "_prefetch", None)
            if ln is not lane and pf is not None and hasattr(pf, "forget"):
                pf.forget([rel])

    def lane_work(lane):
        try:
            while not stop.is_set() and lane.alive:
                if cancel is not None and cancel.is_set():
                    return
                item = work.take(lane, lanes)
                if item is None:
                    return
                if item == "wait":
                    time.sleep(0.5)
                    continue
                i, (sf, cat, need) = item
                other_prefetchers_forget(lane, sf.rel)
                targets = [d for d in need if d.alive]
                if not targets:
                    with cond:
                        done_q.append((i, item, None, None, None, None, lane, []))
                        cond.notify_all()
                    continue
                lane.busy = True
                t_start = time.monotonic()
                try:
                    res, sha, wres, err = _transfer(lane.source, sf, cat, targets, lane.hasher, cfg, prog, cancel)
                except Cancelled:
                    work.give_back(item)
                    return
                except Exception as e:  # noqa: BLE001
                    lane.busy = False
                    if not getattr(e, "abort_backup", False):
                        raise
                    ui.warn(str(e))
                    work.give_back(item)
                    lane.alive, lane.lost, lane.hard = False, True, True
                    return
                lane.busy = False
                if sha is None and not lane.source.is_connected() and mode != "import":
                    # this connection is gone: the file goes back, the other lanes go on
                    for w in wres or []:
                        _remove_quiet(getattr(w, "path", None))
                    work.give_back(item)
                    lane.alive, lane.lost = False, True
                    return
                t_end = time.monotonic()
                if sha is not None:
                    speedlog.add(t_start, t_end, sf.size, lane.source.kind)
                    if t_end - t_start > 0.05:
                        v = sf.size / (t_end - t_start)
                        lane.speed = v if not lane.speed else 0.7 * lane.speed + 0.3 * v
                with cond:
                    done_q.append((i, item, res, sha, wres, err, lane, targets))
                    cond.notify_all()
        except BaseException as e:  # noqa: BLE001 - handed to the backup's thread
            failure.append(e)
        finally:
            lane.busy = False
            with cond:
                cond.notify_all()

    def feed(lane):
        """Hashing on the phone and fetching ahead in the order this lane takes the files."""
        with work.lock:
            rest_sf = [it[1][0] for it in (list(work.items) if lane.front else list(reversed(work.items)))]
        if lane.hasher:
            lane.hasher.stop()
            lane.hasher = None
        src = lane.source
        if src.supports_phone_hash and rest_sf:
            lane.hasher = LaneHasher(src, [sf.rel for sf in rest_sf], shared,
                                     skip=lambda r, ln=lane: work.claimed.get(r, ln) is not ln)
            lane.hasher.start()
        if hasattr(src, "prefetch") and rest_sf:
            try:
                src.prefetch(rest_sf)
            except Exception:  # noqa: BLE001 - files are streamed one by one then
                pass

    def set_front(lane, front):
        if lane.front != front:
            lane.front = front
            feed(lane)

    def start_lane(src, front):
        lane = Lane(src, front)
        feed(lane)
        lanes.append(lane)
        lane.thread = threading.Thread(target=lane_work, args=(lane,), daemon=True)
        lane.thread.start()
        return lane

    def live():
        return [ln for ln in lanes if ln.alive]

    def notify_change():
        cb = getattr(switch, "on_change", None) if switch is not None else None
        if cb is not None:
            try:
                cb([ln.source for ln in live()])
            except Exception as e:  # noqa: BLE001 - the guard of the phone app; the copying goes on
                ui.warn(tr("Could not tell the phone app about the connection change: %s", e))

    def add_offer(got, why):
        new, on_switch = got
        cur = live()
        if any(ln.source.kind == new.kind for ln in cur):
            try:                                        # this kind of connection runs already
                new.close()
            except Exception:  # noqa: BLE001
                pass
            return
        old = cur[0].source if cur else (lanes[-1].source if lanes else source)
        if getattr(switch, "on_change", None) is None and on_switch:
            on_switch(old, new)
        done_n = files_done[0]
        if cur:
            switches.append(both.tr("%s: %s + %s at the same time (after %d of %d files)",
                                    f"{time.strftime('%H:%M:%S')}", old.kind, new.kind, done_n, len(todo)))
            ui.ok(tr("%s is used too – the files now come over two connections at the same time.", tr(new.kind)))
        else:
            switches.append(both.tr("%s: %s → %s (after %d of %d files)", f"{time.strftime('%H:%M:%S')}",
                                    old.kind, new.kind, done_n, len(todo)))
            ui.ok(tr("Connection switched to %s – the backup continues (%d of %d files were already done).",
                     tr(new.kind), done_n, len(todo)))
        # the faster connection (the cable, or the only one) takes the files from the front
        cable_first = not cur or _short_kind(new.kind) == "cable"
        if cable_first:
            for ln in cur:
                set_front(ln, False)
        start_lane(new, cable_first)
        notify_change()

    def handle(entry):
        i, item, res, sha, wres, err, lane, targets = entry
        sf, cat, need = item[1]
        if res is None:
            r = FileResult(sf=sf, category=cat)
        else:                                  # the drives the copies were written to
            r = _place(res, sha, wres, err, lane.source, sf, cat, targets, cancel, placement)
        for d in need:
            if d not in targets:
                r.per_dest[d.label] = (both.tr("ERROR: destination unavailable (%s)", d.problem), "")
        results[i] = r
        files_done[0] += 1
        prog.update(files_done=files_done[0], current=sf.name)

    status = "COMPLETED"
    start_lane(source, True)
    last_source = source
    try:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            if failure:
                raise failure[0]
            got = switch.take() if switch is not None else None
            if got:
                add_offer(got, "offer")
            with cond:
                entries = list(done_q)
                done_q.clear()
            for e in entries:
                handle(e)
            if not any(d.alive for d in dests):
                status = "ABORTED (no destination drive left)"
                break
            cur = live()
            lost_now = [ln for ln in lanes if ln.lost and not getattr(ln, "reported", False)]
            for ln in lost_now:
                ln.reported = True
                if ln.hasher:
                    ln.hasher.stop()
                try:
                    ln.source.close()
                except Exception:  # noqa: BLE001 - already gone
                    pass
                if cur:
                    ui.warn(tr("The connection %s was lost – the backup continues over %s.",
                               tr(ln.source.kind), ", ".join(tr(c.source.kind) for c in cur)))
                    switches.append(both.tr("%s: %s lost – continued over %s", f"{time.strftime('%H:%M:%S')}",
                                            ln.source.kind, ", ".join(c.source.kind for c in cur)))
                    if not any(c.front for c in cur):
                        set_front(cur[0], True)
                    notify_change()
            if cur:
                cable = [ln for ln in cur if _short_kind(ln.source.kind) == "cable"]
                last_source = (cable or cur)[0].source
            for ln in cur:                     # a file given back after this lane had finished
                if not ln.thread.is_alive() and not work.empty() and not stop.is_set():
                    ln.thread = threading.Thread(target=lane_work, args=(ln,), daemon=True)
                    ln.thread.start()
            if work.empty() and all(not ln.thread.is_alive() for ln in lanes):
                with cond:
                    if not done_q:
                        break
                continue
            if not cur and not work.empty():
                hard = any(ln.hard for ln in lanes if ln.lost)
                if hard or switch is None or mode == "import":
                    status = ("ABORTED (source folder no longer reachable)" if mode == "import"
                              else "ABORTED (phone disconnected)")
                    break
                ui.warn(tr("The connection to the phone was lost – looking for another way (e.g. Wi-Fi) …"))
                got = switch.wait_for_new(cancel)
                if not got:
                    status = "ABORTED (phone disconnected)"
                    break
                add_offer(got, "lost")
                continue
            with cond:
                if not done_q and not failure:
                    cond.wait(0.5)
    except (KeyboardInterrupt, Cancelled):
        status = "CANCELLED by user"
    finally:
        stop.set()
        for ln in lanes:
            if ln.hasher:
                ln.hasher.stop()
        for ln in lanes:
            if ln.thread is not None:
                ln.thread.join(timeout=30)
        with cond:
            entries = list(done_q)
            done_q.clear()
        if not status.startswith("CANCELLED"):
            for e in entries:                  # copied already: they take their place too
                if e[3] is not None or e[2] is None:
                    handle(e)
        for e in entries:
            if e[3] is not None and status.startswith("CANCELLED"):   # temporary copies
                for w in e[4] or []:
                    _remove_quiet(getattr(w, "path", None))
        for ln in lanes:
            if ln.source is not last_source:
                try:
                    ln.source.close()
                except Exception:  # noqa: BLE001
                    pass
    results_out.extend(results[i] for i in sorted(results))
    return status, last_source


def _remove_quiet(path):
    if path:
        try:
            import os
            os.remove(path)
        except OSError:
            pass

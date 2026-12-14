"""Diagnosis (user 2026-12-11: the "Start backup?" window froze for seconds, its text drawn over
itself, a click on "Start backup" did nothing for a while): when the window's thread does not
answer for more than STALL_S seconds, what it was doing then goes into
<data dir>/logs/Window stalls.txt – stack of the window's thread, how long it hung."""

import sys
import threading
import time
import traceback
from pathlib import Path

STALL_S = 1.0          # longer than this without the window's thread answering = a stall
BEAT_MS = 200          # the window's thread "answers" this often


class StallWatch:
    def __init__(self, log_path, stall_s=STALL_S):
        from PySide6.QtCore import QTimer
        self.path = Path(log_path)
        self.stall_s = stall_s
        self.main_id = threading.get_ident()      # created in the window's thread
        self.beat = time.monotonic()
        self.timer = QTimer()
        self.timer.timeout.connect(self._beat)
        self.timer.start(BEAT_MS)
        threading.Thread(target=self._watch, daemon=True, name="stallwatch").start()

    def _beat(self):
        self.beat = time.monotonic()

    def _watch(self):
        stacks, started = [], None
        while True:
            time.sleep(0.25)
            age = time.monotonic() - self.beat
            if age > self.stall_s:
                if started is None:
                    started = self.beat
                    stacks = []
                frame = sys._current_frames().get(self.main_id)   # noqa: SLF001 - diagnosis
                if frame is not None:
                    st = "".join(traceback.format_stack(frame))
                    if not stacks or stacks[-1][1] != st:          # each different place once
                        stacks.append((round(age, 1), st))
            elif started is not None:
                self._write(self.beat - started, stacks)
                started = None

    def _write(self, secs, stacks):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(f"===== {time.strftime('%Y-%m-%d %H:%M:%S')} – the window hung {secs:.1f} s\n")
                for age, st in stacks[:12]:
                    f.write(f"--- after {age} s:\n{st}\n")
        except OSError:
            pass


def start():
    from .adbdownload import data_dir
    return StallWatch(Path(data_dir()) / "logs" / "Window stalls.txt")

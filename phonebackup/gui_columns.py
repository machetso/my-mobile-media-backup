"""Column widths of lists: the names first (user request 2026-12-26).

"If there is enough space on the screen I want to see the whole names in the columns. Adapt the
spaces automatically so that the name has more priority to be seen."

fit_columns(view, name_cols) keeps the columns of a QTreeWidget/QTreeView fitted whenever the
list or its contents change:

* there is room for everything: every column as wide as its content, the space left over goes
  to the first name column;
* there is not: the other columns give up their width first (down to a small minimum, their text
  is shortened with "…"), then the name columns – the less important one first.
"""

import weakref

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtWidgets import QHeaderView

MIN_OTHER = 56          # px a column without a name keeps at least
MIN_NAME = 120          # px a name column keeps at least


def plan_widths(want, avail, name_cols, min_other=MIN_OTHER, min_name=MIN_NAME):
    """Widths for columns that want `want` px each in `avail` px (no Qt – tested on its own)."""
    widths = list(want)
    if not widths:
        return widths
    total = sum(widths)
    if total <= avail:
        first = name_cols[0] if name_cols else len(widths) - 1
        widths[first] += avail - total
        return widths
    over = total - avail
    others = [c for c in range(len(widths)) if c not in name_cols]
    # 1. the other columns give up their width, the widest first
    for c in sorted(others, key=lambda c: -widths[c]):
        if over <= 0:
            break
        floor = min(want[c], min_other)
        cut = min(over, widths[c] - floor)
        widths[c] -= cut
        over -= cut
    # 2. the name columns – the least important first
    for c in reversed(list(name_cols)):
        if over <= 0:
            break
        floor = min(want[c], min_name)
        cut = min(over, widths[c] - floor)
        widths[c] -= cut
        over -= cut
    return widths


class _Fitter(QObject):
    def __init__(self, view, name_cols):
        super().__init__(view)
        self.view, self.name_cols, self._queued = view, tuple(name_cols), False
        h = view.header()
        h.setStretchLastSection(False)
        for c in range(h.count()):
            h.setSectionResizeMode(c, QHeaderView.Interactive)
        view.viewport().installEventFilter(self)
        # a plain function, not a slot of this object: while a list is being destroyed its model still
        # sends signals, and a slot of the half-gone fitter raised "Slot '_Fitter::' not found" – from
        # garbage collection, inside a bug report, which then waited for itself (2026-12-26)
        ref = weakref.ref(self)

        def poke(*_):
            f = ref()
            if f is not None:
                try:
                    f.queue()
                except RuntimeError:
                    pass
        self._poke = poke
        m = view.model()
        for sig in (m.rowsInserted, m.rowsRemoved, m.modelReset, m.layoutChanged, m.dataChanged):
            sig.connect(poke)
        if hasattr(view, "expanded"):
            view.expanded.connect(poke)
            view.collapsed.connect(poke)
        self.queue()

    def eventFilter(self, obj, ev):
        if ev.type() in (QEvent.Resize, QEvent.Show):
            self.queue()
        return False

    def queue(self, *_):
        if not self._queued:
            self._queued = True
            QTimer.singleShot(0, self.fit)

    def fit(self):
        self._queued = False
        try:
            view = self.view
            h = view.header()
            cols = [c for c in range(h.count()) if not h.isSectionHidden(c)]
        except RuntimeError:            # the list is gone already
            return
        if not cols:
            return
        want = [max(view.sizeHintForColumn(c), h.sectionSizeHint(c)) + 6 for c in cols]
        names = tuple(cols.index(c) for c in self.name_cols if c in cols)
        widths = plan_widths(want, max(view.viewport().width(), 1), names)
        for c, w in zip(cols, widths):
            if h.sectionSize(c) != w:
                h.resizeSection(c, w)


def fit_columns(view, name_cols=(0,)):
    """Keep the columns of `view` fitted – names first. Returns the fitter (kept by the view)."""
    old = getattr(view, "_column_fitter", None)
    if old is not None:
        old.name_cols = tuple(name_cols)
        old.queue()
        return old
    view._column_fitter = _Fitter(view, name_cols)
    return view._column_fitter

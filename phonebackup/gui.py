"""Graphical interface (PySide6 / Qt).

All long work (connecting, backup, export, restore) runs in ONE background worker
thread, so the window never freezes. Questions from the backend (e.g. "drive almost
full - continue?") are shown as dialogs in the main thread via ui.set_handler().
"""

import html
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QActionGroup, QColor, QDesktopServices, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (QProxyStyle, QScrollBar, QAbstractItemView, QFrame, QApplication, QBoxLayout, QButtonGroup, QCheckBox, QComboBox,
                               QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
                               QProgressBar, QPushButton, QRadioButton, QScrollArea, QSpinBox,
                               QSizePolicy, QSplitter, QStackedWidget, QStyle, QTabWidget, QTextBrowser, QTextEdit, QToolButton, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from . import APP_NAME, __version__, config, i18n, ui
from .gui_columns import fit_columns  # noqa: F401 - also used through gui
from .i18n import N_, tr, trp  # noqa: F401 - used throughout
from .keepawake import KeepAwake, windows_block_shutdown
from .backup_anim import BackupArrow, ScannerLine
from .backup import SourceSwitch, backup_parent_name, perform_backup
from .export import Catalog, folder_size, has_catalog, perform_export, perform_restore, remove_runs
from .export import unfinished as export_unfinished
from . import gfs
from . import gdrive, gdrive_gfs
from .copier import Cancelled
from . import setfolders
from .gui_layout import ask_layout
from .importer import (CAMERA, OTHER, perform_old_phone_import,  # noqa: F401 - used by gui_backups
                       perform_selection_import)
from .layout import same_volume
from .index import backup_totals, describe_totals
from .locations import (describe_unmounted, detect_drives, detect_unmounted, drive_label_of,
                        find_export_sets, free_space, is_backup_folder, shown_drive,
                        mount_device, mount_for_paths_status)
from .sources import AdbSource, adb_devices, connect_source, find_adb, find_mtp
from . import adbsetup, lastbackup, phoneid, wireless
from .companion import (APP_NAME as COMPANION_NAME, APP_VERSION_NAME as COMPANION_VERSION, AppGuard,
                        CompanionSource, apk_path, ble_scan, find_phone, install_question,
                        link_over_cable, pair_over_cable, paired_for, phones as paired_phones, _port_open)
from .gui_setup import ConnectionOverview, UsbDebugGuide
from .gui_backups import AppUpdateBox, BackupsTabMixin, FolderListEditor, KnownPhonesBox, PhoneAppMixin
from . import backuplist, completeness, connspeed, knownlist, migrate, phonelink, presence
from . import theme

PHONE_FOLDER_ROOTS = ["DCIM", "Pictures", "Movies", "Download",
                      "Android/media/com.whatsapp/WhatsApp/Media"]
CAMERA_FOLDER = "DCIM/Camera"       # Android's standard camera folder (almost every phone)


# folders that hold no photos or videos of the user (user 2026-12-24: only picture and video
# folders – no WhatsApp "WallPaper", "WhatsApp Backup Excluded Stickers", voice notes, documents …);
# a part of the folder's own name, lower case
NOT_MEDIA_FOLDER = ("sticker", "wallpaper", "backup", "database", "voice", "audio", "document",
                    "profile photo", "ringtone", "notification", "alarm", "podcast", "music",
                    "audiobook", "thumbnail", "cache")


def media_folder_name(rel):
    """False for a folder whose name says it holds no photos/videos (stickers, wallpapers …)."""
    name = PurePosixPath(rel).name.lower()
    return not any(w in name for w in NOT_MEDIA_FOLDER)


def _media_dirs(src, root):
    """USB debugging: the folders below `root` that hold photos or videos (one read-only listing
    of the files, the same as the backup uses); None = not known (other connections – too slow
    over file transfer; the phone app lists only photos and videos anyway)."""
    if not isinstance(src, AdbSource):
        return None
    from .media import PHOTO_EXT, RAW_EXT, VIDEO_EXT
    exts = PHOTO_EXT | RAW_EXT | VIDEO_EXT
    files, _missing = src.list_files([root])
    return {str(PurePosixPath(f.rel).parent) for f in files
            if PurePosixPath(f.rel).suffix.lower() in exts}


class PhoneFolders(list):
    """The folders to offer; .existing = every folder read from the phone, also those left out
    because they hold no photos or videos (a chosen folder is never "not on this phone");
    .dcim_subs = the sub-folders of DCIM among them; .messengers = messenger folders on the phone."""
    existing = ()
    dcim_subs = ()
    messengers = ()


def phone_folders(src, roots=None, messengers=True):
    """Folders of the connected phone to choose from: the main folders themselves (Download,
    Pictures, … – user 2026-11-22: they could not be chosen) and the folders inside them – only
    folders with photos or videos (user 2026-12-24). roots: only these main folders (default: all
    of PHONE_FOLDER_ROOTS)."""
    out, existing = [], []
    for root in roots or PHONE_FOLDER_ROOTS:
        try:
            if src.folder_exists(root):
                out.append(root)
                existing.append(root)
        except Exception:  # noqa: BLE001 - the sub-folders are listed anyway
            pass
        subs = src.list_subfolders(root)
        if root == "DCIM" and CAMERA_FOLDER in subs:      # folders inside the camera folder (2026-12-24)
            try:
                subs = subs + src.list_subfolders(CAMERA_FOLDER)
            except Exception:  # noqa: BLE001
                pass
        existing += subs
        out += [f for f in subs if media_folder_name(f)]
        try:
            media = _media_dirs(src, root)
        except Exception:  # noqa: BLE001 - only a filter: then by name only
            media = None
        if media is not None:     # only folders with at least one photo or video in them or below
            out = [f for f in out if not (f == root or f.startswith(root + "/"))
                   or any(d == f or d.startswith(f + "/") for d in media)]
    from .layout import in_dcim_subfolder
    res = PhoneFolders(out)
    res.existing = existing
    res.dcim_subs = [f for f in out if in_dcim_subfolder(f + "/x")]
    if messengers:
        from . import messengers as _m
        res.messengers = _m.found_on(src)
        res.existing = existing + [f for f in res.messengers if f not in existing]
    return res

GREEN, ORANGE, RED, GRAY = "#1f8a4c", "#c76a00", "#c62828", "#808080"


# short names of the connection in use, for the status headline
# the headline only says the way (user 2026-11-23: "Wi-Fi" – the protocol is the line below)
CONN_SHORT = {"adb_app": N_("USB cable"), "adb_manual": N_("USB cable"), "wifi_adb": N_("Wi-Fi"),
              "app_wifi": N_("Wi-Fi"), "mtp": N_("USB cable")}


class _CompactTree(QTreeWidget):
    """A list that asks for little height: it still grows into free space, but a full-screen page
    no longer needs a scroll bar just for its preferred height (user 2026-12-24, Windows)."""
    def sizeHint(self):
        s = super().sizeHint()
        s.setHeight(min(s.height(), 96))
        return s


class _CompactList(QListWidget):
    def sizeHint(self):
        s = super().sizeHint()
        s.setHeight(min(s.height(), 80))
        return s


class _BusyFilter(QObject):
    """While a job runs: no clicks or key presses reach the pages, but scrolling does (wheel,
    scroll bars). Windows opened by the job are not inside the pages and work as usual."""
    def __init__(self, pages):
        super().__init__(pages)
        from PySide6.QtCore import QEvent
        self.pages = pages
        self.blocked = {QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.MouseButtonDblClick,
                        QEvent.KeyPress, QEvent.KeyRelease, QEvent.ContextMenu, QEvent.Drop}

    def eventFilter(self, obj, ev):
        try:
            if ev.type() not in self.blocked or not isinstance(obj, QWidget):
                return False
            if obj is not self.pages and not self.pages.isAncestorOf(obj):
                return False
        except RuntimeError:                    # the window is being closed
            return False
        w = obj
        while w is not None and w is not self.pages:
            if isinstance(w, QScrollBar):
                return False                    # dragging / clicking a scroll bar
            w = w.parentWidget()
        return True                             # keys too: arrows would change a list's selection


class WrapCheck(QWidget):
    """A check box whose text wraps (long texts in German, French … must not make the window
    wider). Behaves like a QCheckBox for the calls the window uses; clicking the text toggles."""

    def __init__(self, text):
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.box = QCheckBox()
        self.label = QLabel(text)
        self.label.setWordWrap(True)
        self.label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.label.setContentsMargins(0, 1, 0, 0)
        self.label.mousePressEvent = lambda _e: self.box.isEnabled() and self.box.toggle()
        lay.setAlignment(Qt.AlignTop)
        lay.addWidget(self.box, 0, Qt.AlignTop)
        lay.addWidget(self.label, 1)
        self.toggled = self.box.toggled

    def isChecked(self):
        return self.box.isChecked()

    def setChecked(self, on):
        self.box.setChecked(on)

    def blockSignals(self, on):
        return self.box.blockSignals(on)

    def setToolTip(self, tip):
        super().setToolTip(tip)
        self.box.setToolTip(tip)
        self.label.setToolTip(tip)


class StatusBanner(QFrame):
    """The connection status, clearly visible (user request 2026-11-06): a coloured stripe, a big
    headline (state · phone · connection) and the details below in normal size."""

    SYMBOL = {GREEN: "●", ORANGE: "▲", RED: "✕", GRAY: "○"}

    def __init__(self):
        super().__init__()
        self.setObjectName("statusBanner")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(3)
        self.head = QLabel()
        self.head.setWordWrap(True)
        self.head.setTextFormat(Qt.RichText)
        self.detail = QLabel()
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.RichText)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.hint = QLabel()             # "a faster connection is possible" (background check)
        self.hint.setWordWrap(True)
        self.hint.setTextFormat(Qt.RichText)
        self.hint.hide()
        top = QHBoxLayout()              # headline + an action button inside the coloured box
        top.addWidget(self.head, 1)
        self.action_box = QHBoxLayout()
        top.addLayout(self.action_box)
        lay.addLayout(top)
        lay.addWidget(self.detail)
        lay.addWidget(self.hint)

    # whole banner coloured by how well the phone is connected (user request 2026-11-10):
    # red = none and none possible, yellow = possible but not yet, dark green = slow, light green = fast
    LEVELS = {"none": ("#d32f2f", "#ffffff", "✕"), "possible": ("#f6d44a", "#2b2200", "▲"),
              "slow": ("#1b5e20", "#ffffff", "●"), "fast": ("#a8e6a1", "#0d3b17", "●")}

    def show_level(self, level, headline, detail):
        bg, fg, sym = self.LEVELS[level]
        self.level = level
        self.setStyleSheet(f"#statusBanner{{border-radius:6px;background:{bg}}}"
                           f"#statusBanner QLabel{{color:{fg};background:transparent}}")
        self.head.setText(f"<span style='font-size:18px;font-weight:700'>{sym}&nbsp; {html.escape(headline)}</span>")
        self.detail.setText(html.escape(detail).replace("\n", "<br>"))
        self.detail.setVisible(bool(detail))

    def add_action(self, button):
        self.action_box.addWidget(button, 0, Qt.AlignTop)

    def set_hint(self, text):
        self.hint.setText(f"<b>{html.escape(text)}</b>" if text else "")
        self.hint.setVisible(bool(text))

    def show_status(self, headline, detail, color):
        r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
        self.setStyleSheet(f"#statusBanner{{border-left:6px solid {color};border-radius:6px;"
                           f"background:rgba({r},{g},{b},0.12)}}")
        self.head.setText(f"<span style='color:{color};font-size:18px;font-weight:700'>"
                          f"{self.SYMBOL.get(color, '●')}&nbsp; {html.escape(headline)}</span>")
        self.detail.setText(html.escape(detail))
        self.detail.setVisible(bool(detail))


DESKTOP_ID = "my-smartphone-media-backup"   # matches the .desktop file / icon name on Linux


def app_icon():
    """The app icon from assets/ (next to the code, or inside the PyInstaller program)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    for name in ("icon.ico", "icon.png") if sys.platform.startswith("win") else ("icon.png",):
        p = base / "assets" / name
        if p.is_file():
            return QIcon(str(p))
    return QIcon()


def _com_init():
    """Windows MTP fallback uses COM - initialise it in the worker thread."""
    if sys.platform.startswith("win"):
        try:
            import pythoncom  # type: ignore
            pythoncom.CoInitialize()
        except ImportError:
            pass


# =========================================================================== bridge

class Request:
    def __init__(self, kind, args):
        self.kind, self.args = kind, args
        self.event = threading.Event()
        self.result = None


class Bridge(QObject):
    log = Signal(str, str)
    progress = Signal(dict)
    status = Signal(str)              # what a long job is doing right now (ui.status, 2026-11-23)
    scanned = Signal(object, object)  # the background drive scan is done (drivescan, 2026-11-23)
    bg_done = Signal(object, object, object)   # run_background: (on_done, result, error)
    mounted = Signal(object)          # backup drives mounted by themselves: [(ok, message)] (2026-11-23)
    request = Signal(object)
    done = Signal(object, object, object, bool)
    adb_state = Signal(object)
    companion_found = Signal(object)
    companion_lost = Signal()
    ble_seen = Signal(object)
    conn_probe = Signal(object)       # background check: which connections are possible (connspeed)
    conn_step = Signal(str)           # what the program is doing while it connects (user 2026-11-17)
    backup_conn = Signal(object)      # running backup: its connection now (None = lost, waiting)
    phone_wants = Signal()            # "Back up now" was tapped on the connected phone (2026-11-20)
    hello = Signal(object)            # a paired phone checked in (hello.Hello, battery-saving 2026-11-23)
    list_changed = Signal(str, str)   # the phone's real file list differs from the saved one: (key, text)
    phone_modes = Signal(object, object)   # the connected phone app's settings read again: (src, info) (2026-12-24)
    dcim_subs = Signal(object, object)     # sub-folders of DCIM found on the connected phone: (src, [folders])
    pair_code = Signal(str)           # cable pairing: the code to compare ("" = pairing over, 2026-12-14)


class GuiHandler:
    """Receives ui.* calls from the worker thread and forwards them to the window."""

    def __init__(self, window):
        self.w = window

    def log(self, level, text):
        self.w.bridge.log.emit(level, str(text))

    def progress(self, d):
        self.w.bridge.progress.emit(d)

    def status(self, text):
        self.w.bridge.status.emit(text)

    def _ask(self, kind, *args):
        if threading.current_thread() is threading.main_thread():
            return self.w.answer(kind, args)
        req = Request(kind, args)
        self.w.bridge.request.emit(req)
        req.event.wait()
        return req.result

    def ask(self, prompt, default=None):
        return self._ask("text", prompt, default)

    def ask_yes_no(self, prompt, default=True):
        return self._ask("yesno", prompt, default)

    def ask_install(self, title, text, details, never_key=None):
        return self._ask("install", title, text, details, never_key)

    def choose(self, prompt, options, default=1):
        return self._ask("choose", prompt, options, default)

    def ask_directory(self, prompt):
        return self._ask("dir", prompt)


# =========================================================================== widgets

GDRIVE = "gdrive:"                 # the Google Drive entry in a location list (second storage only)
CLOUD_SERVICES = [("gdrive", "Google Drive")]      # more cloud storage in later versions


class _OnlyWithText(QLabel):
    """The progress text: hidden while there is nothing to say (no empty field on the start page)."""

    def setText(self, text):
        super().setText(text)
        self.setVisible(bool(text))


class _OnlyWhenUsable(QPushButton):
    """Cancel / Open report / Open backup folder: shown only when they can be used
    (user request 2026-11-19: greyed-out buttons at the bottom are not needed)."""

    def setEnabled(self, on):
        super().setEnabled(on)
        self.setVisible(bool(on))


def is_cloud(p):
    return p == GDRIVE


class LocationList(QWidget):
    """List of saved folders on drives. multi=True: tick several; False: select one.
    cloud=True: also "Add to cloud storage" (Google Drive), shown as its own entry."""
    changed = Signal()
    cloud_requested = Signal(str)

    def __init__(self, cfg, key, sel_key, multi, default_folder, hint, cloud=False, plans_column=False,
                 max_selected=None):
        super().__init__()
        self.max_selected = max_selected      # safety copy: one or two targets at once (2026-12-14)
        self.cloud = cloud
        self.plans_column = plans_column      # backup drives: "Backup plan" per drive
        self.cloud_info = {}           # GDRIVE -> {"email", "free"} filled by the main window
        self.cfg, self.key, self.sel_key = cfg, key, sel_key
        self.multi, self.default_folder = multi, default_folder
        self.cfg.setdefault(sel_key, list(cfg.get(key, [])) if multi else cfg.get(key, [])[:1])
        if max_selected and len(self.cfg[sel_key]) > max_selected:
            self.cfg[sel_key] = self.cfg[sel_key][:max_selected]
        self._updating = False
        self.only = None            # show_only(): just these paths (one phone's drives), None = all
        self.added = []             # added while the filter is on: stay visible
        self.check = None           # callable(path, others) -> why it is refused ("" = fine), 2026-11-23

        self.tree = _CompactTree()
        # backup drives: short name + plan first, the full folder last (long paths scroll sideways)
        if plans_column:
            self.col_status, self.col_free, self.col_plan, self.col_path = 2, 3, 1, 4
            self.tree.setHeaderLabels([tr("Drive"), tr("Backup plan"), tr("Status"), tr("Free space"), tr("Folder")])
        else:
            self.col_status, self.col_free, self.col_plan, self.col_path = 1, 2, None, None
            self.tree.setHeaderLabels([tr("Folder"), tr("Status"), tr("Free space")])
        self.tree.setRootIsDecorated(False)
        self.tree.setMinimumHeight(84)
        # long folder names: the column is as wide as the name and the list scrolls sideways;
        # status and free space only as wide as needed (user request 2026-11-04)
        h = self.tree.header()
        h.setStretchLastSection(False)
        for col in range(self.tree.columnCount()):
            h.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.tree.setTextElideMode(Qt.ElideNone)
        self.tree.setMinimumWidth(150)       # the page must not grow with long names
        if multi:
            self.tree.itemChanged.connect(self._check_changed)
        else:
            self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
            self.tree.itemSelectionChanged.connect(self._selection_changed)

        self.btn_drive = QPushButton(tr("Add drive…"))
        self.drive_menu = QMenu(self.btn_drive)
        self.drive_menu.aboutToShow.connect(self._fill_drive_menu)
        self.btn_drive.setMenu(self.drive_menu)
        btn_folder = QPushButton(tr("Add folder…"))
        btn_folder.clicked.connect(self._add_folder)
        btn_remove = QPushButton(tr("Remove from list"))
        btn_remove.clicked.connect(self._remove)

        buttons = QHBoxLayout()
        buttons.addWidget(self.btn_drive)
        buttons.addWidget(btn_folder)
        if cloud:
            self.btn_cloud = QPushButton(tr("Add to cloud storage"))
            cmenu = QMenu(self.btn_cloud)
            for key_, name in CLOUD_SERVICES:
                cmenu.addAction(name, lambda k=key_: self.cloud_requested.emit(k))
            self.btn_cloud.setMenu(cmenu)
            self.btn_cloud.setToolTip(tr("Mirror the backup to a cloud storage (Google Drive for now – "
                                         "more services in later versions)."))
            buttons.addWidget(self.btn_cloud)
        buttons.addWidget(btn_remove)
        buttons.addStretch()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        if hint:
            lab = QLabel(hint)
            lab.setWordWrap(True)
            lab.setStyleSheet(f"color:{GRAY}")
            lay.addWidget(lab)
        lay.addWidget(self.tree)
        lay.addLayout(buttons)
        self.rebuild()

    # ---- data
    def paths(self):
        if self.only is not None:
            return list(self.only)
        return list(self.cfg.get(self.key, []))

    def show_only(self, paths):
        """Show (and tick) only these paths plus the ones added since reset_added() - e.g. the
        drives used before with the connected phone. Unchanged list: the ticks stay as they are."""
        want = list(paths) + [p for p in self.added if p not in paths]
        if want == self.only:
            return
        known = list(self.cfg.get(self.key, []))
        known += [p for p in want if p not in known]
        self.cfg[self.key] = known
        self.only = want
        self.cfg[self.sel_key] = list(want)
        config.save(self.cfg)
        self.rebuild()
        self.changed.emit()

    def reset_added(self):
        self.added = []

    def selected_paths(self):
        return [p for p in self.cfg.get(self.sel_key, []) if p in self.paths()]

    def selected_available(self):
        return [p for p in self.selected_paths()
                if (gdrive.signed_in_email() if is_cloud(p) else os.path.isdir(p))]

    def add_cloud(self, entry):
        self._add(entry)

    # ---- view
    def rebuild(self):
        self._updating = True
        self.tree.clear()
        sel = set(self.selected_paths())
        for p in self.paths():
            if self.plans_column:
                parts = Path(p).parts
                short = "/".join(parts[-2:]) if len(parts) > 1 else p
                it = QTreeWidgetItem([short, "", "", "", p])
            else:
                it = QTreeWidgetItem(["Google Drive" if is_cloud(p) else p, "", ""])
            it.setData(0, Qt.UserRole, p)
            it.setToolTip(0, f"My Drive/{gdrive.ROOT_NAME}" if is_cloud(p) else p)
            if self.multi:
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                it.setCheckState(0, Qt.Checked if p in sel else Qt.Unchecked)
            self.tree.addTopLevelItem(it)
            if not self.multi and p in sel:
                it.setSelected(True)
            if self.plans_column:
                self.tree.setItemWidget(it, self.col_plan, self._plan_combo(p))
        self._updating = False
        self.update_status()

    def _plan_combo(self, base):
        from . import plans
        cb = QComboBox()
        for key_ in (plans.SIMPLE, plans.GFS):
            cb.addItem(tr(plans.NAMES[key_]), key_)
            cb.setItemData(cb.count() - 1, tr(plans.DESCRIPTION[key_]), Qt.ToolTipRole)
        cb.setCurrentIndex(max(cb.findData(plans.plan_of(self.cfg, base)), 0))
        cb.setToolTip(tr("Simple: one folder that grows.\nGrandfather-Father-Son: dated full (every 3 months), "
                         "differential (monthly) and incremental backups – older states can be restored."))
        cb.currentIndexChanged.connect(lambda _i, b=base, c=cb: self._plan_changed(b, c))
        return cb

    def _plan_changed(self, base, cb):
        from . import plans
        plan = cb.currentData()
        # phones that already have a backup with the other plan on this drive keep it
        clash = []
        if os.path.isdir(base):
            for e in sorted(os.scandir(base), key=lambda e: e.name):
                have = plans.folder_plan(e.path) if e.is_dir() else None
                if have and have != plan:
                    clash.append(e.name)
        if clash:
            r = QMessageBox.question(
                self, tr("Backup plan"),
                tr("On %s these phones already have a %s backup:", base,
                   tr(plans.NAMES[plans.SIMPLE if plan == plans.GFS else plans.GFS]).lower())
                + "\n\n" + "\n".join(clash) + "\n\n" +
                tr("Their folders keep their plan (nothing is converted or deleted). The plan "
                   "“%s” is used for phones that are new on this drive.", tr(plans.NAMES[plan])) + "\n\n" +
                tr("Tip: for a Grandfather-Father-Son backup of the same phone add another folder on the "
                   "drive (e.g. “PhoneBackups-GFS”).") + "\n\n" + tr("Change the plan anyway?"))
            if r != QMessageBox.Yes:
                cb.blockSignals(True)
                cb.setCurrentIndex(cb.findData(plans.plan_of(self.cfg, base)))
                cb.blockSignals(False)
                return
        plans.set_plan(self.cfg, base, plan)
        config.save(self.cfg)
        self.changed.emit()

    def update_status(self):
        self._updating = True       # setText/setForeground also fire itemChanged
        unmounted_labels = None
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            p = it.data(0, Qt.UserRole)
            if is_cloud(p):
                email = gdrive.signed_in_email()
                info = self.cloud_info.get(p) or {}
                it.setText(0, f"Google Drive ({email})" if email else "Google Drive")
                if email and info.get("offline"):
                    it.setText(1, tr("signed in – no internet right now (not needed for backups)"))
                    it.setForeground(1, QColor(GRAY))
                else:
                    it.setText(1, tr("signed in") if email else tr("not signed in – click “Add to cloud storage”"))
                    it.setForeground(1, QColor(GREEN if email else ORANGE))
                free = info.get("free") if email and info.get("email") == email else None
                it.setText(2, ui.human_size(free) if free is not None else
                           (tr("no limit") if email and info.get("email") == email else "–"))
                continue
            avail = os.path.isdir(p)
            free = free_space(p) if avail else None
            status, color = (tr("connected"), GREEN) if avail else (tr("not connected"), GRAY)
            if not avail:
                if unmounted_labels is None:
                    unmounted_labels = {d["label"] for d in detect_unmounted()}
                if drive_label_of(p) in unmounted_labels:
                    status, color = tr("attached, not mounted (mounted automatically at start)"), ORANGE
            it.setText(self.col_status, status)
            it.setForeground(self.col_status, QColor(color))
            for col in (0, self.col_path):
                if col is not None:
                    it.setForeground(col, QColor(self.palette().text().color() if avail else QColor(GRAY)))
            it.setText(self.col_free, ui.human_size(free) if free is not None else "–")
        self._updating = False

    # ---- events
    def _store_selection(self, sel):
        self.cfg[self.sel_key] = sel
        config.save(self.cfg)
        self.changed.emit()

    def _check_changed(self, item, _col):
        if self._updating:
            return
        sel = []
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            if it.checkState(0) == Qt.Checked:
                sel.append(it.data(0, Qt.UserRole))
        if self.max_selected and len(sel) > self.max_selected:
            self._updating = True
            item.setCheckState(0, Qt.Unchecked)
            self._updating = False
            QMessageBox.information(self, tr("Safety copy"), tr(
                "A safety copy goes to at most two places at once. Untick one of the others first."))
            return
        if item is not None and item.checkState(0) == Qt.Checked:
            self.tree.setCurrentItem(item)     # its type and its safety copies are shown
        self._store_selection(sel)

    def current_path(self):
        """The row clicked last (its details are shown) – or the first ticked one."""
        it = self.tree.currentItem()
        if it is not None and it.data(0, Qt.UserRole) in self.paths():
            return it.data(0, Qt.UserRole)
        sel = self.selected_paths()
        return sel[0] if sel else None

    def _selection_changed(self):
        if self._updating:
            return
        sel = [it.data(0, Qt.UserRole) for it in self.tree.selectedItems()][:1]
        self._store_selection(sel)

    def _fill_drive_menu(self):
        self.drive_menu.clear()
        drives = detect_drives()
        unmounted = detect_unmounted()
        if not drives and not unmounted:
            a = self.drive_menu.addAction(tr("No external drive found – plug one in"))
            a.setEnabled(False)
        for p, free in drives:
            a = self.drive_menu.addAction(tr("%s    (%s free)", shown_drive(p), ui.human_size(free)))
            a.triggered.connect(lambda _checked=False, p=p: self._add_on_drive(p))
        if unmounted:
            self.drive_menu.addSection(tr("Attached but not mounted – click to mount"))
            for d in unmounted:
                a = self.drive_menu.addAction(describe_unmounted(d))
                a.triggered.connect(lambda _checked=False, d=d: self._mount_and_add(d))
        if self.only is not None:          # one phone's list: the other connected backup folders
            used = [p for p in self.cfg.get(self.key, [])
                    if p not in self.only and not is_cloud(p) and os.path.isdir(p)]
            if used:
                self.drive_menu.addSection(tr("Backup folders used before"))
                for p in used:
                    a = self.drive_menu.addAction(p)
                    a.triggered.connect(lambda _checked=False, p=p: self._add(p))

    def _mount_and_add(self, d):
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            mountpoint, err = mount_device(d["device"])
        finally:
            QApplication.restoreOverrideCursor()
        name = d["label"] or d["device"]
        if not mountpoint:
            QMessageBox.critical(self, tr("Mount failed"), tr("The drive “%s” could not be mounted:", name) + f"\n\n{err}")
            return
        ui.ok(tr("Drive “%s” mounted at %s", name, mountpoint))
        if not os.access(mountpoint, os.W_OK):
            QMessageBox.warning(
                self, tr("Drive is read-only"),
                tr("“%s” was mounted READ-ONLY, so no backup can be written to it.\n\n"
                   "For NTFS drives this usually means Windows did not shut the drive down cleanly "
                   "(Fast Startup / hibernation). Connect it to Windows, run “chkdsk /f”, and use "
                   "“Safely remove” – or switch off Fast Startup in Windows.", name))
            return
        self._add_on_drive(mountpoint)

    def _add_on_drive(self, drive):
        """"Add drive…": the standard folder on the drive at once, no name to type (user 2026-12-24)."""
        self._add(os.path.join(drive, self.default_folder))

    def _add_folder(self):
        """"Add folder…": choose a place, then the standard folder in it – or the chosen folder
        itself (user 2026-12-24)."""
        drives = detect_drives()
        start = drives[0][0] if drives else str(Path.home())
        p = QFileDialog.getExistingDirectory(self, tr("Choose a folder"), start)
        if not p:
            return
        if Path(p).name.casefold() == self.default_folder.casefold():
            self._add(p)
            return
        box = QMessageBox(QMessageBox.Question, tr("Add folder"), tr(
            "Create the standard backup folder “%s” in “%s”, or use the chosen folder itself?",
            self.default_folder, p), parent=self)
        std = box.addButton(tr("Create “%s” in it", self.default_folder), QMessageBox.AcceptRole)
        own = box.addButton(tr("Use the chosen folder"), QMessageBox.ActionRole)
        box.setEscapeButton(box.addButton(QMessageBox.Cancel))
        box.setDefaultButton(std)
        box.exec()
        if box.clickedButton() is std:
            self._add(os.path.join(p, self.default_folder))
        elif box.clickedButton() is own:
            self._add(p)

    def _add(self, path):
        if not is_cloud(path) and self.check is not None:
            why = self.check(path, [p for p in self.paths() if p != path])
            if why:                  # refused BEFORE anything is created (user decision 2026-11-23)
                QMessageBox.warning(self, tr("Not possible as a backup destination"), why)
                return
        if not is_cloud(path):
            try:
                Path(path).mkdir(parents=True, exist_ok=True)
            except OSError as e:
                QMessageBox.critical(self, tr("Add folder"), tr("Cannot create the folder:") + f"\n{path}\n\n{e}")
                return
            path = str(Path(path).resolve())
        lst = list(self.cfg.get(self.key, []))
        if path not in lst:
            lst.append(path)
        self.cfg[self.key] = lst
        if self.only is not None and path not in self.only:
            self.only.append(path)
            self.added.append(path)
        sel = self.selected_paths()
        if self.multi:
            if path not in sel:
                sel.append(path)
        else:
            sel = [path]
        self.cfg[self.sel_key] = sel
        config.save(self.cfg)
        self.rebuild()
        self.changed.emit()

    def _remove(self):
        it = self.tree.currentItem()
        if it is None:
            QMessageBox.information(self, tr("Remove from list"), tr("Click a folder in the list first."))
            return
        p = it.data(0, Qt.UserRole)
        if is_cloud(p):
            box = QMessageBox(QMessageBox.Question, tr("Remove from list"),
                              tr("Remove Google Drive from the list?\n\nThe files on Google Drive are NOT "
                                 "deleted."), parent=self)
            rm_only = box.addButton(tr("Remove"), QMessageBox.AcceptRole)
            rm_out = box.addButton(tr("Remove and sign out"), QMessageBox.AcceptRole)
            box.addButton(QMessageBox.Cancel)
            box.exec()
            if box.clickedButton() not in (rm_only, rm_out):
                return
            if box.clickedButton() is rm_out:
                gdrive.sign_out()
                ui.info(tr("Signed out of Google Drive."))
        elif QMessageBox.question(self, tr("Remove from list"),
                                  tr("Remove this folder from the list?\n\n%s\n\n"
                                     "The files on the drive are NOT deleted.", p)) != QMessageBox.Yes:
            return
        self.cfg[self.key] = [x for x in self.cfg.get(self.key, []) if x != p]
        if self.only is not None:
            self.only = [x for x in self.only if x != p]
            self.added = [x for x in self.added if x != p]
        self.cfg[self.sel_key] = [x for x in self.cfg.get(self.sel_key, []) if x != p]
        config.save(self.cfg)
        self.rebuild()
        self.changed.emit()


def _split_by_phone(folders, on_phone, roots=None):
    """(folders that exist on the phone, folders that do not). A folder below a folder of the
    phone (typed by hand, e.g. DCIM/Camera/Trip) counts as existing. roots: only these main
    folders were read from the phone – folders outside them are not judged (kept)."""
    have = set(on_phone)
    keep, drop = [], []
    for f in folders:
        outside = roots is not None and not any(f == r or f.startswith(r + "/") for r in roots)
        ok = outside or f in have or any(f.startswith(h + "/") for h in have)
        (keep if ok else drop).append(f)
    return keep, drop


class FolderDialog(QDialog):
    """Tick the phone folders to back up, or type a folder path. Opens at once; the phone's folders
    come later through `loaded` (user 2026-12-20: the window appeared only after ~2 minutes)."""

    loaded = Signal(object, object)          # (folders read from the phone, error text or None)

    def __init__(self, parent, candidates, current, connected, loading=False, note=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Folders on the phone"))
        self.resize(560, 480)
        lay = QVBoxLayout(self)
        info = (tr("Tick the folders to back up. Paths are inside the phone's internal storage.")
                if connected else
                tr("The phone is not connected, so its folders cannot be listed. "
                   "You can still type a folder path, e.g. Pictures/Screenshots."))
        lab = QLabel(info)
        lab.setWordWrap(True)
        lay.addWidget(lab)
        if note:
            n = QLabel(note)
            n.setWordWrap(True)
            n.setStyleSheet(f"color:{GRAY}")
            lay.addWidget(n)
        self.status = QLabel(tr("Reading the folders on the phone …"))
        self.status.setStyleSheet(f"color:{ORANGE}")
        self.status.setVisible(loading)
        lay.addWidget(self.status)
        self.on_loaded = None                 # caller's hook: on_loaded(dialog, folders)
        self.loaded.connect(self._loaded)
        self.list = QListWidget()
        for c in sorted(set(candidates) | set(current)):
            self._add_item(c, c in current)
        # a ticked folder (e.g. DCIM) takes its sub-folders along: they are ticked too (user 2026-12-24)
        self.list.itemChanged.connect(self._ticked)
        lay.addWidget(self.list)
        # messenger pictures and videos with one tick (user request 2026-12-24)
        self._messengers = []
        self.messenger_check = WrapCheck(tr("Also back up the pictures and videos of messengers "
                                            "(WhatsApp, Signal, Threema, Telegram, Facebook Messenger)"))
        self.messenger_check.setToolTip(tr("Only pictures and videos – no voice messages, documents, "
                                           "stickers or backups. Signal, Threema, Telegram and Messenger: "
                                           "only what was saved to the gallery."))
        self.messenger_check.box.setEnabled(False)
        self.messenger_check.toggled.connect(self._messengers_toggled)
        lay.addWidget(self.messenger_check)
        sel = QHBoxLayout()
        for text, on in ((tr("Select all"), True), (tr("Select none"), False)):
            b = QPushButton(text)
            b.clicked.connect(lambda _c=False, on=on: self._tick_all(on))
            sel.addWidget(b)
        sel.addStretch()
        lay.addLayout(sel)
        row = QHBoxLayout()
        self.edit = QLineEdit()
        self.edit.setPlaceholderText(tr("Other folder, e.g. Pictures/Screenshots"))
        add = QPushButton(tr("Add"))
        add.clicked.connect(self._add_typed)
        self.edit.returnPressed.connect(self._add_typed)
        row.addWidget(self.edit)
        row.addWidget(add)
        lay.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _loaded(self, candidates, error):
        if error:
            self.status.setText(tr("The phone's folders could not be read: %s", error))
            self.status.setStyleSheet(f"color:{RED}")
            return
        self.status.hide()
        have = {self.list.item(i).text() for i in range(self.list.count())}
        ticked = [f.strip("/") + "/" for f in self.folders()]
        self.list.blockSignals(True)
        for c in candidates or []:
            if c not in have:
                self._add_item(c, any(c.startswith(t) for t in ticked))
        self.list.blockSignals(False)
        self._messengers = list(getattr(candidates, "messengers", ()) or ())
        chosen = set(self.folders())
        self.messenger_check.blockSignals(True)
        self.messenger_check.setChecked(bool(self._messengers) and set(self._messengers) <= chosen)
        self.messenger_check.blockSignals(False)
        self.messenger_check.box.setEnabled(bool(self._messengers))
        if not self._messengers:
            self.messenger_check.label.setText(self.messenger_check.label.text().split("\n")[0] + "\n"
                                               + tr("(no messenger folders found on this phone)"))
        self.list.sortItems()
        if self.on_loaded:
            self.on_loaded(self, candidates if candidates is not None else [])

    def _ticked(self, item):
        parent = item.text().strip("/") + "/"
        state = item.checkState()
        self.list.blockSignals(True)
        try:
            for i in range(self.list.count()):
                it = self.list.item(i)
                if it.text().startswith(parent):
                    it.setCheckState(state)
        finally:
            self.list.blockSignals(False)

    def _messengers_toggled(self, on):
        have = {self.list.item(i).text(): self.list.item(i) for i in range(self.list.count())}
        for f in self._messengers:
            it = have.get(f)
            if it is None and on:
                self._add_item(f, True)
            elif it is not None:
                it.setCheckState(Qt.Checked if on else Qt.Unchecked)
        self.list.sortItems()

    def remove(self, folders):
        drop = set(folders)
        for i in reversed(range(self.list.count())):
            if self.list.item(i).text() in drop:
                self.list.takeItem(i)

    def _add_item(self, text, checked):
        it = QListWidgetItem(text)
        it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
        it.setCheckState(Qt.Checked if checked else Qt.Unchecked)
        self.list.addItem(it)

    def _tick_all(self, on):
        for i in range(self.list.count()):
            self.list.item(i).setCheckState(Qt.Checked if on else Qt.Unchecked)

    def _add_typed(self):
        p = self.edit.text().strip().strip("/").strip("\\")
        if p.startswith("sdcard/"):
            p = p[len("sdcard/"):]
        if p:
            self._add_item(p, True)
            self.edit.clear()

    def folders(self):
        return [self.list.item(i).text() for i in range(self.list.count())
                if self.list.item(i).checkState() == Qt.Checked]


class InstallAskDialog(QDialog):
    """Asks before anything is installed on the phone. Own dialog instead of QMessageBox: its
    buttons stand in one row, and the long texts (German …) overlapped in the narrow window on
    Windows (user 2026-12-20). Here every button has its own line, as wide as the window."""

    def __init__(self, parent, title, text, details, choices, default):
        """choices: [(key, label)] from top to bottom; default: the key Enter / Esc choose."""
        super().__init__(parent)
        self.setWindowTitle(title)
        self.choice = default
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        icon = QLabel()
        icon.setPixmap(self.style().standardIcon(QStyle.SP_MessageBoxWarning).pixmap(40, 40))
        top.addWidget(icon, 0, Qt.AlignTop)
        texts = QVBoxLayout()
        for t in (text, details):
            lab = QLabel(t)
            lab.setTextFormat(Qt.RichText)
            lab.setWordWrap(True)
            lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
            texts.addWidget(lab)
        top.addLayout(texts, 1)
        body = QWidget()
        body.setLayout(top)
        area = QScrollArea()                  # long details on small screens: scroll, not cut off
        area.setWidgetResizable(True)
        area.setFrameShape(QScrollArea.NoFrame)
        area.setWidget(body)
        lay.addWidget(area, 1)
        for key, label in choices:
            b = QPushButton(label)
            b.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            b.setAutoDefault(key == default)
            b.setDefault(key == default)
            b.clicked.connect(lambda _c=False, k=key: self._pick(k))
            lay.addWidget(b)
        self.default = default
        self.resize(620, 640)

    def _pick(self, key):
        self.choice = key
        self.accept()

    def reject(self):                         # Esc / window close = the safe default
        self.choice = self.default
        super().reject()


class ImportSelectionDialog(QDialog):
    """Tick the folders of an old phone / old backup to import and choose how each is sorted."""

    # user request 2026-11-09: a folder is either sorted like a phone backup or kept 1:1
    KINDS = [(CAMERA, N_("Sort into year/month folders")), (OTHER, N_("Keep folder as it is"))]

    def __init__(self, parent, scans, choices):
        """scans: {root: [FolderInfo]}, choices: {root: {rel: kind}} (the current selection)."""
        super().__init__(parent)
        self.setWindowTitle(tr("Choose folders to import"))
        self.resize(980, 600)
        self.scans = scans
        lay = QVBoxLayout(self)
        lab = QLabel(tr(
            "Every folder that contains files is listed (app data, caches, thumbnails, trash and hidden "
            "folders are left out). Each ticked folder is imported with its own files; its sub-folders "
            "are separate lines. <b>Sort into year/month folders</b>: the photos and videos are sorted by "
            "date like a phone backup (e.g. <i>2019/19.07</i>). <b>Keep folder as it is</b>: the folder "
            "is copied 1:1 with its name and path (e.g. <i>Urlaub Italien 2019/Tag 1</i>) – tick its "
            "sub-folders too to keep the whole folder tree."))
        lab.setWordWrap(True)
        lay.addWidget(lab)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([tr("Folder"), tr("Photos"), tr("Videos"), tr("Other files"), tr("Size"),
                                    tr("Sort as"), tr("Note")])
        fit_columns(self.tree, (0,))          # names first (user request 2026-12-26)
        lay.addWidget(self.tree, 1)
        self.combos = {}
        for root, infos in scans.items():
            top = QTreeWidgetItem([root])
            top.setFlags(top.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
            f = top.font(0)
            f.setBold(True)
            top.setFont(0, f)
            self.tree.addTopLevelItem(top)
            top.setFirstColumnSpanned(True)
            chosen = choices.get(root, {})
            for info in infos:
                it = QTreeWidgetItem([tr("(this folder itself)") if info.rel == "." else info.rel,
                                      str(info.photos), str(info.videos), str(info.other),
                                      ui.human_size(info.size), "", tr(info.note) if info.note else ""])
                for c in (1, 2, 3, 4):
                    it.setTextAlignment(c, Qt.AlignRight | Qt.AlignVCenter)
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                it.setCheckState(0, Qt.Checked if info.rel in chosen else Qt.Unchecked)
                it.setData(0, Qt.UserRole, (root, info.rel))
                top.addChild(it)
                cb = QComboBox()
                for k, text in self.KINDS:
                    cb.addItem(tr(text), k)
                cb.setCurrentIndex(0 if chosen.get(info.rel, info.kind) == CAMERA else 1)
                self.tree.setItemWidget(it, 5, cb)
                self.combos[(root, info.rel)] = (it, cb, info)
            if not infos:
                top.addChild(QTreeWidgetItem([tr("no files found in this folder")]))
            top.setExpanded(True)

        row = QHBoxLayout()
        for text, fn in ((tr("Suggested"), self._suggested), (tr("Tick all"), lambda: self._tick(True)),
                         (tr("Untick all"), lambda: self._tick(False))):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch()
        self.summary = QLabel()
        row.addWidget(self.summary)
        lay.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.tree.itemChanged.connect(lambda *_: self._update_summary())
        self._update_summary()

    def _suggested(self):
        for it, cb, info in self.combos.values():
            it.setCheckState(0, Qt.Checked if info.suggested else Qt.Unchecked)
            cb.setCurrentIndex(0 if info.kind == CAMERA else 1)

    def _tick(self, on):
        for it, _cb, _info in self.combos.values():
            it.setCheckState(0, Qt.Checked if on else Qt.Unchecked)

    def _update_summary(self):
        ticked = [info for it, _cb, info in self.combos.values() if it.checkState(0) == Qt.Checked]
        files = sum(i.files for i in ticked)
        self.summary.setText(trp("%d folder ticked", "%d folders ticked", len(ticked), len(ticked)) + ", "
                             + trp("%d file", "%d files", files, files) + ", "
                             + ui.human_size(sum(i.size for i in ticked)))

    def choices(self):
        out = {root: {} for root in self.scans}
        for (root, rel), (it, cb, _info) in self.combos.items():
            if it.checkState(0) == Qt.Checked:
                out[root][rel] = cb.currentData()
        return out


def _status_text(status):
    """A core status / verdict for display. Status strings stay English internally (they are
    compared and stored); report.shown translates known ones (and a report.Shown's own text)."""
    from .report import shown
    return str(shown(status or ""))


# beginnings of a successful verdict – English (compared) and the same keys translated, because
# some modules hand over verdicts that are already translated
_GOOD_VERDICTS = ("EVERYTHING COPIED CORRECTLY - %d new files (%s) secured and verified "
                  "with SHA-256 on %d destination(s).",          # reports of older versions
                  "EVERYTHING COPIED CORRECTLY - %d new files (%s) secured and verified "
                  "with SHA-256 on 1 drive.",
                  "EVERYTHING COPIED CORRECTLY - %d new files (%s) secured and verified "
                  "with SHA-256 on %d drives.",
                  "EVERYTHING ALREADY BACKED UP - no new photos or videos on the phone "
                  "(checked on %d drives).",
                  "EVERYTHING EXPORTED CORRECTLY - %s export on Google Drive: %d files (%s) verified "
                  "with SHA-256.",
                  "EVERYTHING EXPORTED CORRECTLY - %d files (%s) uploaded to Google "
                  "Drive and verified with SHA-256.",
                  "RESTORE OK - %d files downloaded from Google Drive and verified.",
                  # since 2026-11-23: "safety copy" instead of "export"
                  "EVERYTHING SECURED CORRECTLY - %s safety copy on Google Drive: %d files (%s) verified "
                  "with SHA-256.",
                  "EVERYTHING SECURED CORRECTLY - %d files (%s) uploaded to Google "
                  "Drive and verified with SHA-256.")


def _verdict_good(verdict):
    v = str(verdict or "")
    if v.startswith(("EVERYTHING", "RESTORE OK")):
        return True
    for key in _GOOD_VERDICTS:
        pre = tr(key).split("%")[0].strip()
        if len(pre) >= 6 and v.startswith(pre):
            return True
    return False


def _log_mount_msgs(results):
    """[(ok, message)] of locations.mount_for_paths_status: success green, failure orange."""
    for ok, m in results:
        (ui.ok if ok else ui.warn)(m)


def _group(title, widget_or_layout):
    g = QGroupBox(title)
    if isinstance(widget_or_layout, QWidget):
        lay = QVBoxLayout(g)
        lay.addWidget(widget_or_layout)
    else:
        g.setLayout(widget_or_layout)
    return g


_BIG_BUTTON_CSS = "QPushButton{font-weight:600;font-size:15px;padding:6px 22px}"


def _big_button(text):
    b = QPushButton(text)
    b.setMinimumHeight(40)
    b.setStyleSheet(_BIG_BUTTON_CSS)
    b.setProperty("role", "primary")          # the Starship look shows start buttons in gold
    return b


# =========================================================================== main window

def gear_icon(color, size=64):
    """Settings gear like in VideoSpeedControl: 8 teeth around a ring with a hole, drawn here."""
    import math
    path = QPainterPath()
    path.setFillRule(Qt.OddEvenFill)
    pts = []
    for i in range(8):
        a = i * 2 * math.pi / 8
        for da, r in ((-0.30, 8.0), (-0.17, 11.0), (0.17, 11.0), (0.30, 8.0)):
            pts.append((12 + r * math.cos(a + da), 12 + r * math.sin(a + da)))
    path.moveTo(*pts[0])
    for x, y in pts[1:]:
        path.lineTo(x, y)
    path.closeSubpath()
    path.addEllipse(8.5, 8.5, 7, 7)                      # the hole
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 24, size / 24)
    p.fillPath(path, QColor(color))
    p.end()
    return QIcon(pm)


def manual_text(code="en"):
    """The manual (README.<code>.md, else README.md) - next to the program or bundled in it."""
    bases = [Path(getattr(sys, "_MEIPASS", "")), Path(__file__).resolve().parents[1],
             Path(sys.executable).resolve().parent]
    for name in ([f"README.{code}.md"] if code and code != "en" else []) + ["README.md"]:
        for base in bases:
            try:
                if str(base) and (base / name).is_file():
                    return (base / name).read_text(encoding="utf-8")
            except OSError:
                continue
    return ""


def frame_menu():
    """The left column's buttons: (nav, lower, bottom) for theme.LcarsFrame, in the current language."""
    # "Smartphone Backups" (was "Backup"; plural like the others, 2026-11-23), "Secure backups" right
    # below "Manage backups" (user request 2026-11-23)
    nav = [("home", tr("Smartphone Backups")), ("manage", tr("Manage backups")),
           ("secure", tr("Secure backups"))]
    # the gear down too, right above Manual (user 2026-12-14); Manual right above About (2026-11-20)
    lower = [("settings", tr("Program settings"), gear_icon(theme.BLACK)), ("manual", tr("Manual"))]
    return nav, lower, ("about", tr("About"))


class MainWindow(BackupsTabMixin, PhoneAppMixin, QMainWindow):
    def __init__(self):
        super().__init__()
        self.cfg = config.load()
        # backups removed from the list last time: forgotten now (user request 2026-11-23)
        for k in lastbackup.purge_removed(self.cfg):
            ui.info(tr("The program forgot the removed backup %s (its backup on the drives stays).", k))
        self.bridge = Bridge()
        self.bridge.log.connect(self._on_log)
        self.bridge.progress.connect(self._on_progress)
        self.bridge.status.connect(lambda t: self.busy and self.progress_label.setText(html.escape(t)))
        self.bridge.request.connect(self._on_request)
        self.bridge.pair_code.connect(self._show_pair_code)
        self.bridge.done.connect(self._on_done)
        self.bridge.adb_state.connect(self._on_adb_state)
        self.bridge.conn_step.connect(self._conn_step)
        self.bridge.backup_conn.connect(self._on_backup_conn)
        self.bridge.companion_found.connect(self._on_companion_found)
        self.bridge.companion_lost.connect(self._on_companion_lost)
        self.bridge.phone_wants.connect(self._on_phone_wants)
        self.bridge.list_changed.connect(self._on_list_changed)
        self.bridge.phone_modes.connect(self._on_phone_modes)
        self.bridge.dcim_subs.connect(self._on_dcim_subs)
        self.bridge.ble_seen.connect(self._on_ble_seen)
        self.bridge.conn_probe.connect(self._on_conn_probe)
        ui.set_handler(GuiHandler(self))

        self.executor = ThreadPoolExecutor(max_workers=1, initializer=_com_init)
        self.cancel_event = threading.Event()
        self.busy = False
        self.connecting = False
        self.source = None
        self._auto_mode = False          # an automatic backup runs: no dialogs (user request 2026-11-17)
        self._auto_pending = None        # {"name", "until"[, "key"]}: the phone was asked to start backup mode
        self._one_click = False          # "Update backup" with a nearby phone: no "Start backup?" window
        self._one_click_waiting = None   # name of the phone that was asked by that click
        self._new_counts = {}            # backup key → (photos, videos) not backed up yet (from the phone)
        self._count_why = {}             # backup key → why the phone's new photos could not be counted
        self._list_notes = {}            # backup key → "Checked with the phone: …" (MTP, 2026-11-23)
        self._hellos = {}                # pairing id → the phone's last check-in (hello.Hello, 2026-11-23/24)
        self._wanted = {}                # backup key → time "Update backup" was clicked while it was away
        self._want_seen = 0              # "Back up now" on the phone: the last tap already handled
        self._switch = None              # SourceSwitch of the running backup (cable plugged in → faster)
        self.last_report = None
        self.last_folder = None
        self._job = None
        self._gdrive_runs = {}          # set name -> (runs, sizes) | "loading"   (GFS on Google Drive)
        self._gdrive_sets = None        # names of the GFS backups on Google Drive (restore tab)
        self._close_when_idle = False
        self._adb_retry_at = 0.0
        self._stop = threading.Event()

        self.setWindowTitle(f"{APP_NAME} {__version__}")   # no "(m³b)" (user request 2026-11-20)
        icon = app_icon()
        self.setWindowIcon(icon if not icon.isNull() else self.style().standardIcon(QStyle.SP_DriveHDIcon))
        self.resize(1040, 860)

        # start screen → backup settings (subpage) / more (the other tabs)  - user request 2026-11-04
        self.tabs = QTabWidget()
        # contents scroll when the window is small, the start buttons always stay visible
        # Manage backups = Backups, Backup backups, Restore; the program settings are a page of
        # their own (Menu and the gear on the start screen) - user request 2026-11-10
        self.tabs.addTab(self._scroll_page(self._build_backups_tab(), self.backup_actions), tr("Backups"))
        # "Secure backups" is a menu point of its own now, not a tab here (user request 2026-11-23)
        # each page has its own "Restore" tab – only for its kind of backup (user request 2026-11-23)
        self.tabs.addTab(self._scroll_page(self._build_backup_restore_tab(), self.brestore_btn), tr("Restore"))
        self.tabs.currentChanged.connect(self._tab_changed)
        self.secure_tabs = QTabWidget()
        self.secure_tabs.addTab(self._scroll_page(self._build_export_tab(), self.start_export_btn), tr("Safety copy"))
        self.secure_tabs.addTab(self._scroll_page(self._build_restore_tab(), self.start_restore_btn), tr("Restore"))
        self.secure_tabs.currentChanged.connect(lambda i: self._fill_restore_sets() if i == 1 else None)
        secure_content = self.secure_tabs
        self.pages = QStackedWidget()
        self.home_page = self._build_home()
        self.backup_page = self._build_backup_page()
        self.more_page = self._subpage(tr("Manage backups"), self.tabs)
        self.secure_page = self._subpage(tr("Secure backups"), secure_content)
        self.settings_page = self._subpage(tr("Program settings"), self._build_settings_tab(), scroll=True)
        # duplicates → review folder: opened from Manage backups → Drives → "Prepare folders" → "Look at the
        # duplicates first…", Back returns there (user request 2026-11-22: no tab of its own)
        from .gui_cleanup import CleanupTab
        self.cleanup_tab = CleanupTab(self)
        self.cleanup_page = self._subpage(tr("Duplicates"), self.cleanup_tab, action=self.cleanup_tab.check_btn,
                                          back=lambda: self.pages.setCurrentWidget(self.more_page))
        for page in (self.home_page, self.backup_page, self.more_page, self.secure_page, self.settings_page,
                     self.cleanup_page):
            self.pages.addWidget(page)

        # pages and log share the height (the log gives way first); the progress panel below is
        # never squeezed – all upload/copy information visible without scrolling
        bottom = self._build_bottom()
        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(self.pages)
        splitter.addWidget(self.log)
        splitter.setStretchFactor(0, 1)          # more height goes to the page, not the log
        splitter.setStretchFactor(1, 0)
        splitter.setCollapsible(0, False)
        splitter.setSizes([800, 90])
        # no "Show details" any more (user request 2026-11-20): the log stays hidden – it is
        # written to the log files anyway
        self.log.setVisible(False)
        central = QWidget()
        cl = QVBoxLayout(central)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        cl.addWidget(splitter, 1)
        cl.addWidget(bottom)
        if theme.starship():            # the control-panel frame with side navigation (2026-11-18)
            # "Backup" instead of "Start", the gear instead of "Program settings", the language
            # behind the globe top right (user request 2026-11-19)
            nav, lower, bottom = frame_menu()
            self.frame = theme.LcarsFrame(central, APP_NAME, __version__, nav, lower=lower, bottom=bottom)
            self.frame.globe.setMenu(self.lang_menu)
            self.frame.globe.setToolTip(tr("Language"))
            self.frame.globe.setAccessibleName(tr("Language"))
            self.frame.navigate.connect(self._frame_navigate)
            self.pages.currentChanged.connect(self._frame_page_changed)
            self.frame.set_current("home")
            central = self.frame
            self.resize(1180, 880)          # the frame takes some width
        self.setCentralWidget(central)
        self._phone_status_text = (tr("Looking for a phone …"), GRAY)
        self._set_phone_status(tr("Looking for a phone …"), GRAY, searching=True)
        self._companion_asked = set()
        self._auto_phone_name = ""        # the name the program filled in itself (may be replaced)
        if "backup_profiles" not in self.cfg:     # first start with folder lists per backup
            lb = lastbackup.get(self.cfg)
            self.cfg["backup_profiles"] = ({backup_parent_name(lb["phone"], lb.get("owner", "")): {
                "folders": list(lb["folders"]), "keep_structure": bool(lb.get("keep_structure"))}}
                if lb else {})
            config.save(self.cfg)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._periodic)
        self.timer.start(3000)
        if not os.environ.get("PHONEBACKUP_NO_ADB_OFFER"):
            QTimer.singleShot(1500, self._offer_adb_download)     # ADB missing → ask once
        if not os.environ.get("PHONEBACKUP_NO_UPDATE_CHECK"):
            QTimer.singleShot(4000, self._check_for_update)       # newer version on GitHub?
            # automatic updates (user request 2026-12-24): look again while the program runs
            self.update_timer = QTimer(self)
            self.update_timer.timeout.connect(self._check_for_update)
            self.update_timer.start(30 * 60 * 1000)
        self._hotspot_info = None        # Direct Wi-Fi progress (the poller fills it)
        self._hotspot_next = 0.0
        threading.Thread(target=self._adb_poller, daemon=True).start()
        # the phone checks in by itself (battery-saving backup requests, 2026-11-23)
        self.bridge.hello.connect(self._on_hello)
        if not os.environ.get("PHONEBACKUP_NO_PRESENCE"):
            from . import hello as _hello
            self._hello_listener = _hello.Listener(self.cfg, self._hello_decide)
            self._hello_listener.start()
        self._conn_rows = []
        self._probing = False
        self.conn_timer = QTimer(self)                # background: is a faster connection possible?
        self.conn_timer.timeout.connect(self._start_conn_probe)
        self.conn_timer.start(60_000)
        QTimer.singleShot(20_000, self._start_conn_probe)
        # nothing here reads the backup drives (user 2026-11-23: the start waited for a sleeping
        # drive): the window shows what the settings remember, the drives are read in the
        # background right after (drivescan) and the lists update by themselves
        self._update_preview()
        self._update_home()
        self._refresh_backups()
        self.bridge.scanned.connect(self._on_scanned)
        self.bridge.bg_done.connect(self._on_bg_done)
        self.bridge.mounted.connect(self._on_mounted)
        QTimer.singleShot(0, self._presence_tick)     # the first search at once, not at the first timer tick
        QTimer.singleShot(0, self._scan_drives)

    # ------------------------------------------------------------------ tabs
    @staticmethod
    def _scroll_page(content, action=None):
        """`content` in a scroll area (small windows), `action` (a start button) fixed below it."""
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QScrollArea.NoFrame)
        area.setWidget(content)
        if action is None:
            return area
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(area, 1)
        row = QHBoxLayout()
        row.setContentsMargins(9, 0, 9, 6)
        if not isinstance(action, QPushButton):     # a group of buttons: from the left
            row.addWidget(action, 1)
        else:
            row.addStretch()
            row.addWidget(action)
        lay.addLayout(row)
        return w

    def _frame_navigate(self, key):
        {"home": self._go_home, "manage": self._open_manage_backups, "secure": self._open_secure_backups,
         "settings": self._open_program_settings, "manual": self._show_manual,
         "about": self._show_about}[key]()

    def _frame_page_changed(self, _index):
        page = self.pages.currentWidget()
        self.frame.set_current({id(self.more_page): "manage", id(self.cleanup_page): "manage",
                                id(self.secure_page): "secure",
                                id(self.settings_page): "settings"}.get(id(page), "home"))

    def _subpage(self, title, content, scroll=False, action=None, back=None):
        """A page with '← Back' and a title above `content` (and a fixed start button below).
        back: where '← Back' goes (default: the start screen)."""
        w = QWidget()
        lay = QVBoxLayout(w)
        head = QHBoxLayout()
        back_btn = QPushButton(tr("← Back"))
        back_btn.clicked.connect(back or self._go_home)
        lab = QLabel(title)
        lab.setStyleSheet("font-size:17px;font-weight:600")
        head.addWidget(back_btn)
        head.addSpacing(10)
        head.addWidget(lab, 1)
        lay.addLayout(head)
        if scroll or action is not None:
            content = self._scroll_page(content, action)
        lay.addWidget(content, 1)
        w.title_label = lab
        return w

    def _build_home(self):
        """Start screen: your phones (one backup each, with its own "Update backup" button),
        "New backup…", "Backup settings…" and the other functions. No folder lists here."""
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(24, 18, 24, 12)
        name = QLabel(f"{html.escape(APP_NAME)}&nbsp;&nbsp;<span style='font-size:15px;font-weight:400;"
                      f"color:{GRAY}'>{html.escape(__version__)}</span>")     # version next to the name
        name.setTextFormat(Qt.RichText)
        name.setStyleSheet("font-size:22px;font-weight:700")
        name.setVisible(not theme.starship())     # the frame shows the name already
        # no Menu and no gear here: the side bar has them, the language is the globe top right
        # (user request 2026-11-19)
        self.lang_menu = self._build_language_menu()
        head = QHBoxLayout()
        head.addWidget(name)
        head.addStretch()
        lay.addLayout(head)
        self.home_status = StatusBanner()
        # right next to "No phone connected" (user request 2026-11-10); "Help connect…" without a glow
        # (user request 2026-11-23 – was a glowing "Connect phone…")
        self.connect_phone_btn = QPushButton(tr("Help connect…"))
        self.connect_phone_btn.setMinimumHeight(40)
        self.connect_phone_btn.setStyleSheet("QPushButton{font-weight:600;padding:6px 16px}")
        self.connect_phone_btn.setToolTip(tr("Without a cable: a QR code to scan with the phone (it also "
                                             "installs the phone app)."))
        self.connect_phone_btn.clicked.connect(self._connect_phone_dialog)
        self.connection_btn = QPushButton(tr("Possible connections"))
        self.connection_btn.setMinimumHeight(40)
        self.connection_btn.setToolTip(tr("All ways to connect the phone with their speed – choose one "
                                          "yourself. The program checks in the background whether a "
                                          "faster one is possible."))
        self.connection_btn.clicked.connect(self._choose_connection)
        status_row = QHBoxLayout()
        status_row.addWidget(self.home_status, 1)
        btns = QVBoxLayout()
        btns.addWidget(self.connect_phone_btn)
        btns.addWidget(self.connection_btn)
        status_row.addLayout(btns)
        lay.addLayout(status_row)
        # a known phone is near (same Wi-Fi / Bluetooth / phone app waits) – user request 2026-11-17
        self.nearby_box = QWidget()
        self.nearby_box.setObjectName("nearbyBox")
        self.nearby_box.setStyleSheet(theme.notice_css("nearbyBox"))
        outer = QVBoxLayout(self.nearby_box)
        theme.bar_margins(outer, 9, 9, 9, 6)
        nb = QHBoxLayout()
        outer.addLayout(nb)
        self.nearby_label = QLabel()
        self.nearby_label.setWordWrap(True)
        self.nearby_label.setTextFormat(Qt.RichText)
        nb.addWidget(self.nearby_label, 1)
        self.nearby_btn = QPushButton(tr("Connect over Wi-Fi instead"))
        self.nearby_btn.clicked.connect(lambda: self._connect_nearby(0))
        nb.addWidget(self.nearby_btn, 0, Qt.AlignVCenter)
        # every other known phone nearby: one row each, with its own button (user request 2026-12-20)
        self.nearby_more = QVBoxLayout()
        outer.addLayout(self.nearby_more)
        self._nearby_rows = []           # [(label, button)] for found[1:]
        # the light sweeping along a line while the phone is nearby (user request 2026-11-19)
        self.nearby_scan = ScannerLine(theme.GOLD)
        outer.addWidget(self.nearby_scan)
        self.nearby_box.hide()
        lay.addWidget(self.nearby_box)
        lay.addSpacing(8)

        self.phone_rows = QVBoxLayout()
        self.phone_rows.setSpacing(10)
        box = QVBoxLayout()
        box.addLayout(self.phone_rows)
        box.addStretch()
        area_w = QWidget()
        area_w.setLayout(box)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QScrollArea.NoFrame)
        area.setWidget(area_w)
        # no ticks and no "Remove" here: that is in Manage backups → Backups (user request 2026-11-10)
        pl = QVBoxLayout()
        pl.addWidget(area)
        # "New backup…" right above "Your phones"; no "Manage backups…" button here – it is in
        # the sidebar (user request 2026-11-20)
        row = QHBoxLayout()
        new = _big_button(tr("New backup…"))
        new.setToolTip(tr("Another phone, or other folders / drives: choose the connection, folders and "
                          "drives, then start."))
        new.clicked.connect(lambda: self._open_backup_page(True))
        row.addWidget(new)
        row.addStretch()
        lay.addLayout(row)
        lay.addSpacing(4)
        lay.addWidget(_group(tr("Your phones"), pl), 1)
        self._phone_widgets = {}
        return w

    def _build_language_menu(self):
        """The languages behind the globe top right of the frame (user request 2026-11-19)."""
        menu = QMenu(self)
        group = QActionGroup(menu)
        stored = i18n.stored_choice(self.cfg)
        choices = [(tr("System language (%s)", i18n.resolve(i18n.SYSTEM).name), i18n.SYSTEM)]
        choices += [(i18n.menu_name(lang), lang.code) for lang in i18n.languages()]
        for label, code in choices:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setData(code)
            act.setChecked(code == stored)
            group.addAction(act)
            act.triggered.connect(lambda _c=False, code=code: self._menu_language(code))
        self._lang_actions = group
        return menu

    def _restart(self):
        if getattr(sys, "frozen", False):
            # the packaged program (one file): a FRESH instance – started as a child of this one it
            # used this instance's unpacked files, which are deleted when this one ends → the new one
            # could not load the window and fell back to the terminal version, which needs a
            # terminal ("lost sys.stdin", Windows, user 2026-12-14). The same start as after an update.
            from . import selfupdate
            selfupdate.start(sys.executable)
            return
        from PySide6.QtCore import QProcess
        QProcess.startDetached(sys.executable, [os.path.abspath(sys.argv[0]), *sys.argv[1:]])

    # ------------------------------------------------------------- bug and crash log (2026-12-14)
    def _bug_context(self):
        """What the window is doing – for the bug report (no names, no paths)."""
        job = getattr(self, "_job", None) or {}
        page = self.pages.currentWidget() if hasattr(self, "pages") else None
        out = {"Job": job.get("name", "") if self.busy else "",
               "Busy": str(self.busy),
               "Page": (page.objectName() or type(page).__name__) if page is not None else "",
               "Window": f"{self.width()}×{self.height()}{' maximized' if self.isMaximized() else ''}"}
        try:
            phone = self._connected_phone()
            out["Phone connected"] = getattr(phone, "kind", "") or ("yes" if phone else "no")
        except Exception:  # noqa: BLE001
            pass
        return out

    def _set_bug_log(self, on):
        from . import crashlog
        self.cfg["bug_log"] = bool(on)
        if on:
            crashlog.install(self.cfg, self._bug_context, self._bug_report_saved)
        else:
            crashlog.uninstall()

    def _bug_report_saved(self, path):
        """After an unhandled error: say so (the program goes on)."""
        def show():
            box = QMessageBox(QMessageBox.Warning, tr("Something went wrong"), tr(
                "An unexpected error happened. The program goes on, but please check the last step. "
                "A bug report was saved:") + f"\n\n{path}", parent=self)
            folder = box.addButton(tr("Open the folder"), QMessageBox.ActionRole)
            box.setEscapeButton(box.addButton(QMessageBox.Ok))   # X / Esc close it (2026-12-14)
            box.exec()
            if box.clickedButton() is folder:
                self._open_bug_reports()
        QTimer.singleShot(0, show)

    def _open_bug_reports(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        from . import crashlog
        d = crashlog.log_dir()
        d.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(d)))

    def _ask_bug_log(self):
        """Windows, first start (there is no installer – the first start is the installation):
        does the user want the bug and crash log? Asked once, a setting afterwards."""
        from . import crashlog
        if crashlog.asked(self.cfg) or not sys.platform.startswith("win"):
            return
        yes = QMessageBox.question(self, tr("Bug and crash log"), tr(
            "Should the program keep a bug and crash log on this computer?") + "\n\n" + tr(
            "When something goes wrong, it writes down what happened, what the program was doing and "
            "facts about the computer (Windows version, memory, screen). Your home folder, user name and "
            "names are left out. Nothing is sent – you decide whether to pass a report on.") + "\n\n" + tr(
            "You can change this any time in the settings."), QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes) == QMessageBox.Yes
        self._set_bug_log(yes)
        if hasattr(self, "buglog_check"):
            self.buglog_check.setChecked(yes)
        config.save(self.cfg)

    def _menu_language(self, code):
        """Language from the start-screen menu: the same path as the combo box in Settings."""
        idx = self.lang_combo.findData(code)
        if idx >= 0 and idx != self.lang_combo.currentIndex():
            self.lang_combo.setCurrentIndex(idx)       # → _choose_language (asks for the restart)
        stored = i18n.stored_choice(self.cfg)
        for act in self._lang_actions.actions():
            act.setChecked(act.data() == stored)

    def _open_program_settings(self):
        self.known_phones.fill()
        self._update_versions()
        self.pages.setCurrentWidget(self.settings_page)

    def _open_manage_backups(self):
        self._refresh_backups()
        self.pages.setCurrentWidget(self.more_page)

    def _open_secure_backups(self):
        """The page "Secure backups" – a menu point of its own (user request 2026-11-23)."""
        self._fill_export_sources()
        if GDRIVE in self.export_targets.paths() and GDRIVE not in self.export_targets.cloud_info:
            self._gdrive_refresh_account()          # free space on Google Drive
        self.pages.setCurrentWidget(self.secure_page)

    def _show_about(self):
        """About: what the program is, its key features, version, licence and web page
        (user request 2026-11-19: the red button at the foot of the side bar)."""
        features = [
            tr("Only new photos and videos are copied – the next backup takes minutes, not hours."),
            tr("Every file is checked: the phone calculates a fingerprint (SHA-256) of each file, the "
               "program compares it with what arrived and with what was written to the drive."),
            tr("Several drives at the same time – the phone is read only once."),
            tr("Sorted automatically into year and month folders, RAW photos separately."),
            tr("Nothing is ever deleted – not on the phone, not in the backup."),
            tr("Always the fastest connection – USB cable, Wi-Fi or the computer's own Wi-Fi."),
            tr("Never the wrong phone – every backup knows its phone."),
            tr("Automatic backups when a known phone comes home."),
            tr("A second copy on another drive or on Google Drive, with older states kept, and restore "
               "with one click."),
            tr("Old phones and old drives can be added to a backup."),
            tr("A report after every backup."),
        ]
        url = "https://github.com/machetso/my-mobile-media-backup"
        text = (f"<h2>{html.escape(APP_NAME)}</h2>"
                f"<p>{html.escape(tr('Version %s', __version__))}</p>"
                f"<p>{html.escape(tr('Backs up the photos and videos of your Android phone to one or more '
                                     'external drives – checked file by file, sorted by year and month, '
                                     'with a report after every backup. For Windows and Linux.'))}</p>"
                f"<h3>{html.escape(tr('Key features'))}</h3><ul>"
                + "".join(f"<li>{html.escape(f)}</li>" for f in features) + "</ul>"
                # author and licence in short (user request 2026-11-19)
                "<p>© 2026 Alex Vulcu (github.com/machetso)</p>"
                f"<h3>{html.escape(tr('MIT License – in short'))}</h3>"
                f"<p>{html.escape(tr('Free and open source. You may use, copy, change and pass on the program '
                                     'freely, also commercially, as long as the copyright notice and the licence '
                                     'text stay with it. It comes without any warranty.'))}<br>"
                f"<a href='{url}'>github.com/machetso/my-mobile-media-backup</a></p>")
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("About"))
        lay = QVBoxLayout(dlg)
        lab = QLabel(text)
        lab.setTextFormat(Qt.RichText)
        lab.setWordWrap(True)
        lab.setOpenExternalLinks(True)
        lab.setTextInteractionFlags(Qt.TextBrowserInteraction)
        lab.setMinimumSize(600, lab.heightForWidth(600))     # all of it visible, no cut-off lines
        lay.addWidget(lab)
        box = QDialogButtonBox(QDialogButtonBox.Close)
        box.rejected.connect(dlg.reject)
        lay.addWidget(box)
        dlg.exec()

    def _show_manual(self):
        """The README as the manual, in the chosen language if there is a README.<code>.md."""
        text = manual_text(i18n.current().code)
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("Manual"))
        dlg.resize(820, 700)
        lay = QVBoxLayout(dlg)
        view = QTextBrowser()
        view.setOpenExternalLinks(True)
        if text:
            import re           # always the exact version of the running program (2026-11-18)
            text = re.sub(r"^\*\*Version [^*\n]*\*\*", f"**Version {__version__}**", text, count=1, flags=re.M)
            view.setMarkdown(text)
            if theme.starship():           # headings in the panel colours
                from PySide6.QtGui import QTextCharFormat, QTextCursor
                block = view.document().begin()
                while block.isValid():
                    level = block.blockFormat().headingLevel()
                    if level:
                        fmt = QTextCharFormat()
                        fmt.setForeground(QColor(theme.ORANGE if level <= 2 else theme.LILAC))
                        cur = QTextCursor(block)
                        cur.setPosition(block.position())
                        cur.setPosition(block.position() + block.length() - 1, QTextCursor.KeepAnchor)
                        cur.mergeCharFormat(fmt)
                    block = block.next()
        else:
            view.setPlainText(tr("The manual was not found. It is on the project page: %s",
                                 "https://github.com/machetso/my-mobile-media-backup"))
        lay.addWidget(view, 1)
        box = QDialogButtonBox(QDialogButtonBox.Close)
        box.rejected.connect(dlg.reject)
        lay.addWidget(box)
        dlg.exec()

    def _go_home(self):
        self.pages.setCurrentWidget(self.home_page)
        self._update_home()

    def _open_backup_page(self, new_backup=True):
        self.backup_page.title_label.setText(tr("New backup"))
        if new_backup and self.owner_edit.text():
            # a new backup: no owner of an earlier backup suggested – the field starts empty (user 2026-12-20)
            self.owner_edit.clear()
            self._load_profile()
        self.dest_list.reset_added()
        self._apply_dest_filter()
        self._update_conn_hints()
        self.dest_list.update_status()
        self._update_preview()
        self.pages.setCurrentWidget(self.backup_page)

    def _build_backup_page(self):
        # two columns, so everything is visible without scrolling (user request 2026-11-04):
        # left = who + phone connection, right = folders + destinations + start
        # (narrow window, e.g. half the screen: the columns are stacked – see resizeEvent)
        w = QWidget()
        cols = QHBoxLayout(w)
        self._backup_cols = cols
        self._backup_cols_w = w
        lay = QVBoxLayout()
        right = QVBoxLayout()
        cols.addLayout(lay, 1)
        cols.addLayout(right, 1)

        form = QFormLayout()
        self.owner_edit = QLineEdit()      # empty: "New backup…" never suggests an earlier owner (2026-12-20)
        self.owner_edit.setPlaceholderText(tr("e.g. Karen"))
        self.owner_edit.textChanged.connect(self._update_preview)
        self.owner_edit.editingFinished.connect(self._load_profile)
        form.addRow(tr("Owner:"), self.owner_edit)
        self.phone_edit = QLineEdit()
        self.phone_edit.setPlaceholderText(tr("filled in automatically when the phone is connected"))
        self.phone_edit.textChanged.connect(self._update_preview)
        self.phone_edit.editingFinished.connect(self._load_profile)
        form.addRow(tr("Smartphone name:"), self.phone_edit)
        lay.addWidget(_group(tr("Who and which phone"), form))

        phone_box = QVBoxLayout()
        self.phone_status = StatusBanner()
        phone_box.addWidget(self.phone_status)
        self.conn_overview = ConnectionOverview()
        self.conn_overview.setToolTip(tr("The program always uses the fastest connection it finds."))
        phone_box.addWidget(self.conn_overview)
        self.debug_off_check = WrapCheck(tr("Switch USB debugging / Wireless debugging off on the phone "
                                            "after the backup"))
        self.debug_off_check.setChecked(bool(self.cfg.get("debugging_off_after", True)))
        self.debug_off_check.toggled.connect(self._debug_off_changed)
        phone_box.addWidget(self.debug_off_check)
        # cable and phone app over Wi-Fi at the same time (user request 2026-12-24)
        self.parallel_check = WrapCheck(tr("Back up over the USB cable and the phone app over Wi-Fi at "
                                           "the same time (faster; if one connection is lost, the other "
                                           "goes on)"))
        self.parallel_check.setChecked(bool(self.cfg.get("parallel_connections", True)))
        self.parallel_check.toggled.connect(self._parallel_changed)
        phone_box.addWidget(self.parallel_check)
        self.connect_btn = QPushButton(tr("Connect phone"))
        self.connect_btn.setToolTip(tr("Tries ADB first; if that does not work, the MTP fallback."))
        self.connect_btn.clicked.connect(self._connect_manual)
        self.guide_btn = QPushButton(tr("Switch on USB debugging (first time)…"))
        self.guide_btn.setToolTip(tr("Step-by-step guide for your phone."))
        self.guide_btn.clicked.connect(self._show_usb_guide)
        self.wifi_pair_btn = QPushButton(tr("Pair over Wi-Fi…"))
        self.wifi_pair_btn.setToolTip(tr("Back up without a cable: Android's Wireless debugging "
                                         "(Android 11+). Pair once, then the phone is found "
                                         "automatically in the same Wi-Fi."))
        self.wifi_pair_btn.clicked.connect(self._pair_wifi)
        self.hotspot_btn = QPushButton(tr("Direct Wi-Fi…"))
        self.hotspot_btn.setToolTip(tr("No router? The computer opens its own Wi-Fi network and the "
                                       "phone joins it directly."))
        self.hotspot_btn.clicked.connect(self._direct_wifi)
        self.app_btn = QPushButton(tr("Set up phone app over Wi-Fi…"))
        self.app_btn.setToolTip(tr("Phone app 'My Mobile Media Backup': backups over Wi-Fi without USB debugging. "
                                   "It may only read photos and videos."))
        self.app_btn.clicked.connect(self._setup_phone_app)
        self.fastest_btn = QPushButton(tr("Find the fastest connection"))
        self.fastest_btn.setStyleSheet("QPushButton{font-weight:600}")
        self.fastest_btn.setToolTip(tr("Checks the USB cable, the Wi-Fi and Bluetooth and uses the fastest "
                                       "connection – and says what would make it faster."))
        self.fastest_btn.clicked.connect(self._find_fastest)
        self.connect_btn.setText(tr("Connect via file transfer (MTP)"))
        self.connect_btn.setToolTip(tr("Only if nothing else works: the phone's normal file transfer "
                                       "(slower, no check on the phone)."))
        self.app_btn.setText(tr("Phone app over Wi-Fi…"))
        self.connect_btn.setText(tr("File transfer (MTP)"))
        # simple view (user request 2026-11-07): the status, a hint how to make it faster, and the
        # rest (speeds, connection buttons, "debugging off") behind "Advanced connection settings".
        # The program always picks the fastest connection it finds by itself (_on_adb_state).
        self.conn_hint = QLabel()
        self.conn_hint.setWordWrap(True)
        self.conn_hint.setTextFormat(Qt.RichText)
        self.conn_hint.setStyleSheet(f"QLabel{{border-left:3px solid {ORANGE};padding:4px 8px}}")
        phone_box.addWidget(self.conn_hint)
        self.hint_guide_btn = QPushButton(tr("How to switch on USB debugging…"))
        self.hint_guide_btn.setToolTip(tr("Step-by-step guide for your phone."))
        self.hint_guide_btn.clicked.connect(self._show_usb_guide)
        self.hint_mtp_btn = QPushButton(tr("Continue without (slower file transfer)"))
        self.hint_mtp_btn.setToolTip(tr("Uses the phone's normal file transfer (MTP): slower, no check "
                                        "on the phone."))
        self.hint_mtp_btn.clicked.connect(self._connect_manual)
        hint_row = QHBoxLayout()
        hint_row.addWidget(self.hint_guide_btn)
        hint_row.addWidget(self.hint_mtp_btn)
        hint_row.addStretch()
        phone_box.addLayout(hint_row)
        self._cable_no_debug = ""             # phone on the cable without USB debugging (poller)

        self.conn_advanced_check = WrapCheck(tr("Advanced connection settings"))
        self.conn_advanced_check.setToolTip(tr("Shows the connection types with their speed, the buttons "
                                               "for Wi-Fi, phone app and file transfer, and whether USB "
                                               "debugging is switched off after the backup."))
        adv = QWidget()
        adv_box = QVBoxLayout(adv)
        adv_box.setContentsMargins(0, 0, 0, 0)
        phone_box.removeWidget(self.conn_overview)
        phone_box.removeWidget(self.debug_off_check)
        phone_box.removeWidget(self.parallel_check)
        adv_box.addWidget(self.conn_overview)
        adv_box.addWidget(self.debug_off_check)
        adv_box.addWidget(self.parallel_check)
        for row in ((self.fastest_btn, self.guide_btn),
                    (self.app_btn, self.wifi_pair_btn, self.hotspot_btn),
                    (self.connect_btn,)):
            btns = QHBoxLayout()
            for b in row:
                btns.addWidget(b)
            btns.addStretch()
            adv_box.addLayout(btns)
        self.conn_advanced = adv
        phone_box.addWidget(self.conn_advanced_check)
        phone_box.addWidget(adv)
        self.conn_advanced_check.setChecked(bool(self.cfg.get("conn_advanced", False)))
        adv.setVisible(self.conn_advanced_check.isChecked())
        self.conn_advanced_check.toggled.connect(self._conn_advanced_changed)
        lay.addWidget(_group(tr("Phone connection"), phone_box))

        fl = QHBoxLayout()
        self.folder_list = _CompactList()
        self.folder_list.setMaximumHeight(110)
        # several at once: Ctrl/Shift-click, "Select all" (user request 2026-11-04)
        self.folder_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.folder_list.setMinimumWidth(150)
        self._fill_folder_list()
        fbtn = QVBoxLayout()
        cam = QPushButton(tr("Camera"))
        cam.setToolTip(tr("Adds the phone's camera folder (%s) – the standard place "
                          "for photos and videos on Android.", CAMERA_FOLDER))
        cam.clicked.connect(self._add_camera_folder)
        b = QPushButton(tr("Choose folders…"))
        b.setToolTip(tr("Other folders: screenshots, WhatsApp, downloads … (lists the phone's folders "
                        "when it is connected)."))
        b.clicked.connect(self._choose_folders)
        sel_all = QPushButton(tr("Select all"))
        sel_all.setToolTip(tr("Selects every folder in the list (then “Remove” removes them all)."))
        sel_all.clicked.connect(self.folder_list.selectAll)
        rm = QPushButton(tr("Remove"))
        rm.setToolTip(tr("Removes the selected folders from the list (several: Ctrl- or Shift-click, "
                         "or “Select all”). Nothing on the phone is changed."))
        rm.clicked.connect(self._remove_folder)
        for x in (cam, b, sel_all, rm):
            fbtn.addWidget(x)
        fbtn.addStretch()
        fl.addWidget(self.folder_list, 1)
        fl.addLayout(fbtn)
        fbox = QVBoxLayout()
        fbox.addLayout(fl)
        self.keep_structure_check = WrapCheck(tr("Other folders than Camera: keep the phone's folder "
                                                 "structure\n(e.g. Pictures/Screenshots/…) instead of "
                                                 "sorting them into year/month folders"))
        self.keep_structure_check.setToolTip(tr(
            "On: files from folders like Pictures/Screenshots or WhatsApp land in the same folders "
            "in the backup (…/Pixel 10 Pro - Sam/Pictures/Screenshots/). The camera folder is always "
            "sorted into year/month folders. Files that were already backed up stay where they are."))
        self.keep_structure_check.setChecked(bool(self.cfg.get("keep_structure", False)))
        self.keep_structure_check.toggled.connect(self._keep_structure_changed)
        # sub-folders found in DCIM: sorted like the camera, or their own structure (user 2026-12-24)
        self.dcim_keep_check = WrapCheck("")
        self.dcim_keep_check.setChecked(bool(self.cfg.get("dcim_keep", False)))
        self.dcim_keep_check.toggled.connect(self._dcim_keep_changed)
        self.dcim_keep_check.hide()
        fbox.addWidget(self.dcim_keep_check)
        fbox.addWidget(self.keep_structure_check)
        right.addWidget(_group(tr("Folders on the phone"), fbox))

        self.dest_list = LocationList(
            self.cfg, "destinations", "selected_destinations", True, backuplist.STANDARD_FOLDER,
            tr("Tick one or more drives - all ticked drives are written at the same time. "
               "Use “Add drive…” for a connected external drive or “Add folder…” to pick any folder."),
            plans_column=True)
        self.dest_list.check = self._dest_problem
        self.dest_list.changed.connect(self._update_preview)
        right.addWidget(_group(tr("Backup destinations"), self.dest_list), 1)

        self.preview = QLabel()
        self.preview.setWordWrap(True)
        self.preview.setTextInteractionFlags(Qt.TextSelectableByMouse)
        right.addWidget(self.preview)

        self.start_backup_btn = _big_button(tr("Start backup"))
        self.start_backup_btn.clicked.connect(lambda: self._start_backup())
        lay.addStretch()
        return self._subpage(tr("New backup"), w, scroll=True, action=self.start_backup_btn)

    def _build_export_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        box = QVBoxLayout()
        row = QHBoxLayout()
        self.export_set = QComboBox()
        self.export_set.currentIndexChanged.connect(lambda *_: self._fill_export_copies())
        refresh = QPushButton(tr("Refresh"))
        refresh.setToolTip(tr("Search the saved backup drives again (attached drives are mounted)"))
        refresh.clicked.connect(lambda: self._fill_export_sources(mount=True))
        b = QPushButton(tr("Browse…"))
        b.setToolTip(tr("Choose a backup folder (the folder named like the phone, e.g. “Pixel 10 Pro”) that is not on a saved drive"))
        b.clicked.connect(self._browse_export_src)
        row.addWidget(self.export_set, 1)
        row.addWidget(refresh)
        row.addWidget(b)
        box.addLayout(row)
        row = QHBoxLayout()
        lbl = QLabel(tr("Read from copy:"))
        lbl.setStyleSheet(f"color:{GRAY}")
        self.export_src = QComboBox()
        self.export_src.setToolTip(tr("The backup is on several drives – choose which copy is read"))
        self.export_src.currentIndexChanged.connect(self._refresh_export_info)
        row.addWidget(lbl)
        row.addWidget(self.export_src, 1)
        box.addLayout(row)
        self.export_size = QLabel()
        box.addWidget(self.export_size)
        lay.addWidget(_group(tr("Backup to secure"), box))

        self.export_targets = LocationList(
            self.cfg, "export_targets", "selected_export_target", True, "PhoneBackups-Export",
            tr("Tick the drive, network drive, folder or cloud storage for the safety copy (a different drive "
               "than the backup) – one, or two to secure to both at once. Click one to see its type and "
               "its safety copies."),
            cloud=True, max_selected=2)
        self.export_targets.check = self._dest_problem
        self.export_targets.changed.connect(self._refresh_export_info)
        self.export_targets.tree.currentItemChanged.connect(lambda *_: self._refresh_export_info())
        self.export_targets.cloud_requested.connect(self._add_cloud)
        lay.addWidget(_group(tr("Safety copy drive"), self.export_targets), 1)

        mode_box = QVBoxLayout()
        self.mode_group = QButtonGroup(self)
        self.mode_buttons = {}
        for i, (m, text) in enumerate([
                ("mirror", tr("Copy – a mirror of the backup: only new files are uploaded, nothing is "
                              "deleted or overwritten")),
                ("auto", tr("Automatic – Grandfather-Father-Son: full every 3 months, differential "
                            "every month, incremental in between")),
                ("full", tr("Full – copy everything")),
                ("differential", tr("Differential – everything new since the last FULL safety copy")),
                ("incremental", tr("Incremental – everything new since the LAST safety copy (any type)"))]):
            rb = QRadioButton(text)
            self.mode_group.addButton(rb, i)
            self.mode_buttons[m] = rb
            mode_box.addWidget(rb)
        self._show_modes(cloud=False)
        self.mode_group.idClicked.connect(self._export_mode_clicked)
        mode_w = QWidget()
        mode_box.setContentsMargins(0, 0, 0, 0)
        mode_w.setLayout(mode_box)
        lay.addWidget(_group(tr("Safety copy type"), mode_w))
        self.export_mode_group = mode_w.parentWidget()
        self.export_hint = QLabel()
        self.export_hint.setWordWrap(True)
        lay.addWidget(self.export_hint)

        self.export_runs = QListWidget()
        self.export_runs.setMaximumHeight(120)
        self.export_runs.itemDoubleClicked.connect(
            lambda it: self._open(it.data(Qt.UserRole)) if it.data(Qt.UserRole) else None)
        runs_box = QVBoxLayout()
        runs_box.addWidget(self.export_runs)
        crow = QHBoxLayout()
        self.export_cleanup_btn = QPushButton(tr("Clean up old safety copies…"))
        self.export_cleanup_btn.setToolTip(tr("Shows the safety copies the Grandfather-Father-Son scheme "
                                              "no longer needs – they are only deleted after you confirm."))
        self.export_cleanup_btn.clicked.connect(lambda: self._cleanup_exports())
        crow.addWidget(self.export_cleanup_btn)
        crow.addStretch()
        runs_box.addLayout(crow)
        lay.addWidget(_group(tr("Previous safety copies on this drive"), runs_box))

        self.start_export_btn = _big_button(tr("Start safety copy"))
        self.start_export_btn.clicked.connect(self._start_export)
        self._fill_export_sources()
        return w

    def _build_restore_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        row = QHBoxLayout()
        self.restore_set = QComboBox()
        self.restore_set.currentIndexChanged.connect(self._refresh_restore_runs)
        # not only what is found by itself: any folder, drive, network drive or Google Drive
        # (user request 2026-11-19)
        b = QPushButton(tr("Choose…"))
        menu = QMenu(b)
        menu.addAction(tr("On a drive or in a folder…"), self._browse_restore_set)
        menu.addAction(tr("On a network drive (NAS)…"), self._browse_restore_set)
        for key_, name in CLOUD_SERVICES:
            menu.addAction(name + "…", lambda k=key_: self._restore_from_cloud(k))
        b.setMenu(menu)
        row.addWidget(self.restore_set, 1)
        row.addWidget(b)
        lay.addWidget(_group(tr("Which safety copy"), row))
        self.restore_runs = QListWidget()
        lay.addWidget(_group(tr("Restore the state of which safety copy (newest = complete current state)"),
                             self.restore_runs), 1)
        row2 = QHBoxLayout()
        self.restore_dest = QLineEdit()
        self.restore_dest.setPlaceholderText(tr("new or empty folder"))
        b2 = QPushButton(tr("Browse…"))
        b2.clicked.connect(self._browse_restore_dest)
        row2.addWidget(self.restore_dest, 1)
        row2.addWidget(b2)
        lay.addWidget(_group(tr("Restore into"), row2))
        self.start_restore_btn = _big_button(tr("Start restore"))
        self.start_restore_btn.clicked.connect(self._start_restore)
        self._fill_restore_sets()
        return w

    def _choose_language(self, code):
        if not code or code == i18n.stored_choice(self.cfg):
            return
        i18n.store_choice(self.cfg, code)
        new, old = i18n.resolve(code), i18n.current()
        i18n.use(code)                      # ask in the language just picked
        title, text = tr("Language"), tr("The program shows %s after a restart. Restart now?", new.name)
        yes, no = tr("Restart now"), tr("Later")
        i18n.use(old.code)
        box = QMessageBox(QMessageBox.Question, title, text, parent=self)
        restart = box.addButton(yes, QMessageBox.AcceptRole)
        box.addButton(no, QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is restart and not self.busy and self.close():
            self._restart()

    def _build_settings_tab(self):
        w = QWidget()
        form = QFormLayout(w)
        page = QWidget()
        page_lay = QVBoxLayout(page)
        # Language (user request 2026-11-06): the same languages as VideoSpeedControl
        self.lang_combo = QComboBox()
        stored = i18n.stored_choice(self.cfg)
        self.lang_combo.addItem(tr("System language (%s)", i18n.resolve(i18n.SYSTEM).name), i18n.SYSTEM)
        for lang in i18n.languages():
            self.lang_combo.addItem(i18n.menu_name(lang), lang.code)
        idx = self.lang_combo.findData(stored)
        self.lang_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.lang_combo.currentIndexChanged.connect(lambda _i: self._choose_language(self.lang_combo.currentData()))
        form.addRow(tr("Language:"), self.lang_combo)
        # ADB: one status line; details behind ⓘ, rarely needed choices behind "Change…"
        self.adb_custom = self.cfg.get("adb_path", "")
        row = QHBoxLayout()
        self.adb_status = QLabel()
        self.adb_status.setTextFormat(Qt.RichText)
        self.adb_status.setWordWrap(True)
        self.adb_download_btn = QPushButton(tr("Download ADB…"))
        self.adb_download_btn.setToolTip(tr("Downloads Google's official ADB tool (about 10 MB) – one click, "
                                            "no installation, no admin rights."))
        self.adb_download_btn.clicked.connect(self._download_adb)
        info_btn = QToolButton()
        info_btn.setText("ⓘ")
        info_btn.setToolTip(tr("What is ADB?"))
        info_btn.setAutoRaise(True)
        info_btn.clicked.connect(self._adb_info)
        change = QToolButton()
        change.setText(tr("Change…"))
        change.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(change)
        menu.addAction(tr("Find ADB automatically (recommended)"), self._adb_auto)
        menu.addAction(tr("Use another adb program…"), self._browse_adb)
        menu.addAction(tr("Download the newest ADB from Google…"), self._download_adb)
        change.setMenu(menu)
        # status text above, buttons below: a long (translated) status may wrap freely
        row.addWidget(self.adb_download_btn)
        row.addWidget(info_btn)
        row.addWidget(change)
        row.addStretch()
        adb_box = QVBoxLayout()
        adb_box.addWidget(self.adb_status)
        adb_box.addLayout(row)
        form.addRow(tr("ADB (cable backups):"), adb_box)
        self._update_adb_hint()
        self.fsync_check = WrapCheck(tr("Force data onto the disk before verifying (safer, slightly slower)"))
        self.fsync_check.setChecked(bool(self.cfg.get("fsync", True)))
        form.addRow("", self.fsync_check)
        self.awake_check = WrapCheck(tr("Keep the computer awake during backup, import, safety "
                                        "copy and restore\n(no standby or shutdown while a job "
                                        "runs, the screen stays on; power settings stay unchanged)"))
        self.awake_check.setChecked(bool(self.cfg.get("keep_awake", True)))
        form.addRow("", self.awake_check)
        self.update_check = WrapCheck(tr("Check for a new version at start (once a day, asks GitHub – "
                                         "nothing about you or your backups is sent)"))
        self.update_check.setChecked(bool(self.cfg.get("update_check", True)))
        form.addRow("", self.update_check)
        # automatic updates (user request 2026-12-24)
        self.update_auto_check = WrapCheck(tr("Install new versions automatically (checked with the "
                                              "project's signature; only while no backup or other job "
                                              "runs – the program then restarts by itself)"))
        self.update_auto_check.setChecked(bool(self.cfg.get("update_auto", True)))
        self.update_auto_check.setEnabled(self.update_check.isChecked())
        self.update_check.toggled.connect(self.update_auto_check.setEnabled)
        form.addRow("", self.update_auto_check)
        self.buglog_check = WrapCheck(tr("Keep a bug and crash log on this computer (helps to find errors – "
                                         "nothing is sent)"))
        self.buglog_check.setChecked(bool(self.cfg.get("bug_log")))
        buglog_open = QPushButton(tr("Open the bug reports folder"))
        buglog_open.clicked.connect(self._open_bug_reports)
        buglog_row = QHBoxLayout()
        buglog_row.addWidget(self.buglog_check, 1)
        buglog_row.addWidget(buglog_open)
        form.addRow("", buglog_row)
        save = QPushButton(tr("Save settings"))
        save.clicked.connect(self._save_settings)
        form.addRow("", save)
        lab = QLabel(tr("Settings file: %s", config.config_path()))
        lab.setWordWrap(True)
        lab.setStyleSheet(f"color:{GRAY}")
        lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow("", lab)
        page_lay.addWidget(_group(tr("General"), w))
        # standard folders for new backups (user request 2026-11-10: DCIM/Camera unless changed)
        self.default_folders = FolderListEditor(tr(
            "Folders on the phone that a new backup starts with. Each backup can have its own folders "
            "(Manage backups → Backups)."))
        self.default_folders.set_folders(backuplist.default_folders(self.cfg))
        self.default_folders.changed.connect(self._default_folders_changed)
        self.default_folders.choose_requested.connect(
            lambda: self._pick_phone_folders(self.default_folders.folders(),
                                             lambda f: self.default_folders.set_folders(f, emit=True)))
        page_lay.addWidget(_group(tr("Standard folders for new backups"), self.default_folders))
        self.known_phones = KnownPhonesBox(self.cfg)
        page_lay.addWidget(_group(tr("Known phones"), self.known_phones))
        self.phone_app_group = _group(tr("Versions and phone app"), self._build_phone_app_box())
        page_lay.addWidget(self.phone_app_group)
        for i in range(page_lay.count()):          # as high as needed, the rest stays empty below
            page_lay.itemAt(i).widget().setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        page_lay.addStretch()
        return page

    def _default_folders_changed(self, folders):
        self.cfg["default_folders"] = list(folders)
        config.save(self.cfg)

    def _build_bottom(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(9, 0, 9, 9)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.hide()                         # only while a job runs
        self.progress_label = _OnlyWithText()        # no "Ready." (user request 2026-11-19)
        self.progress_label.setText("")
        self.progress_label.setWordWrap(True)
        self.progress_label.setTextFormat(Qt.RichText)
        self.progress_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        # room for 3 lines (progress, amount/speed, files now) so the panel does not jump
        self.progress_label.setMinimumHeight(self.progress_label.fontMetrics().lineSpacing() * 3 + 4)
        self.progress_label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(60)
        row = QHBoxLayout()
        self.cancel_btn = _OnlyWhenUsable(tr("Cancel"))
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)
        self.report_btn = _OnlyWhenUsable(tr("Open report"))
        self.report_btn.setEnabled(False)
        self.report_btn.clicked.connect(lambda: self._open(self.last_report))
        self.folder_btn = _OnlyWhenUsable(tr("Open backup folder"))
        self.folder_btn.setEnabled(False)
        self.folder_btn.clicked.connect(lambda: self._open(self.last_folder))
        row.addWidget(self.cancel_btn)
        row.addWidget(self.report_btn)
        row.addWidget(self.folder_btn)
        row.addStretch()
        lay.setContentsMargins(9, 6, 9, 6)
        lay.addWidget(self.progress)
        status = QHBoxLayout()
        self.backup_anim = BackupArrow()          # rising ring on the icon's arrow while a backup runs
        status.addWidget(self.backup_anim, 0, Qt.AlignTop)
        status.addWidget(self.progress_label, 1)
        lay.addLayout(status)
        # a job running in the background while the app is used (integrity check, user 2026-11-23):
        # its own line with its own Cancel
        self.bg_row = QWidget()
        bg = QHBoxLayout(self.bg_row)
        bg.setContentsMargins(0, 0, 0, 0)
        self.bg_label = QLabel()
        self.bg_label.setWordWrap(True)
        self.bg_label.setTextFormat(Qt.RichText)
        self.bg_cancel_btn = QPushButton(tr("Cancel"))
        self.bg_cancel_btn.clicked.connect(lambda: self.bg_cancel.set())
        bg.addWidget(self.bg_label, 1)
        bg.addWidget(self.bg_cancel_btn, 0, Qt.AlignTop)
        self.bg_row.hide()
        self.bg_cancel = threading.Event()
        lay.addWidget(self.bg_row)
        lay.addLayout(row)
        return w

    # ------------------------------------------------------------------ jobs
    def run_job(self, func, on_done, busy=True, awake=None, log_dir=None, quiet=False, disks=None):
        """awake = name of a long job ("Backup", ...): the computer is kept from sleeping meanwhile.
        log_dir = the backup folder the job works on: its job log goes into <log_dir>/Logs.
        disks = folders on the drives the job writes to: kept from switching off (default: log_dir)."""
        if busy:
            self._set_busy(True, quiet)
        if awake:                       # long job: summary + log file at the end
            self._job = {"name": awake, "t0": time.monotonic(), "started": time.time(), "log_dir": log_dir,
                         "log_from": len(self.log.toPlainText().split("\n")) if self.log.toPlainText() else 0}
            ui.last_transfer = None
        if awake == N_("Backup"):
            self.backup_anim.start()
        keep = awake is not None and bool(self.cfg.get("keep_awake", True))
        if keep:
            windows_block_shutdown(self.winId(), True)

        def wrapper():
            try:
                # Entered in the worker thread: on Windows the execution state is per thread.
                with KeepAwake(awake or "", enabled=keep,
                               disks=disks if disks is not None else [log_dir] if log_dir else None) as ka:
                    if keep:
                        (ui.info if ka.active else ui.warn)(ka.message())
                    res, err = func(), None
            except Exception:  # noqa: BLE001
                res, err = None, traceback.format_exc()
            self.bridge.done.emit(on_done, res, err, busy)

        self.executor.submit(wrapper)

    def _on_done(self, on_done, res, err, busy):
        self.backup_anim.stop()
        if busy:
            self._set_busy(False)
            QTimer.singleShot(0, self._scan_drives)    # what the job changed on the drives
        windows_block_shutdown(self.winId(), False)
        if err:
            self.connecting = False
            self._end_conn_steps()                    # never stuck on "wait for it"
            last = err.strip().splitlines()[-1]
            if last.startswith("phonebackup.sources.MtpStalled: "):   # plain words, no class name
                last = last.split(": ", 1)[1]
            self._on_log("error", err)
            log = self._save_job_log(tr("stopped with an error")) if getattr(self, "_job", None) else None
            if getattr(self, "_switched_to", None) is not None:
                self.source, self._switched_to = self._switched_to, None
            if self._auto_mode:                 # automatic backup: no window, the log says it
                self._auto_mode = False
                self._set_phone_status(tr("Automatic backup stopped: %s", last), ORANGE)
                self._job = None
                return
            box = QMessageBox(QMessageBox.Critical, APP_NAME, tr("Something went wrong:") + f"\n\n{last}"
                              + ("\n\n" + tr("Time: %s", self._job_time()) + "\n" + tr("Log file: %s", log)
                                 if log else ""), parent=self)
            open_btn = box.addButton(tr("Open log file"), QMessageBox.AcceptRole) if log else None
            box.addButton(QMessageBox.Close)
            box.exec()
            if open_btn is not None and box.clickedButton() is open_btn:
                self._open(log)
            self._job = None
        elif on_done:
            on_done(res)
        if self._close_when_idle and not self.busy:
            self.close()

    def _set_busy(self, busy, quiet=False):
        """quiet: a short job the status line at the top explains already (connecting the phone):
        no progress bar and no "Working …" at the bottom (user 2026-11-19)."""
        self.busy = busy
        # while a job runs the pages can still be scrolled – only clicks and typing are held back
        # (user 2026-12-24: during an import nothing could be scrolled; setEnabled(False) also
        # switched off the scroll bars and the mouse wheel)
        if busy and getattr(self, "_busy_filter", None) is None:
            self._busy_filter = _BusyFilter(self.pages)
            QApplication.instance().installEventFilter(self._busy_filter)
        elif not busy and getattr(self, "_busy_filter", None) is not None:
            QApplication.instance().removeEventFilter(self._busy_filter)
            self._busy_filter = None
        if busy:
            self.pages.setCursor(Qt.BusyCursor)    # a click does nothing now: the pointer says why
        else:
            self.pages.unsetCursor()
        self.cancel_btn.setEnabled(busy)
        self.progress.setVisible(busy and not quiet)
        if not busy and self.progress_label.text() == tr("Working …"):
            self.progress_label.setText("")       # nothing was reported: no "Working …" left behind
        elif not busy and getattr(self, "_progress_shown", False):
            # only "Finished" and the number of files – no "0 to go", no "0 s left", no file lines
            # any more (user 2026-11-23 + 2026-12-14)
            done, total = getattr(self, "_progress_files", (0, 0))
            files = (trp("%s file", "%s files", done, f"{done:,}") if done >= total else
                     trp("%s of %s file", "%s of %s files", total, f"{done:,}", f"{total:,}"))
            self.progress_label.setText(f"<b>{html.escape(tr('Finished'))}</b> – " + files)
        self._progress_shown = False
        if busy:
            self.cancel_event.clear()
            self.progress.setValue(0)
            self.progress_label.setText("" if quiet else tr("Working …"))
        if hasattr(self, "backup_phone_hint"):     # no hint below Manage backups while a job runs
            self._update_backup_hints()

    def _cancel(self):
        self.cancel_event.set()
        self.cancel_btn.setEnabled(False)
        self.progress_label.setText(tr("Cancelling after the current file …"))

    # ------------------------------------------------------------------ ui handler targets
    def answer(self, kind, args):
        if kind == "text":
            prompt, default = args
            text, ok = QInputDialog.getText(self, APP_NAME, prompt, text=default or "")
            return text if ok and text else (default or "")
        if kind == "yesno":
            prompt, default = args
            btn = QMessageBox.question(self, APP_NAME, prompt, QMessageBox.Yes | QMessageBox.No,
                                       QMessageBox.Yes if default else QMessageBox.No)
            return btn == QMessageBox.Yes
        if kind == "choose":
            prompt, options, default = args
            item, ok = QInputDialog.getItem(self, APP_NAME, prompt, [str(o) for o in options],
                                            max(0, (default or 1) - 1), False)
            return [str(o) for o in options].index(item) if ok else max(0, (default or 1) - 1)
        if kind == "dir":
            return QFileDialog.getExistingDirectory(self, args[0], str(Path.home())) or ""
        if kind == "install":                 # installing on the phone: always asked, clearly
            title, text, details, never_key = args
            # only out of the task bar – a maximized window stays maximized (user 2026-12-24, Windows:
            # updating the phone app from the settings made it a small window)
            self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
            self.raise_()
            self.activateWindow()
            d = html.escape(details).replace("\n", "<br>")
            # the headings in bold – English or in the chosen language (the text comes translated)
            from .companion import INSTALL_HEADINGS
            for head in INSTALL_HEADINGS:
                for h in dict.fromkeys((html.escape(tr(head)), html.escape(head))):
                    if h in d:
                        d = d.replace(h, f"<b>{h}</b>")
                        break
            choices = [("yes", tr("Install on the phone"))]
            # user decision 2026-11-10: the phone app may be kept up to date without asking again
            if never_key:
                choices.append(("auto", tr("Install and update automatically from now on for this phone")))
            # declining is always possible – the backup over the cable then runs without the app
            choices.append(("no", tr("No – back up without the app")))
            if never_key:
                choices.append(("never", tr("Never ask for this phone")))
            box = InstallAskDialog(self, title, text, d, choices, "no")
            box.exec()
            if box.choice == "auto":
                lst = self.cfg.setdefault("companion_auto", [])
                if never_key not in lst:
                    lst.append(never_key)
                    config.save(self.cfg)
                ui.info(tr("The phone app is updated automatically on this phone from now on (Program "
                           "settings → “Ask again before updating the phone app” undoes it)."))
                return True
            if box.choice == "never":
                lst = self.cfg.setdefault("companion_never", [])
                if never_key not in lst:
                    lst.append(never_key)
                    config.save(self.cfg)
                ui.info(tr("The phone app will not be offered for this phone again (Program settings → "
                           "“Install / update over USB cable…” still works)."))
            return box.choice == "yes"
        return None

    def _on_request(self, req):
        try:
            req.result = self.answer(req.kind, req.args)
        finally:
            req.event.set()

    def _on_log(self, level, text):
        esc = html.escape(text).replace("\n", "<br>")
        if level == "title":
            self.log.append(f"<br><b>{esc}</b>")
            return
        color = {"ok": GREEN, "warn": ORANGE, "error": RED}.get(level)
        self.log.append(f"<span style='color:{color};font-weight:600'>{esc}</span>" if color else esc)

    def _on_progress(self, d):
        if d.get("channel") == "background":
            self._on_bg_progress(d)
            return
        tb = d["total_bytes"] or 0
        pct = d.get("percent", 100.0 * d["bytes"] / tb if tb else 100.0)
        self.progress.setValue(int(10 * pct))
        to_go = d.get("to_go", d["total_files"] - d["files"])
        self._progress_files = (d["files"], d["total_files"])
        line = (f"<b>{tr('%.1f %%', pct)}</b>  –  "
                + trp("%s of %s file done", "%s of %s files done", d["total_files"],
                      f"{d['files']:,}", f"{d['total_files']:,}")
                + ", <b>" + tr("%s to go", f"{to_go:,}") + "</b><br>"
                + ((tr("%s of %s", ui.human_size(d["bytes"]), ui.human_size(tb)) + "  ·  "
                    + f"<b>{ui.human_size(d['speed'])}/s</b>  ·  ") if tb else "")   # files only: no 0 B
                + (tr("about %s left", ui.human_duration(d["eta"])) if d.get("eta") is not None
                   else tr("working out the time left …")))
        active = d.get("active") or ([d["current"]] if d.get("current") else [])
        if d.get("status"):                  # the check after a file, waiting for the phone (2026-12-13)
            line += f"<br><span style='color:{ORANGE}'>{html.escape(d['status'])}</span>"
        elif d.get("lines"):                 # several drives at the same time: one line each (2026-11-23)
            line += "".join(f"<br><span style='color:{GRAY}'>{html.escape(x)}</span>" for x in d["lines"])
        elif active:
            short = [a if len(a) <= 40 else a[:24] + "…" + a[-14:] for a in active[:4]]
            names = ", ".join(html.escape(a) for a in short) + (" …" if len(active) > 4 else "")
            line += f"<br><span style='color:{GRAY}'>{tr('Now: %s', names)}</span>"
        self.progress_label.setText(line)
        self._progress_shown = True

    def run_background(self, title, func, on_done):
        """A long job while the app stays usable (user 2026-11-23): its own thread, its own line at
        the bottom with Cancel (func gets the cancel event). One at a time. Returns False if one
        is already running."""
        from concurrent.futures import ThreadPoolExecutor
        if getattr(self, "_bg_running", False):
            QMessageBox.information(self, tr("Job running"), tr("“%s” is still running in the background – wait for it "
                                                       "or cancel it at the bottom.", self.bg_title))
            return False
        self._bg_running = True
        self.bg_title = title
        self.bg_cancel.clear()
        self.bg_label.setText(f"<b>{html.escape(title)}</b> – {html.escape(tr('starting …'))}")
        self.bg_row.show()
        if getattr(self, "_bg_pool", None) is None:
            self._bg_pool = ThreadPoolExecutor(max_workers=1)
        cancel = self.bg_cancel

        def run():
            try:
                res, err = func(cancel), None
            except Exception:  # noqa: BLE001
                res, err = None, traceback.format_exc()
            self.bridge.bg_done.emit(on_done, res, err)
        self._bg_pool.submit(run)
        return True

    def _on_bg_done(self, on_done, res, err):
        self._bg_running = False
        self.bg_row.hide()
        if err:
            self._on_log("error", err)
            QMessageBox.warning(self, self.bg_title, tr("Stopped with an error:") + "\n\n" + err.strip().splitlines()[-1])
        elif on_done:
            on_done(res)
        QTimer.singleShot(0, self._scan_drives)

    def _on_bg_progress(self, d):
        """The background job's line: what, percent, files, time left, the file now."""
        pct = d.get("percent", 100.0)
        what = getattr(self, "bg_title", "")
        active = d.get("active") or ([d["current"]] if d.get("current") else [])
        now = active[0] if active else ""
        if len(now) > 60:
            now = now[:30] + "…" + now[-28:]
        self.bg_label.setText(
            f"<b>{html.escape(what)}</b> – {html.escape(tr('in the background'))}: "
            f"<b>{tr('%.1f %%', pct)}</b>  –  "
            + trp("%s of %s file", "%s of %s files", d["total_files"], f"{d['files']:,}", f"{d['total_files']:,}")
            + "  ·  " + tr("about %s left", ui.human_duration(d["eta"]))
            + ("".join(f"<br><span style='color:{GRAY}'>{html.escape(x)}</span>" for x in d["lines"])
               if d.get("lines") else
               f"<br><span style='color:{GRAY}'>{html.escape(tr('Now: %s', now))}</span>" if now else ""))
        self.bg_row.show()

    # ------------------------------------------------------------------ phone
    # ---- while connecting: what is happening now + "wait for it" (user request 2026-11-17)
    def _conn_step(self, step):
        """Show a connection step (main thread; from a worker: self.bridge.conn_step.emit(text))."""
        if getattr(self, "_step_t0", None) is None:
            self._step_t0 = time.monotonic()
            if not hasattr(self, "_step_timer"):
                self._step_timer = QTimer(self)
                self._step_timer.timeout.connect(self._show_conn_step)
            self._step_timer.start(1000)
        self._step_text = step
        self._show_conn_step()

    def _show_conn_step(self):
        if getattr(self, "_step_t0", None) is None:
            return
        src = self.source
        phone = (f"{getattr(src, 'manufacturer', '')} {src.device_name or ''}".strip()
                 if src is not None else "") or tr("the phone")
        secs = int(time.monotonic() - self._step_t0)
        head = tr("Connecting to %s – wait for it …", phone)
        detail = tr("Now: %s", self._step_text) + f"   ({secs} s)"
        for banner in (self.phone_status, self.home_status):
            banner.show_level("possible", head, detail)

    def _on_backup_conn(self, src):
        """A running backup changed its connection (src) or lost it (None): the status always says
        how the phone is connected right now (user 2026-12-24: "connecting" stayed after the cable
        was plugged in again)."""
        self._lost_shown = src is None and self.busy
        if not self.busy:
            return
        if src is None:
            self._step_t0 = None
            if hasattr(self, "_step_timer"):
                self._step_timer.stop()
            head = tr("Connection lost – the backup waits")
            text = tr("Plug the cable in again or keep the phone in the Wi-Fi – the backup continues by itself.")
            for banner in (self.phone_status, self.home_status):
                banner.show_level("possible", head, text)
            return
        self.source = src
        self._set_phone_status(self._conn_subtitle(src), GREEN)

    def _end_conn_steps(self):
        """Back to the normal status (the last one set)."""
        if getattr(self, "_step_t0", None) is None:
            return
        self._step_t0 = None
        self._step_timer.stop()
        last = getattr(self, "_last_status", None)
        if last:
            self._set_phone_status(*last)

    def _set_phone_status(self, text, color, searching=False):
        """searching=True: the program is looking for / connecting to the phone (headline
        "Searching …") – a flag, so the (translated) text is never compared. Ends the
        connection steps shown by _conn_step."""
        self._no_phone_shown = text == self._no_phone_text()
        if self._no_phone_shown and self._presence_pending():
            text = tr("Looking for a phone …")        # until the first search for nearby phones is done
        self._last_status = (text, color, searching)
        if getattr(self, "_step_t0", None) is not None:
            self._step_t0 = None
            self._step_timer.stop()
        level, head = self._conn_level(color)
        if level in ("fast", "slow"):
            # connected: ONLY what connection it is and whether the transfer is verified – whatever
            # was passed (user request 2026-11-23, asked three times)
            text = self._conn_subtitle(self.source)
            extra = getattr(self, "_extra_lanes", None) if self.busy else None
            if extra:                          # parallel mode: the other connection(s) too
                text += "\n" + tr("Also copying over %s at the same time.",
                                   ", ".join(tr(getattr(x, "kind", "")) for x in extra))
        if level == "none" and not paired_phones(self.cfg) and not lastbackup.phones(self.cfg):
            text = tr("First time? Plug the phone in with the USB cable, unlock it and choose “File transfer” "
                      "– the program connects by itself.")   # first run ever: the one thing to do
        for banner in (self.phone_status, self.home_status):
            banner.show_level(level, head, text)
        self._update_home()
        if hasattr(self, "versions_label"):
            self._update_versions()           # the connected phone's app version (or none)
        self._update_conn_hints()

    @staticmethod
    def _conn_subtitle(src):
        """"Connected via ADB (verified data transfer)" – verified: the phone hashes every file
        (SHA-256) and the computer compares; file transfer (MTP) cannot do that."""
        if isinstance(src, AdbSource):
            return (tr("Connected via ADB over Wi-Fi (verified data transfer)") if src.wireless
                    else tr("Connected via ADB (verified data transfer)"))
        if isinstance(src, CompanionSource):        # the phone app's own encrypted connection (TLS)
            return tr("Connected via the phone app's TLS connection (verified data transfer)")
        if getattr(src, "supports_phone_hash", False):
            return tr("Connected via %s (verified data transfer)", tr(getattr(src, "kind", "")))
        return tr("Connected via file transfer (MTP) (data transfer not verified)")

    def _conn_level(self, color):
        """(level, headline): fast = USB cable with debugging; slow = any other connection;
        possible = a phone is there or being connected, but not ready yet; none = nothing."""
        src = self.source
        if src is not None:
            phone = f"{getattr(src, 'manufacturer', '')} {src.device_name or ''}".strip() or tr("Phone")
            key = adbsetup.source_key(src)
            conn = tr(CONN_SHORT[key]) if key in CONN_SHORT else tr(getattr(src, "kind", ""))
            if isinstance(src, AdbSource) and not src.wireless:
                return "fast", tr("Fast connection established: %s · %s", phone, conn)
            return "slow", tr("Connected (slower connection): %s · %s", phone, conn)
        # not connected is not connected (user 2026-11-20): the headline stays "No phone connected"
        # while the program connects or the phone needs something – the line below says what
        if color == ORANGE and not self.connecting:
            return "possible", tr("No phone connected")
        return "none", tr("No phone connected")

    # ------------------------------------------------------------------ start screen
    def _connected_phone(self):
        src = self.source
        return (src.device_name or "") if src is not None else ""

    def _phone_row(self, key):
        """One phone on the start screen: name, last backup, phone model, "Update backup" (user request
        2026-11-17: nothing more – why the button cannot be used yet is in its tooltip)."""
        w = QWidget()
        w.setObjectName("phoneRow")
        w.setStyleSheet(theme.card_css("phoneRow"))
        g = QHBoxLayout(w)
        theme.bar_margins(g, 9, 9, 9, 9)
        text = QVBoxLayout()
        w.title = QLabel()
        w.title.setStyleSheet("font-size:16px;font-weight:600")
        w.info = QLabel()
        w.model = QLabel()
        for x in (w.info, w.model):
            x.setStyleSheet(f"color:{GRAY}")
        w.nearby = QLabel()                 # "Nearby – 23 new photos and videos …" (2026-11-20)
        w.nearby.setStyleSheet(f"color:{GREEN};font-weight:600")
        w.nearby.hide()
        # the drives of the last backup are not there (user request 2026-11-23): said on the start
        # screen, a click shows which drives they were
        w.nodrive = QLabel()
        w.nodrive.setTextFormat(Qt.RichText)
        # all drives missing → all of them; some missing → only those (user 2026-12-24)
        w.nodrive.linkActivated.connect(lambda _l, k=key: self._show_missing_drives(
            k, self._missing_drives(k, (self.cfg.get("phones") or {}).get(k)) or None))
        w.nodrive.hide()
        # Auto backup under the name: switch, "?" and one block per requirement (user request 2026-11-23)
        from .gui_auto import AutoBackupRow
        w.auto = AutoBackupRow()
        w.auto.toggled.connect(lambda on, k=key: self._auto_switched(k, on))
        text.addWidget(w.title)
        text.addWidget(w.auto)
        for x in (w.info, w.model, w.nearby, w.nodrive):
            text.addWidget(x)
        # outdated phone app → shown right here with an update button (user request 2026-11-17)
        w.app_update = AppUpdateBox()
        w.app_update.clicked.connect(lambda: self._app_update_clicked(w.app_update))
        text.addWidget(w.app_update)
        w.button = _big_button(tr("Update backup"))
        w.button.clicked.connect(lambda _c=False, k=key: self._update_latest(k))
        g.addLayout(text, 1)
        g.addWidget(w.button, 0, Qt.AlignVCenter)
        return w

    def _update_home(self):
        if hasattr(self, "conn_overview"):
            self.conn_overview.set_active(adbsetup.source_key(self.source) if self.source else None)
        if hasattr(self, "overview_app_update"):            # Manage backups → Overview: phone app box
            b = self._current_backup()
            if b is None:
                self.overview_app_update.hide()
            else:
                self._fill_app_update(self.overview_app_update, *self._overview_phone_names(b))
        if not hasattr(self, "phone_rows"):
            return
        self.connect_phone_btn.setVisible(self.source is None)      # only while no phone is there
        entries = lastbackup.phones(self.cfg)
        keys = [backup_parent_name(e["phone"], e.get("owner", "")) for e in entries]
        # rebuild the rows – also at the very first start (no phones: the hint must appear, UI test 2026-11-23)
        if list(self._phone_widgets) != keys or (not keys and self.phone_rows.count() == 0):
            while self.phone_rows.count():
                it = self.phone_rows.takeAt(0)
                if it.widget():
                    it.widget().deleteLater()
            self._phone_widgets = {k: self._phone_row(k) for k in keys}
            for k in keys:
                self.phone_rows.addWidget(self._phone_widgets[k])
            if not keys:
                lab = QLabel(tr("No backup yet. Click “New backup…”: choose how the phone is connected, "
                                "which folders and which drives."))
                lab.setWordWrap(True)
                lab.setStyleSheet(f"color:{GRAY}")
                self.phone_rows.addWidget(lab)
        connected = self._connected_phone()
        for key, e in zip(keys, entries):
            w = self._phone_widgets[key]
            w.title.setText(lastbackup.title(e))
            when = e.get("when", "").replace("T", " ") or tr("unknown")
            status = e.get("status", "")
            note = "" if not status or status.startswith("COMPLETED") else f" – {_status_text(status).lower()}"
            w.info.setText(tr("Last backup %s%s", when, note))
            names = [n for n in (e.get("phone"), e.get("model")) if n]
            model = tr("Phone model: %s", e.get("model") or e.get("phone", ""))
            version, old, _one = self._phone_app_state(*names)   # app version next to the model (2026-11-17)
            if version:
                model += "   ·   " + tr("Phone app: %s", version)
                if old and version == COMPANION_VERSION:
                    model += " " + tr("(older build)")
            elif paired_for(self.cfg, *names) is not None:
                model += "   ·   " + tr("Phone app: version not known yet")
            w.model.setText(model)
            self._fill_app_update(w.app_update, *names)
            attached = ()
            if not any(os.path.isdir(d) for d in e["destinations"]):
                try:
                    attached = {d["label"] for d in detect_unmounted()}
                except Exception:  # noqa: BLE001
                    attached = ()
            ok, hint = lastbackup.check(e, connected, attached_labels=attached)
            missing = not self._drives_there(key, e, attached)
            w.auto.update_state(self._auto_reqs(key, e, not missing),
                                bool(backuplist.profile(self.cfg, key).get("auto")))
            gone = [] if missing else self._missing_drives(key, e, attached)
            all_dests = self._backup_drives(key, e)
            if missing:
                w.nodrive.setText(f'<span style="color:{ORANGE};font-weight:600">'
                                  + html.escape(tr("Backup drives not available")) + "</span> – "
                                  + f'<a href="drives">{html.escape(tr("show which"))}</a>')
            elif gone:          # the last backup went to more drives than are there now (user 2026-12-24)
                w.nodrive.setText(f'<span style="color:{ORANGE};font-weight:600">'
                                  + html.escape(tr("Only %d of %d backup drives connected",
                                                   len(all_dests) - len(gone), len(all_dests)))
                                  + "</span> – " + f'<a href="drives">{html.escape(tr("show which"))}</a>')
            w.nodrive.setVisible(missing or bool(gone))
            if not connected:
                hint += " " + tr("Fastest: open “My Mobile Media Backup” on the phone, switch on “Allow backup”"
                                 " and plug in the USB cable (or over the Wi-Fi).")
            # clickable also without a drive: the click explains / lets you choose one (user request
            # 2026-11-19) – but only with the phone there (user 2026-12-14: grey until it is connected)
            w.button.setToolTip(tr("Same phone, folders and drives as last time – only new photos and "
                                   "videos are copied.") + "\n\n" + hint)
        self._fill_phone_rows()

    def _update_auto_blocks(self):
        """Only the Auto backup blocks and their "Next step" line of each phone row – cheap, also while
        a backup runs (no drive search)."""
        for key, w in getattr(self, "_phone_widgets", {}).items():
            e = (self.cfg.get("phones") or {}).get(key)
            if e is None or not hasattr(w, "auto"):
                continue
            there = any(os.path.isdir(d) for d in self._backup_drives(key, e))
            w.auto.update_state(self._auto_reqs(key, e, there),
                                bool(backuplist.profile(self.cfg, key).get("auto")))

    def _on_phone_modes(self, src, info):
        """The connected phone app's settings, read again by the poller (2026-12-24)."""
        if src is not self.source:
            return
        for name in ("auto_backup", "unrestricted", "home_wifi"):
            if name in info and hasattr(src, name):
                setattr(src, name, info[name])
        link = getattr(src, "link", None)
        if link is not None:
            link.auto_backup = bool(info["auto_backup"])
        sk = phonelink.state_key(src.device_name or "", info.get("phone_id")
                                 or (getattr(src, "entry", None) or getattr(link, "entry", None) or {}).get("phone_id"))
        presence.note_auto(self.cfg, sk, bool(info["auto_backup"]))
        presence.note_modes(self.cfg, sk, allow=bool(info["auto_backup"]),
                            homes=int(info.get("home_wifi") or 0) if "home_wifi" in info else None,
                            unrestricted=bool(info.get("unrestricted")) if "home_wifi" in info else None)
        self._update_auto_blocks()

    def _update_latest(self, key, folders_once=None):
        """"Update backup" of one backup: its standard folders (or `folders_once`) and its drives,
        then the normal checks. Also for backups only found on a drive (no phone list entry)."""
        self._follow_drives(force=True)  # the drives where they are now (user request 2026-11-23)
        e = (self.cfg.get("phones") or {}).get(key)
        if e is not None:
            phone, owner, copies = e["phone"], e.get("owner", ""), []
        else:
            copies = self._backup_sets().get(key, [])
            if not copies:
                return
            phone, owner = Path(copies[0]).name, Path(copies[0]).parent.name
        dests = backuplist.drives(self.cfg, key, e, copies)
        dests = self._update_ready(key, e, phone, owner, dests)
        if dests is None:
            return
        known = self.cfg.get("destinations", [])
        for d in dests:
            if d not in known:
                known.append(d)
        self.cfg["destinations"] = known
        self.cfg["selected_destinations"] = list(dests)
        self.owner_edit.setText(owner)        # also empty: no owner left over from another backup
        self.phone_edit.setText(phone)
        self._auto_phone_name = ""
        if key not in self.cfg.get("backup_profiles", {}):   # backups found on a drive: folders unknown
            backuplist.save_profile(self.cfg, key, folders=(e or {}).get("folders") or backuplist.default_folders(self.cfg),
                                    keep_structure=bool((e or {}).get("keep_structure", False)))
        config.save(self.cfg)
        self._load_profile()
        self.dest_list.rebuild()
        self._start_backup(folders_once=folders_once)

    def _backup_drives(self, key, e):
        """The drives (destination folders) of the last backup of `key`."""
        out = []
        for d in list((e or {}).get("destinations") or []) + list(backuplist.profile(self.cfg, key).get("destinations") or []):
            if d not in out:
                out.append(d)
        return out

    def _drives_there(self, key, e, attached=None):
        """At least one drive of the last backup is there (or plugged in and mounted by the backup)."""
        dests = self._backup_drives(key, e)
        if any(os.path.isdir(d) for d in dests):
            return True
        if attached is None:
            try:
                attached = {d["label"] for d in detect_unmounted()}
            except Exception:  # noqa: BLE001
                attached = set()
        return any(lastbackup._label(d) in attached for d in dests)

    def _missing_drives(self, key, e, attached=None):
        """The drives of the last backup of `key` that are not there now (neither mounted nor plugged
        in) – [] when all are there."""
        dests = self._backup_drives(key, e)
        gone = [d for d in dests if not os.path.isdir(d)]
        if gone and attached is None:
            try:
                attached = {d["label"] for d in detect_unmounted()}
            except Exception:  # noqa: BLE001
                attached = set()
        return [d for d in gone if lastbackup._label(d) not in (attached or ())]

    def _show_missing_drives(self, key, dests=None):
        """The drives of the last backup are not available: which ones, and what to do (user request
        2026-11-23 – instead of searching other folders)."""
        e = (self.cfg.get("phones") or {}).get(key)
        dests = list(dests) if dests else self._backup_drives(key, e)
        text = tr("The backup drives of the last backup are not available:") + "\n\n" + \
            ("\n".join(f"• {d}" for d in dests) or tr("none")) + "\n\n" + \
            tr("Plug the drives in, then click “Update backup” again.")
        if any("veracrypt" in d.lower() for d in dests):
            text += "\n\n" + tr("The backup drives are VeraCrypt volumes: open them in VeraCrypt first.")
        box = QMessageBox(QMessageBox.Information, tr("Backup drives not available"), text, parent=self)
        manage = box.addButton(tr("Destination drives…"), QMessageBox.ActionRole)
        box.setEscapeButton(box.addButton(QMessageBox.Ok))   # X / Esc close it (2026-12-14)
        box.exec()
        if box.clickedButton() is manage:
            self._open_backup_drives(key)

    def _open_backup_drives(self, key):
        """Manage backups → this backup → "Destination drives"."""
        self._open_manage_backups()
        tree = self.backups_tree
        for i in range(tree.topLevelItemCount()):
            it = tree.topLevelItem(i)
            if it.data(0, Qt.UserRole) == key:
                tree.clearSelection()
                it.setSelected(True)
                tree.setCurrentItem(it)
                break
        for i in range(self.backup_tabs.count()):
            if self.backup_tabs.tabText(i) == tr("Destination drives"):
                self.backup_tabs.setCurrentIndex(i)

    def _phone_roots(self):
        """Folders that ARE the connected phone (file transfer / a phone folder)."""
        root = getattr(self.source, "root", None)
        return [str(root)] if root else []

    def _dest_problem(self, path, others):
        """Why `path` cannot be a backup / safety-copy destination ("" = fine) – user decision
        2026-11-23: the phone itself, a folder inside a backup, a second folder on the same drive."""
        from . import destcheck
        return destcheck.problem(path, others, [r for r, _f in detect_drives()], self._phone_roots())

    def _update_ready(self, key, e, phone, owner, dests):
        """Before "Update backup": the right phone connected? A backup drive there? Says what is
        missing and offers the way out; returns the destinations to use (None = not now)."""
        connected = self._connected_phone()
        if not connected and self.source is None:
            near = self._nearby_for(e) if e is not None else None
            if near is not None:                 # one click (user request 2026-11-20): no window
                self._one_click_start(key, near)
                return None
        if not connected and e is not None and paired_for(self.cfg, e.get("phone"), e.get("model")) is not None:
            # the phone app checks in by itself (battery-saving, 2026-11-23): the wish is kept and the
            # backup starts at its next check-in
            self._wanted[key] = time.time()
            box = QMessageBox(QMessageBox.Information, tr("Update backup"), tr(
                "The backup starts when %s checks in next: when it joins your home Wi-Fi, when it is "
                "charging, or within 30 minutes. At once: open the app on the phone – or plug in the "
                "USB cable.", phone), parent=self)
            conn = box.addButton(tr("Connect phone…"), QMessageBox.ActionRole)
            box.setEscapeButton(box.addButton(QMessageBox.Ok))   # X / Esc close it (2026-12-14)
            box.exec()
            if box.clickedButton() is conn:
                self._connect_phone_dialog()
            return None
        if not connected:
            box = QMessageBox(QMessageBox.Information, tr("Update backup"),
                              tr("Connect %s first.", phone), parent=self)
            conn = box.addButton(tr("Connect phone…"), QMessageBox.AcceptRole)
            box.addButton(QMessageBox.Cancel)
            box.exec()
            if box.clickedButton() is conn:
                self._connect_phone_dialog()
            return None
        if e is not None and not self._auto_same(connected, e):     # "Google Pixel 10 Pro" = "Pixel 10 Pro"
            QMessageBox.information(self, tr("Update backup"), tr(
                "The connected phone is a %s, the last backup was of a %s – use “New backup” for this "
                "phone.", connected, e["phone"]))
            return None
        try:
            attached = {d["label"] for d in detect_unmounted()}
        except Exception:  # noqa: BLE001
            attached = set()
        if any(os.path.isdir(d) or lastbackup._label(d) in attached for d in dests):
            gone = [d for d in dests if not (os.path.isdir(d) or lastbackup._label(d) in attached)]
            if gone and not (self._auto_mode or getattr(self, "_one_click", False)):
                # the last backup went to more drives than are there now: say so (user 2026-12-24)
                box = QMessageBox(QMessageBox.Question, tr("Update backup"), tr(
                    "The last backup went to %d backup drives. Not connected now:", len(dests)) + "\n\n" + "\n".join(f"• {d}" for d in gone) + "\n\n" + tr(
                    "Back up to the connected drive only? The missing drive gets the new photos and "
                    "videos at a later backup when it is connected again."), parent=self)
                go = box.addButton(tr("Back up to the connected drive"), QMessageBox.AcceptRole)
                box.setEscapeButton(box.addButton(QMessageBox.Cancel))
                box.exec()
                if box.clickedButton() is not go:
                    return None
            return dests
        # no search for backup folders here (user request 2026-11-23: only "Add drive…" and
        # "Integrate folders…" look for them) – say which drives are missing
        self._show_missing_drives(key, dests)
        return None

    # ------------------------------------------------------------------ connection settings
    def _parallel_changed(self, on):
        self.cfg["parallel_connections"] = bool(on)
        config.save(self.cfg)

    def _debug_off_changed(self, on):
        self.cfg["debugging_off_after"] = bool(on)
        config.save(self.cfg)

    def _conn_advanced_changed(self, on):
        self.cfg["conn_advanced"] = bool(on)
        config.save(self.cfg)
        self.conn_advanced.setVisible(bool(on))

    def _phone_entries(self):
        """Earlier backups of the phone in "Smartphone name" (start screen entries): the one of
        this owner if there is one, else - no owner typed - those of every owner."""
        phone, owner = self.phone_edit.text().strip(), self.owner_edit.text().strip()
        if not phone:
            return []
        phones = self.cfg.get("phones") or {}
        if owner:
            e = phones.get(backup_parent_name(phone, owner))
            return [e] if e else []
        return [e for e in phones.values()
                if phone.casefold() in (e.get("phone", "").casefold(), e.get("model", "").casefold())]

    def _apply_dest_filter(self):
        """Backup destinations (user request 2026-11-07): only the drives used before with this
        phone; a phone without a backup starts with an empty list ("Add drive…")."""
        dests = []
        # a NEW backup starts with an empty list (user decision 2026-11-23); only when owner AND phone
        # name an existing backup (= it is that backup) its drives are shown
        if self.owner_edit.text().strip():
            for e in self._phone_entries():
                dests += [d for d in e.get("destinations", []) if d not in dests]
        self.dest_list.show_only(dests)
        self._update_preview()

    def _update_conn_hints(self):
        """Below the status: how to get the fastest connection (user request 2026-11-07). A phone
        without a backup yet: suggest the cable; no USB debugging: say how much faster it is."""
        if not hasattr(self, "conn_hint"):
            return
        src = getattr(self, "source", None)
        first = not self._phone_entries()
        text, guide, mtp = "", False, False
        if src is not None and isinstance(src, AdbSource) and not src.wireless:
            pass                                        # USB debugging on the cable: the fastest
        elif src is None and self._cable_no_debug:
            text = tr("%s is on the USB cable, but USB debugging is off. With USB debugging the "
                      "data transfer is much faster (up to 50 MB/s instead of 10–20 MB/s) and every "
                      "file is checked on the phone.", self._cable_no_debug)
            guide = mtp = True
        elif src is None:
            if first:
                text = tr("Tip for the first backup: connect the phone with a USB cable and switch on "
                          "USB debugging once – the first backup copies all photos and videos, and "
                          "the cable is by far the fastest way.")
                guide = True
        else:                       # connected the slower way: the box says "Recommended: … USB cable"
            text, guide = "", False
        self.conn_hint.setText(html.escape(text))
        self.conn_hint.setVisible(bool(text))
        self.hint_guide_btn.setVisible(guide)
        self.hint_mtp_btn.setVisible(mtp)

    def _show_usb_guide(self):
        model = self._connected_phone() or self.phone_edit.text().strip()
        UsbDebugGuide(self, model, with_app=True).exec()

    def _show_pair_code(self, code):
        """Cable pairing (user 2026-12-14: "the code is only shown on the phone"): the code in large
        digits in a window of its own until the pairing is over; Cancel stops waiting."""
        old = getattr(self, "_pair_code_dlg", None)
        if old is not None:
            old.close()
            self._pair_code_dlg = None
        if not code:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("Pair the phone app"))
        lay = QVBoxLayout(dlg)
        top = QLabel(tr("Compare this code with the code on the phone:"))
        top.setWordWrap(True)
        lay.addWidget(top)
        big = QLabel(f"{code[:3]} {code[3:]}")
        big.setAlignment(Qt.AlignCenter)
        big.setTextInteractionFlags(Qt.TextSelectableByMouse)
        big.setStyleSheet("font-size:32pt;font-family:monospace;font-weight:700;padding:12px")
        lay.addWidget(big)
        how = QLabel(tr("The same code: tap “Pair” on the phone.<br>A different code: tap “Refuse” on the "
                        "phone – somebody else may be trying to connect.<br>The phone waits 3 minutes."))
        how.setWordWrap(True)
        lay.addWidget(how)
        cancel = QPushButton(tr("Cancel pairing"))
        cancel.clicked.connect(lambda: (self.cancel_event.set(), dlg.close()))
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(cancel)
        lay.addLayout(row)
        dlg.setModal(False)
        self._pair_code_dlg = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _cable_setup(self, src):
        """Phone on USB debugging: verify it through the phone app (key check over the cable).
        Mode 'phone app switches it': set the app up first if needed - install, allow switching
        USB debugging, open, pair over the cable (confirmed on the phone). Once per phone and session."""
        src.link = None
        setup = src.serial not in self._companion_asked
        if not paired_phones(self.cfg) and not setup:
            return
        self._companion_asked.add(src.serial)
        apk = apk_path()
        step = self.bridge.conn_step.emit             # from the worker thread
        self._conn_step(tr("checking the phone app on the phone"))

        def job():
            if setup:
                step(tr("looking for old copies of the phone app"))
                self._remove_old_app_copies(src)
            step(tr("checking the phone's key with the phone app"))
            link, _why = link_over_cable(src, self.cfg)
            if not setup:
                return link
            # also when the app answered: an OUTDATED app is offered for update (asked first)
            state = src.companion_state(apk)           # also: the same build as the bundled one?
            if state != "missing" and apk is not None and src.companion_signer_ok is False:
                # the installed app was NOT signed like ours: a fake (e.g. swapped during the
                # download over Wi-Fi) - never use it, tell the user
                if link is not None:
                    link.close()
                phone = f"{src.manufacturer} {src.device_name}".strip() or tr("the phone")
                ui.error(tr("WARNING: the phone app “%s” on %s was NOT made by this program (it has a "
                            "different signature) – it could be a fake that passes your photos on. It "
                            "is not used. Uninstall “%s” on the phone, then connect the cable again: "
                            "this program then offers to install the real one.",
                            COMPANION_NAME, phone, COMPANION_NAME))
                return None
            if link and state != "outdated":
                return link
            if state != "ready":
                if apk is None:
                    ui.warn(tr("The phone app is not included in this program."))
                    return None
                # NEVER install or update anything on the phone without asking (user 2026-11-05)
                phone = f"{src.manufacturer} {src.device_name}".strip() or tr("the phone")
                if src.serial in self.cfg.get("companion_never", []):     # the user said "never"
                    ui.info(tr("Backing up %s over the cable without the phone app (you chose not to "
                               "install it).", phone))
                    return link
                title, text, details = install_question(state, phone, src.serial,
                                                        getattr(src, "companion_version", ""),
                                                        os.path.getsize(apk))
                # asked first – unless the user chose "update automatically" for THIS phone (serial)
                if src.serial in self.cfg.get("companion_auto", []):
                    ui.info(tr("Updating the phone app automatically on %s (you chose this; Program "
                               "settings → “Ask again before updating the phone app” undoes it).", phone))
                elif not ui.ask_install(title, text, details, never_key=src.serial):
                    ui.info(tr("Nothing installed on %s – the backup over the cable works without the app.",
                               phone))
                    return link                   # an outdated app keeps working as before
                step(tr("installing the phone app %s", COMPANION_VERSION))
                ui.info(tr("Updating the phone app “%s” %s on %s (serial %s) over the USB cable …",
                           COMPANION_NAME, COMPANION_VERSION, phone, src.serial) if state == "outdated" else
                        tr("Installing the phone app “%s” %s on %s (serial %s) over the USB cable …",
                           COMPANION_NAME, COMPANION_VERSION, phone, src.serial))
                ok, msg = src.install_companion(apk)
                if not ok:
                    ui.warn(tr("The phone app could not be set up: %s – Samsung: switch off “Auto "
                               "Blocker”. Xiaomi: switch on “Install via USB” in the Developer options.", msg))
                    return None
                src.companion_version = COMPANION_VERSION          # no longer the version before the update
                src.companion_build_differs = False    # now the bundled build
                self._remove_old_app_copies(src)       # always – never two copies (user 2026-11-17)
                ui.ok(tr("Phone app “%s” %s updated on %s – it may switch USB debugging.",
                         COMPANION_NAME, COMPANION_VERSION, phone) if state == "outdated" else
                      tr("Phone app “%s” %s installed on %s – it may switch USB debugging.",
                         COMPANION_NAME, COMPANION_VERSION, phone))
                if link is not None:
                    link.close()                      # the old app was stopped by the update
                    link = None
            # the update stopped the phone app – opening it over the cable switches backup mode on again
            # by itself (phone log 2026-11-24: one second later); no "switch it on once more" for the user
            src.control("companion_open")
            if state == "outdated":
                ui.info(tr("The phone app was restarted after the update – backup mode is on again."))
            step(tr("starting the phone app"))
            for _ in range(10):                       # the app starts its server
                time.sleep(1)
                link, _why = link_over_cable(src, self.cfg)
                if link:
                    return link
            if not ui.ask_yes_no(tr(
                    "Pair the phone app with this computer over the USB cable?\n\nThe phone then "
                    "asks “Pair over the USB cable” and shows a 6-digit code; this program shows "
                    "the same code in the log. Only if both are the same, tap “Pair” on the phone. "
                    "Afterwards this computer recognises the phone by its key (over the cable and "
                    "over Wi-Fi).")):
                return None
            step(tr("pairing – compare the code on the phone"))

            def on_code(code):                    # in a window of its own, not only in the log
                ui.warn(tr("The phone must show the code  %s %s  – only then tap “Pair” "
                           "there (3 minutes). A different code: tap “Refuse”.", code[:3], code[3:]))
                self.bridge.pair_code.emit(code)
            try:
                pair_over_cable(src, self.cfg, cancel=self.cancel_event, on_code=on_code)
            finally:
                self.bridge.pair_code.emit("")    # the code window closes
            ui.ok(tr("Paired over the USB cable."))
            link, why = link_over_cable(src, self.cfg)
            if not link:
                ui.warn(tr("Paired, but the phone could not be checked: %s", why))
            return link

        def done(link):
            self._end_conn_steps()
            if link is None and getattr(src, "companion_version", ""):
                # no link (e.g. the app restarted after its update): Android's version of the app
                self._remember_app_version(paired_for(self.cfg, src.device_name), src.companion_version)
            if link is None or self.source is not src:
                return
            src.link = link
            # the version the phone app reports itself – after an update the one read before it is old
            # (user 2026-11-17: start page still said "update" right after updating)
            version = getattr(link, "app_version", "") or getattr(src, "companion_version", "")
            if version:
                src.companion_version = version
            self._remember_app_version(getattr(link, "entry", None), version)
            if not src.wireless:                  # verified over the cable: serial number known
                self._check_same_phone(getattr(link, "entry", None), src.serial)
            if getattr(link, "auto_backup", None) is not None:      # "Automatic backup" in the phone app
                sk = phonelink.state_key(src.device_name or "", (getattr(link, "entry", None) or {}).get("phone_id"))
                presence.note_auto(self.cfg, sk, link.auto_backup)
                presence.note_modes(self.cfg, sk, allow=link.auto_backup,
                                    homes=getattr(link, "home_wifi", None),
                                    unrestricted=getattr(link, "unrestricted", None))
            self._set_phone_status(self._conn_subtitle(src), GREEN)

        self.run_job(job, done, busy=True, quiet=True)      # the status line says what happens

    def _adb_poller(self):
        """Background: watch `adb devices` so a plugged-in phone is picked up automatically.

        Without a phone it also looks every ~10 s for a paired phone with Wireless debugging
        in the same Wi-Fi and connects it.
        """
        next_wifi = next_app = next_check = next_ble = next_cable = next_switch = next_status = next_modes = 0.0
        next_lane = time.monotonic() + 15        # the first files over the cable alone
        cable_cache = ""
        while not self._stop.is_set():
            now = time.monotonic()
            sw = self._switch
            if self.busy and sw is not None and now >= next_switch:
                next_switch = now + 3                     # backup running: another connection?
                try:
                    if sw.lost.is_set():                  # lost: find the phone another way (2026-11-23)
                        if not getattr(self, "_lost_shown", False):
                            self._lost_shown = True
                            self.bridge.backup_conn.emit(None)
                        self._offer_reconnect(sw)
                    elif not self._backup_on_cable():     # Wi-Fi: USB cable plugged in → faster
                        self._offer_cable(sw)
                    elif now >= next_lane:                # cable: the phone app over Wi-Fi as well
                        next_lane = now + 20
                        self._offer_wifi_lane(sw)
                except Exception:  # noqa: BLE001 - only an offer; the backup goes on as it is
                    pass
            if now >= self._hotspot_next and wireless.hotspot_supported():
                self._hotspot_next = now + 3
                try:
                    self._hotspot_info = self._hotspot_check()
                except Exception:  # noqa: BLE001 - only a progress display
                    self._hotspot_info = None
            if (self.source is not None and not self.busy and not self.connecting
                    and getattr(self, "_dcim_checked_src", None) is not self.source
                    and isinstance(self.source, (AdbSource, CompanionSource))):
                self._dcim_checked_src = self.source      # once per connection (2026-12-24)
                self._dcim_subs_from_phone(self.source)
            if self.source is not None and not self.connecting and now >= next_modes:
                next_modes = now + 10             # the phone app's settings (2026-12-24)
                self._modes_from_phone(self.source)
            if self.source is not None and not self.busy and not self.connecting and now >= next_status:
                next_status = now + 5             # the connected phone app: counts, "Back up now"
                self._status_to_phone(self.source)
            if isinstance(self.source, CompanionSource) and not self.busy and now >= next_check:
                next_check = now + 10
                if not self.source.is_connected():
                    self.bridge.companion_lost.emit()
            if (self.source is None and not self.busy and not self.connecting and now >= next_app
                    and self.cfg.get("companion_phones")):
                next_app = now + 6
                try:
                    usb = [s for s, st in adb_devices(find_adb(self.cfg)) if st == "device"
                           and not wireless.is_wireless(s)] if find_adb(self.cfg) else []
                except Exception:  # noqa: BLE001
                    usb = []
                if not usb:
                    entry, addr = find_phone(self.cfg)
                    if entry:
                        self.bridge.companion_found.emit((entry, addr))
                        self._stop.wait(3)
                        continue
                    if now >= next_ble:              # last resort: Bluetooth, only to FIND the phone
                        next_ble = now + 20
                        entry, addr = ble_scan(self.cfg, 4)
                        if entry and addr and _port_open(addr):
                            self.bridge.companion_found.emit((entry, addr))
                            self._stop.wait(3)
                            continue
                        if entry:
                            self.bridge.ble_seen.emit(entry)
            if not self.busy and not self.connecting:
                adb = find_adb(self.cfg)
                devs = None
                if adb:
                    try:
                        devs = adb_devices(adb)
                        if (self.source is None and time.monotonic() >= next_wifi
                                and not any(st == "device" for _, st in devs)):
                            next_wifi = time.monotonic() + 10
                            addr = wireless.auto_connect(adb, self.cfg.get("wifi_last_address", ""),
                                                         wireless.known_serials(self.cfg))
                            if addr:
                                wireless.remember(self.cfg, addr, adb)
                                devs = adb_devices(adb)
                    except Exception:  # noqa: BLE001
                        devs = []
                # a phone on the cable WITHOUT USB debugging (e.g. switched off after the last
                # backup) – only found this way; checked at most every 10 s
                cable = ""
                if not any(st in ("device", "unauthorized") and not wireless.is_wireless(s)
                           for s, st in (devs or [])):
                    if now >= next_cable:
                        next_cable = now + 10
                        cable_cache = adbsetup.detect_usb_phone()
                    cable = cable_cache
                else:
                    cable_cache, next_cable = "", 0.0
                self.bridge.adb_state.emit((adb, devs, cable))
            self._stop.wait(2)

    def _reconnect_patience(self):
        """How long a backup that lost its connection waits for another one: longer when a Wi-Fi way
        to this phone is known (phone app paired, Wireless debugging known) – then the backup is not
        incomplete because of a short break (user request 2026-11-23)."""
        name = getattr(self, "_switch_phone", "") or ""
        wifi = paired_for(self.cfg, name) is not None or bool(wireless.known_serials(self.cfg))
        return 180 if wifi else 20

    def _backup_on_cable(self):
        cur = self._switched_to or self.source
        return isinstance(cur, AdbSource) and not cur.wireless

    def _offer_reconnect(self, sw):
        """Poller thread: the running backup lost its connection – the cable again, the phone app
        over Wi-Fi (backup mode stays open a few minutes after the cable is pulled), or Wireless
        debugging. Only the same phone."""
        from . import companion
        from .companion import connect_companion
        self._switch_offered = None             # the same cable plugged in again counts
        self._offer_cable(sw)
        if sw._arrived.is_set():
            return
        try:
            src, _why = connect_companion(self.cfg)
        except Exception:  # noqa: BLE001 - try again in a moment
            src = None
        if src is not None:
            if lastbackup._same_phone(src.device_name, self._switch_phone) or \
                    companion.same_phone_name(src.device_name, self._switch_phone):
                if sw.offer(src, self._switch_cb):
                    ui.info(tr("%s found over Wi-Fi – the backup continues over the phone app …", src.device_name))
                return
            src.close()
        adb = find_adb(self.cfg)
        if not adb:
            return
        try:
            addr = wireless.auto_connect(adb, self.cfg.get("wifi_last_address", ""),
                                         wireless.known_serials(self.cfg))
        except Exception:  # noqa: BLE001
            addr = ""
        if addr:
            new = AdbSource(adb, addr)
            if companion.same_phone_name(new.device_name, self._switch_phone) and sw.offer(new, self._switch_cb):
                ui.info(tr("%s found over Wireless debugging – the backup continues …", new.device_name))

    def _offer_wifi_lane(self, sw):
        """Poller thread: a backup over the cable – the phone app over Wi-Fi copies at the same time
        (user request 2026-12-24). Only the same phone, only one Wi-Fi lane, and only when the
        setting is on."""
        from . import companion
        from .companion import connect_companion
        if (getattr(sw, "on_change", None) is None or getattr(self, "_extra_lanes", None)
                or not self.cfg.get("companion_phones")):
            return
        try:
            src, _why = connect_companion(self.cfg)
        except Exception:  # noqa: BLE001 - no Wi-Fi way now: the cable goes on alone
            return
        if src is None:
            return
        if (lastbackup._same_phone(src.device_name, self._switch_phone)
                or companion.same_phone_name(src.device_name, self._switch_phone)) and sw.offer(src, self._switch_cb):
            self._extra_lanes = [src]           # offered: not again until it is lost
            ui.info(tr("%s found over Wi-Fi as well – it copies at the same time as the cable …", src.device_name))
            return
        src.close()

    def _offer_cable(self, sw):
        """Poller thread: the phone of the running backup appeared on the USB cable with USB
        debugging → the backup continues over the cable (backup.SourceSwitch)."""
        adb = find_adb(self.cfg)
        if not adb:
            return
        usb = [s for s, st in adb_devices(adb) if st == "device" and not wireless.is_wireless(s)]
        if not usb or getattr(self, "_switch_offered", None) == usb[0]:
            return
        self._switch_offered = usb[0]
        src = AdbSource(adb, usb[0])
        if not lastbackup._same_phone(src.device_name, self._switch_phone):
            ui.warn(tr("A different phone (%s) is on the USB cable – the backup continues as before.",
                       src.device_name))
            return
        if sw.offer(src, self._switch_cb):
            ui.info(tr("USB cable found – the backup switches to the cable after the current file …"))

    def _hotspot_check(self):
        """Direct Wi-Fi progress (background thread; user request 2026-11-10: say what happens):
        None = off, else {"clients": [ip], "app": bool, "adb": bool, "connected": bool, "since": t}."""
        nets = wireless.hotspot_networks() if wireless.hotspot_active() else []
        if not nets:
            return None
        old = self._hotspot_info or {}
        src = self.source
        key = adbsetup.source_key(src) if src is not None else None
        addr = getattr(src, "address", None) or (getattr(src, "serial", "") if key == "wifi_adb" else "")
        info = {"clients": wireless.hotspot_clients(nets), "app": False, "adb": False,
                "connected": key in ("app_wifi", "wifi_adb") and wireless.over_hotspot(addr, nets),
                "since": old.get("since") or time.monotonic(), "joined_at": old.get("joined_at")}
        if info["clients"] and not info["joined_at"]:
            info["joined_at"] = time.monotonic()
        if not info["clients"]:
            info["joined_at"] = None
        if info["clients"] and not info["connected"]:
            adb = find_adb(self.cfg)
            if adb:
                known = set(wireless.known_serials(self.cfg))
                info["adb"] = any(m.kind == wireless.CONNECT and wireless.service_serial(m.name) in known
                                  and wireless.over_hotspot(m.address, nets) for m in wireless.mdns_services(adb))
            for p in (self.cfg.get("companion_phones") or {}).values():
                a = p.get("address", "")
                host = a.rpartition(":")[0]
                if host in info["clients"] and wireless._port_open(a):
                    info["app"] = True
        return info

    def hotspot_progress_text(self):
        """(text, color) for the Direct Wi-Fi progress, or None when it is off / not known yet."""
        info = self._hotspot_info
        if not info:
            return None
        ssid = self.cfg.get("hotspot_ssid", "")
        if info["connected"]:
            return tr("The phone is connected over Direct Wi-Fi."), GREEN
        if not info["clients"]:
            return tr("Direct Wi-Fi “%s” is on. Waiting for the phone to join it: on the phone, choose this "
                      "network in the Wi-Fi settings (or scan the QR code in “Direct Wi-Fi…”).", ssid), GRAY
        if info["app"] or info["adb"]:
            return tr("The phone is in Direct Wi-Fi and answers – connecting …"), GRAY
        waited = time.monotonic() - (info.get("joined_at") or time.monotonic())
        text = tr("The phone has joined Direct Wi-Fi (%s). Now on the phone:", info["clients"][0]) + "\n" + tr(
            "• if it asks “Allow wireless debugging on this network?”, tap “Allow” "
            "(tick “Always allow on this network”), or\n"
            "• open “My Mobile Media Backup” and switch on “Allow backup”.")
        if waited > 30:
            text += "\n" + tr("Still nothing after %d s? Look at the phone's notifications – the question may "
                              "be hidden there.", int(waited))
        return text, ORANGE

    APP_SILENT_WAIT = 60     # seconds before a phone app that did not answer is tried again

    def _on_companion_found(self, found):
        entry, addr = found
        if self.busy or self.connecting or self.source is not None:
            return
        silent = getattr(self, "_app_silent", None)
        if silent and silent[0] == addr and time.monotonic() - silent[1] < self.APP_SILENT_WAIT:
            return                    # the reason stays in the status box (VPN on the phone?)
        self.connecting = True
        self._set_phone_status(tr("Phone app found – connecting …"), GRAY, searching=True)
        self._conn_step(tr("connecting to the phone app over Wi-Fi (encrypted)"))
        on_cable = []

        def attempt():
            from .companion import Unreachable
            # the phone on the cable comes first - never take another one. Asked here in the
            # background: on Windows the question takes ~2 s, the window froze each time (2026-12-20)
            if adbsetup.detect_usb_phone():
                on_cable.append(True)
                return None
            try:
                src = CompanionSource(entry, addr)
            except Unreachable as e:
                # announced, but the connection is silently dropped (user test 2026-11-24: a VPN on
                # the phone) – say why instead of "connecting" for ever; logged once per reason
                old = getattr(self, "_app_silent", None)
                if not old or old[2] != str(e) or time.monotonic() - old[1] > 600:
                    ui.warn(str(e))
                self._app_silent = (addr, time.monotonic(), str(e))
                return None
            except Exception as e:  # noqa: BLE001
                ui.warn(tr("Phone app connection failed: %s", e))
                return None
            if entry.get("address") != addr:
                entry["address"] = addr
                from .companion import save_phone
                save_phone(self.cfg, entry)
            return src

        def done(src):
            if on_cable:
                self.connecting = False
                self._end_conn_steps()
                self._set_phone_status(tr("A phone is on the USB cable: switch on “Allow backup” in the "
                                          "phone app."), ORANGE)
                return
            self._on_connected(src)

        self.run_job(attempt, done, busy=False)

    def _connect_phone_dialog(self):
        """QR code / Bluetooth for a paired phone (user request 2026-11-10)."""
        from .gui_wireless import ConnectPhoneDialog
        if self.source is not None:
            QMessageBox.information(self, tr("Connect phone"), tr("%s is already connected.",
                                                                  self._connected_phone() or tr("A phone")))
            return
        if not paired_phones(self.cfg):          # first run ever: install the app and pair it
            from .gui_wireless import PhoneAppDialog
            PhoneAppDialog(self, self.cfg, first_run=True).exec()
            return
        dlg = ConnectPhoneDialog(self, self.cfg, lambda: self.source is not None)
        dlg.found.connect(self._on_companion_found)
        dlg.exec()

    def _on_companion_lost(self):
        if isinstance(self.source, CompanionSource) and not self.busy:
            self.source = None
            self._set_phone_status(tr("The phone app is no longer reachable (backup mode off?)."), GRAY)

    def _on_ble_seen(self, entry):
        if self.source is None and not self.busy and not self.connecting:
            self._set_phone_status(tr("%s is nearby – connect it with the USB cable.",
                                      entry.get('name') or tr("Your phone")), ORANGE)

    def _setup_phone_app(self):
        from .gui_wireless import PhoneAppDialog
        PhoneAppDialog(self, self.cfg).exec()

    def _on_adb_state(self, state):
        adb, devs, cable = state
        if cable != self._cable_no_debug:
            self._cable_no_debug = cable
            self._cable_since = time.monotonic()
            self._update_conn_hints()
        if self.busy or self.connecting:
            return
        src = self.source
        usb_ready = [s for s, st in (devs or []) if st == "device" and not wireless.is_wireless(s)]
        slower = (src is not None and (not isinstance(src, AdbSource) or src.wireless)
                  and not getattr(self, "_manual_conn", None))
        if slower and usb_ready and time.monotonic() >= self._adb_retry_at:
            # always the fastest: a phone with USB debugging on the cable beats Wi-Fi / MTP
            ui.info(tr("USB debugging on the cable found – switching from %s to the cable "
                       "(faster).", tr(src.kind)))
            try:
                if isinstance(src, CompanionSource):
                    src.close()
            except Exception:  # noqa: BLE001
                pass
            self.source = src = None
        if isinstance(src, AdbSource):
            if devs is None or src.serial not in [s for s, st in devs if st == "device"]:
                self.source = None
                self._manual_conn = None
                self._set_phone_status(tr("The phone was disconnected."), GRAY)
            return
        if src is not None and adbsetup.source_key(src) == "mtp" and not cable and not usb_ready \
                and getattr(src, "auto_mtp", False):
            self.source = src = None             # file-transfer phone unplugged
            self._set_phone_status(tr("The phone was disconnected."), GRAY)
        if src is not None:          # phone app / MTP / folder source: keep it
            return
        if adb is None:
            if cable:
                self._auto_file_transfer(cable)
            elif self.hotspot_progress_text():
                self._set_phone_status(*self.hotspot_progress_text())
            else:
                self._set_phone_status(self._no_phone_text(), GRAY)
            return
        ready = wireless.usb_first([s for s, st in devs if st == "device"])
        if ready and time.monotonic() >= self._adb_retry_at:
            self.connecting = True
            self._set_phone_status(tr("Phone found – connecting via ADB …"), GRAY)
            self._conn_step(tr("opening the USB debugging connection and reading the phone's details"))

            def attempt(serial=ready[0]):
                try:
                    return AdbSource(adb, serial)
                except Exception as e:  # noqa: BLE001
                    ui.warn(tr("ADB connection failed: %s", e))
                    return None

            self.run_job(attempt, self._on_connected, busy=False)
        elif any(st == "unauthorized" for _, st in devs):
            self._set_phone_status(tr("Phone found: unlock it and tap “Allow USB debugging” "
                                      "(tick “Always allow from this computer”)."), ORANGE)
        elif cable:
            self._auto_file_transfer(cable)
        elif self.hotspot_progress_text():
            self._set_phone_status(*self.hotspot_progress_text())
        else:
            self._set_phone_status(self._no_phone_text(), GRAY)

    def _auto_file_transfer(self, cable):
        """A phone on the USB cable without USB debugging: use its normal "File transfer" (MTP) by
        itself – the simple way that works on every phone, without app, debugging or network (user
        request 2026-11-10). Slower; a faster connection replaces it as soon as there is one."""
        app = bool(self.cfg.get("companion_phones"))
        if time.monotonic() < getattr(self, "_mtp_next", 0.0):
            return
        # with the phone app the fast cable connection (ADB) usually follows within seconds: wait
        # for it instead of mounting the file transfer first – that only blocked the fast connection
        # and showed "Mounting mtp://…" for nothing (user 2026-11-19)
        if app and time.monotonic() - getattr(self, "_cable_since", 0.0) < 25:
            self._set_phone_status(tr("%s is on the USB cable – connecting …", cable), GRAY, searching=True)
            return
        self._mtp_next = time.monotonic() + 8
        first = not getattr(self, "_mtp_tried", False)
        self._mtp_tried = True
        self.connecting = True
        if first:
            self._set_phone_status(tr("%s is on the USB cable – connecting via file transfer …", cable), GRAY)

        def done(res):
            src, why = res
            self.connecting = False
            if src is not None:
                src.auto_mtp = True
                self._mtp_tried = False
                ui.ok(tr("Connected via file transfer (MTP): %s", src.device_name or cable))
                self._on_connected(src)
                self._offer_app_by_file_transfer(src)
                return
            # short (user 2026-11-20: "way too long", the USB device name does not matter); the reason
            # is in the log
            if why:
                ui.info(tr("File transfer not possible yet: %s", why))
            self._set_phone_status(tr("Unlock the phone and choose “File transfer” in its USB notification."),
                                   ORANGE)

        self.run_job(find_mtp, done, busy=False)

    def _offer_app_by_file_transfer(self, src):
        """Phone on the cable in "File transfer": offer the phone app once per phone and session –
        asked, explained, declinable (user request 2026-11-10). The backup works without it."""
        from .companion import APP_VERSION_NAME
        name = src.device_name or ""
        # asked ONCE per phone and app version – remembered in the settings, also after a restart
        # (user 2026-11-10: it asked again after the program was restarted)
        offered = self.cfg.setdefault("app_offered", {})
        if (offered.get(name) == APP_VERSION_NAME or name in self.cfg.get("companion_never", [])
                or apk_path() is None):
            return

        def same(a, b):          # "Google Pixel 10 Pro" (file transfer) = "Pixel 10 Pro" (phone app)
            a, b = a.lower().strip(), b.lower().strip()
            return bool(a and b) and (a in b or b in a)
        known = [p for p in paired_phones(self.cfg) if same(name, p.get("name") or "")]
        if known and all(p.get("app_version") == APP_VERSION_NAME for p in known):
            return                                   # this phone has the current app already
        offered[name] = APP_VERSION_NAME
        config.save(self.cfg)
        box = QMessageBox(QMessageBox.Question, tr("Phone app for %s?", name or tr("the phone")), tr(
            "%s is connected with the USB cable (file transfer). The backup works like this – slower, "
            "but without anything on the phone.", name or tr("The phone")) + "\n\n" + tr(
            "Why the phone app “%s” (version %s)? It makes backups faster and easier: one tap switches "
            "the fast cable mode on (and off again afterwards), and backups over Wi-Fi work without a "
            "cable. It can only read photos and videos.", COMPANION_NAME, APP_VERSION_NAME) + "\n\n" + tr(
            "“Copy onto the phone” puts the app file into the phone's Download folder – nothing is "
            "installed by itself; you install it on the phone (Files → Downloads → tap the file)."),
            parent=self)
        copy = box.addButton(tr("Copy onto the phone"), QMessageBox.AcceptRole)
        no = box.addButton(tr("No – back up without the app"), QMessageBox.RejectRole)
        never = box.addButton(tr("Never ask for this phone"), QMessageBox.DestructiveRole)
        box.setDefaultButton(no)
        box.setEscapeButton(no)
        box.exec()
        if box.clickedButton() is never:
            self.cfg.setdefault("companion_never", []).append(name)
            config.save(self.cfg)
        elif box.clickedButton() is copy:
            self._copy_app_by_file_transfer(src, asked=True)

    # ------------------------------------------------------------------ which connection (2026-11-10)
    def _start_conn_probe(self, then=None):
        """Background check of all connections (no new connection is made, nothing is changed)."""
        if self._probing or (self.busy and then is None):
            return
        self._probing = True
        cfg, src = self.cfg, self.source
        cur = adbsetup.source_key(src) if src is not None else None

        def run():
            p = {"mtp": cur == "mtp", "app_wifi": cur == "app_wifi",
                 "adb_usb": cur in ("adb_app", "adb_manual"), "adb_wifi": cur == "wifi_adb"}
            try:
                p.update(usb_phone=adbsetup.detect_usb_phone(), usb_mbit=phoneid.usb_speed_mbit(),
                         wifi_mbit=connspeed.wifi_link_mbit())
                adb = find_adb(cfg)
                if adb:
                    devs = adb_devices(adb)
                    p["adb_usb"] = p["adb_usb"] or any(st == "device" and not wireless.is_wireless(s)
                                                       for s, st in devs)
                    p["adb_wifi"] = p["adb_wifi"] or any(st == "device" and wireless.is_wireless(s)
                                                         for s, st in devs)
                    if not p["adb_wifi"]:
                        known = set(wireless.known_serials(cfg))
                        p["adb_wifi"] = any(m.kind == wireless.CONNECT and wireless.service_serial(m.name) in known
                                            for m in wireless.mdns_services(adb))
                if not p["app_wifi"] and paired_phones(cfg):
                    p["app_wifi"] = find_phone(cfg)[0] is not None
                p["hotspot_possible"] = wireless.hotspot_supported() and bool(paired_phones(cfg))
                nets = wireless.hotspot_networks() if wireless.hotspot_active() else []
                p["hotspot_on"] = bool(nets)
                addr = getattr(src, "address", None) or (getattr(src, "serial", "") if cur == "wifi_adb" else "")
                p["hotspot_used"] = cur in ("app_wifi", "wifi_adb") and wireless.over_hotspot(addr, nets)
            except Exception:  # noqa: BLE001 - only a hint
                pass
            finally:
                p["_then"] = then
                self.bridge.conn_probe.emit(p)       # always - also after an error

        threading.Thread(target=run, daemon=True).start()

    def _on_conn_probe(self, p):
        self._probing = False
        then = p.pop("_then", None)
        self._conn_rows = connspeed.options(p, self.cfg.get("speed_seen"))
        hint = ""
        if self.source is not None:
            cur = connspeed.current_key(adbsetup.source_key(self.source))
            better = connspeed.faster_than(self._conn_rows, cur)
            if better:
                now = next((r for r in self._conn_rows if r["key"] == cur), None)
                hint = tr("Faster possible: %s (about %.0f MB/s instead of %.0f MB/s) – click “Possible connections”.",
                          better["label"], better["speed"], now["speed"] if now else 0)
        for banner in (self.home_status, self.phone_status):
            banner.set_hint("" if self.source is not None else hint)   # connected: only the subtitle (2026-11-23)
        if getattr(self, "_conn_dialog", None):     # the open window shows the new result
            self._fill_connection_dialog()
        if then:
            then()

    def _choose_connection(self):
        """All connections with their speed; the user may choose one (user request 2026-11-10).
        Opens at once with the last check; a new check runs meanwhile and refreshes the window."""
        if not self._conn_rows:          # nothing checked yet: at least the connection in use
            cur = adbsetup.source_key(self.source) if self.source is not None else None
            self._conn_rows = connspeed.options(
                {"mtp": cur == "mtp", "app_wifi": cur == "app_wifi", "adb_usb": cur in ("adb_app", "adb_manual"),
                 "adb_wifi": cur == "wifi_adb", "usb_mbit": phoneid.usb_speed_mbit()},
                self.cfg.get("speed_seen"))
        self._start_conn_probe()
        self._show_connection_dialog()

    def _show_connection_dialog(self):
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("Possible connections"))
        QVBoxLayout(dlg)
        self._conn_dialog = (dlg, None)
        self._fill_connection_dialog()
        dlg.setMinimumWidth(700)          # height: as high as its content (_fill_connection_dialog)
        dlg.exec()
        self._conn_dialog = None

    def _fill_connection_dialog(self):
        dlg, old = self._conn_dialog      # refill after a new check: swap the whole content
        content = QWidget()
        lay = QVBoxLayout(content)
        lay.setContentsMargins(0, 0, 0, 0)
        if old is not None:
            old.hide()
            dlg.layout().removeWidget(old)
            old.deleteLater()
        dlg.layout().addWidget(content)
        self._conn_dialog = (dlg, content)
        cur = connspeed.current_key(adbsetup.source_key(self.source)) if self.source is not None else None
        lab = QLabel(tr("All ways to reach the phone, fastest first. The speed is from your own backups "
                        "when there were some, otherwise estimated from the USB / Wi-Fi link."))
        lab.setWordWrap(True)
        lay.addWidget(lab)
        # the former "Faster…" (user request 2026-11-10): how this connection could be faster
        if cur != "adb_usb":
            tip = QLabel(self._faster_hint_html())
            tip.setWordWrap(True)
            tip.setTextFormat(Qt.RichText)
            tip.setStyleSheet(theme.tip_css())
            lay.addWidget(tip)
            how = QPushButton(tr("Show me how (step by step)…"))
            how.clicked.connect(self._show_usb_guide)
            lay.addWidget(how, 0, Qt.AlignLeft)
        grid = QFormLayout()
        for r in self._conn_rows:
            row = QHBoxLayout()
            used = r["key"] == cur or r.get("in_use")
            state = (tr("in use") if used else tr("possible") if r["available"] else r["note"])
            text = QLabel(f"<b>{html.escape(r['label'])}</b> – {tr('about %.0f MB/s', r['speed'])}<br>"
                          f"<span style='color:{GREEN if r['available'] else GRAY}'>{html.escape(state)}</span>")
            text.setWordWrap(True)
            row.addWidget(text, 1)
            if not used and (r["available"] or r.get("can_start")):
                b = QPushButton(tr("Use"))
                b.clicked.connect(lambda _c=False, k=r["key"]: (dlg.accept(), self._use_connection(k)))
                row.addWidget(b)
            grid.addRow(row)
        lay.addLayout(grid)
        auto = QPushButton(tr("Automatic (always the fastest)"))
        auto.setToolTip(tr("The program chooses by itself again and switches to the cable when possible."))
        auto.clicked.connect(lambda: (dlg.accept(), self._use_connection(None)))
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(dlg.reject)
        row = QHBoxLayout()
        row.addWidget(auto)
        row.addStretch()
        row.addWidget(bb)
        lay.addLayout(row)
        if self._probing:
            wait = QLabel(tr("Checking all connections …"))
            wait.setStyleSheet(f"color:{GRAY}")
            lay.addWidget(wait)
        lay.activate()                    # word-wrapped labels: as high as needed, nothing cut off
        h = content.heightForWidth(680)
        if h <= 0:
            h = content.sizeHint().height()
        dlg.setMinimumSize(700, h + 24)
        dlg.resize(700, h + 24)

    def _use_connection(self, key):
        """Switch to the chosen connection (None = automatic again). The choice holds until the
        phone is disconnected; the backup checks (right phone, hashes) are the same for all."""
        self._manual_conn = key
        if key is None:
            self._adb_retry_at = 0
            ui.info(tr("Connection: automatic again (always the fastest)."))
            return
        if key == "hotspot":
            self._direct_wifi()
            return
        old, self.source = self.source, None
        if isinstance(old, CompanionSource):
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass
        self.connecting = True
        self._set_phone_status(tr("Switching to %s …", tr(connspeed.LABELS[key])), GRAY)
        cfg = self.cfg

        def connect():
            adb = find_adb(cfg)
            if key == "mtp":
                return find_mtp()[0]
            if key == "app_wifi":
                entry, addr = find_phone(cfg)
                return CompanionSource(entry, addr) if entry else None
            if not adb:
                return None
            if key == "wifi_adb" and not any(wireless.is_wireless(s) for s, st in adb_devices(adb) if st == "device"):
                wireless.auto_connect(adb, cfg.get("wifi_last_address", ""), wireless.known_serials(cfg))
            want_wifi = key == "wifi_adb"
            serials = [s for s, st in adb_devices(adb) if st == "device" and wireless.is_wireless(s) == want_wifi]
            return AdbSource(adb, serials[0]) if serials else None

        def done(src):
            if src is None:
                ui.warn(tr("%s did not work – back to automatic.", tr(connspeed.LABELS[key])))
                self._manual_conn = None
            elif key == "mtp":
                src.auto_mtp = True
            self._on_connected(src)

        self.run_job(connect, done, busy=False)

    def _pair_wifi(self):
        from .gui_wireless import WifiPairDialog
        adb = find_adb(self.cfg)
        if not adb:
            QMessageBox.warning(self, tr("Pair over Wi-Fi"), tr("ADB is needed for Wi-Fi backups. "
                                                               "Use Settings → ADB → Download ADB… first."))
            return
        dlg = WifiPairDialog(self, adb, self.cfg)
        if dlg.exec() and dlg.connected_address:
            self._adb_retry_at = 0
            self._set_phone_status(tr("Phone connected over Wi-Fi – getting its details …"), GRAY)

    def _direct_wifi(self):
        from .gui_wireless import HotspotDialog
        if not wireless.hotspot_supported():
            QMessageBox.warning(self, tr("Direct Wi-Fi"),
                                tr("NetworkManager (nmcli) was not found. Start a Wi-Fi hotspot in the "
                                   "system settings and connect the phone to it."))
            return
        HotspotDialog(self, self.cfg, self._pair_wifi).exec()

    def _connect_manual(self):
        self.connecting = True
        self._set_phone_status(tr("Connecting …"), GRAY, searching=True)
        self._conn_step(tr("looking for the phone on the cable and in the Wi-Fi"))
        self.run_job(lambda: connect_source(self.cfg), self._on_connected)

    def _on_connected(self, src):
        self.connecting = False
        self._dcim_subs_now = []          # found again for this phone (poller)
        if src is None:
            self._adb_retry_at = time.monotonic() + 10
            silent = getattr(self, "_app_silent", None)
            if silent and time.monotonic() - silent[1] < 5:
                self._set_phone_status(silent[2], RED)
            else:
                self._set_phone_status(tr("Not connected."), RED)
            return
        self.source = src
        if isinstance(src, CompanionSource) and getattr(src, "home_wifi", None) is not None:
            # phone app over Wi-Fi: the Auto backup requirements at once (2026-11-23)
            presence.note_modes(self.cfg, phonelink.state_key(src.device_name or "", (src.entry or {}).get("phone_id")),
                                allow=src.auto_backup, homes=src.home_wifi, unrestricted=src.unrestricted)
        typed = self.phone_edit.text().strip()
        if src.device_name and (not typed or typed == self._auto_phone_name):
            self.phone_edit.setText(src.device_name)
            self._auto_phone_name = src.device_name
            self._load_profile()                  # this phone's own folder list
        elif src.device_name and typed.casefold() != src.device_name.casefold() and not self._auto_pending:
            QMessageBox.warning(       # never mix up phones: do not silently take the other one
                self, tr("A different phone is connected"),
                tr("Connected: %s %s (%s).\nThe backup is set up for: %s.\n\nThe name was NOT changed. "
                   "A backup only starts if the connected phone is the right one – connect the right "
                   "phone, or change the smartphone name in “Backup settings”.",
                   src.manufacturer, src.device_name, tr(src.kind), typed))
        if isinstance(src, CompanionSource):
            self._remember_app_version(src.entry, src.app_version)
            self._check_same_phone(src.entry)          # same name twice (no serial over Wi-Fi): ask
            self._set_phone_status(self._conn_subtitle(src), GREEN)
            if not src.full_access:
                QMessageBox.warning(self, tr("Phone app"), tr("The app on the phone has no full access to "
                                    "photos and videos. Open it on the phone and tap “Allow access” "
                                    "→ “Allow all”."))
        elif isinstance(src, AdbSource):
            # below the headline only the kind of connection (user request 2026-11-23)
            self._set_phone_status(self._conn_subtitle(src), GREEN)
            if not src.wireless:
                wireless.remember_serial(self.cfg, src.serial)   # may later use Wireless debugging
            self._cable_setup(src)
        elif not getattr(src, "fallback_reason", None):     # file transfer chosen automatically
            self._set_phone_status(self._conn_subtitle(src), GREEN)
        else:
            reason = getattr(src, "fallback_reason", "") or ""
            self._set_phone_status(tr("Connected via %s. ADB did not work: %s", tr(src.kind), reason), ORANGE)
            QMessageBox.warning(self, tr("ADB not working – using fallback"),
                                tr("ADB did not work:\n%s\n\n"
                                   "The backup now uses the %s connection instead.\n"
                                   "This is slower, and the phone itself cannot calculate hashes; "
                                   "the copies are compared with the received data instead.", reason, tr(src.kind)))
        self._say_connection(src)
        if self.cfg.get("resume_backup"):              # a stopped backup of this phone: continue it?
            QTimer.singleShot(1500, self._offer_resume)
        self._update_preview()

    def _say_connection(self, src):
        """Log which connection is used and - if it is not the fastest - how to get a faster one."""
        return                           # the status box says it – nothing in the log (user 2026-11-10)
        key = adbsetup.source_key(src)
        conn = adbsetup.CONNECTIONS_BY_KEY[key]
        if key in ("adb_app", "adb_manual") and not src.wireless:
            mbit = phoneid.usb_speed_mbit()
            if mbit is not None and mbit < 5000:
                ui.info(tr("Connection: %s – only USB 2 speed. A USB 3 cable and port are "
                           "about 2× faster.", tr(conn.short)))
            else:
                ui.ok(tr("Connection: %s – the fastest connection.", tr(conn.short)))
            return
        if key == "mtp":                 # nothing in the log – the status bar has the hint (user 2026-11-10)
            return
        def hint():          # in the background: ~2 s on Windows, the window must not freeze
            on_cable = adbsetup.detect_usb_phone()
            ui.info(tr("Connection: %s (%s) – not the fastest.", tr(conn.short), conn.speed_short) + " "
                    + (tr("The %s is on the USB cable: switch on “Allow backup” in the phone "
                          "app – the program then switches to the cable by itself.", on_cable) if on_cable else
                       tr("Faster: plug the phone in with a USB cable and switch on “Allow backup” in "
                          "the phone app – the program switches to the cable by itself.")))
        threading.Thread(target=hint, daemon=True, name="cable-hint").start()

    def _faster_hint_html(self):
        """Why and how the current connection could be faster: USB cable with USB debugging."""
        app = bool(paired_phones(self.cfg))
        head = (tr("Your connection could be faster.") if self.source is not None
                else tr("The fastest connection:"))
        return ("<b>" + html.escape(head) + "</b> " + html.escape(tr(
                    "USB cable with USB debugging is about 2–4× faster than file transfer or Wi-Fi, and every "
                    "file is checked on the phone itself.")) + "<br><br>"
                + ("<b>" + html.escape(tr("With the phone app (easiest):")) + "</b> " + html.escape(tr(
                    "plug in the USB cable, open “My Mobile Media Backup” on the phone and switch on “Allow backup”"
                    ". The program switches by itself; USB debugging goes off again after the "
                    "backup.")) + "<br>" if app else "")
                + "<b>" + html.escape(tr("By hand (once):")) + "</b> " + html.escape(tr(
                    "switch on USB debugging in the phone's Developer options, plug in the cable and tap "
                    "“Allow” when the phone asks."))
                + "<br>" + html.escape(tr("A USB 3 cable and port are about 2× faster than USB 2.")))

    def _usb_debug_hint(self):
        """How to get from file transfer to the much faster USB debugging."""
        if paired_phones(self.cfg):
            return tr("Much faster (about 2–4×): USB debugging. On the phone open “My Mobile Media Backup” and switch on "
                      "“Allow backup” – the program then switches by itself.")
        return tr("Much faster (about 2–4×): USB debugging. Switch it on once in the phone's Developer "
                  "options – “Faster: USB debugging…” shows how, step by step. The program then switches "
                  "by itself.")

    def _find_fastest(self):
        """Check every way to reach a phone, use the fastest, say what would be faster."""
        cfg = self.cfg

        def probe():
            p = {"usb_phone": adbsetup.detect_usb_phone(), "usb_mbit": phoneid.usb_speed_mbit()}
            adb = find_adb(cfg)
            if adb:
                try:
                    devs = adb_devices(adb)
                except Exception:  # noqa: BLE001
                    devs = []
                usb = [s for s, st in devs if st == "device" and not wireless.is_wireless(s)]
                wifi = [s for s, st in devs if st == "device" and wireless.is_wireless(s)]
                p["adb_unauthorized"] = any(st == "unauthorized" for _s, st in devs)
                for key, serials in (("adb_usb", usb), ("adb_wifi", wifi)):
                    if serials:
                        try:
                            p[key] = AdbSource(adb, serials[0]).device_name
                        except Exception:  # noqa: BLE001
                            p[key] = serials[0]
                if not wifi:
                    addr = wireless.auto_connect(adb, cfg.get("wifi_last_address", ""),
                                                 wireless.known_serials(cfg))
                    if addr:
                        p["adb_wifi"] = addr
            if paired_phones(cfg):
                entry, addr = find_phone(cfg)
                if entry:
                    p["app_wifi"] = entry.get("name") or addr
                    p["_app"] = (entry, addr)
                else:
                    e, _a = ble_scan(cfg, 4)
                    if e:
                        p["ble"] = e.get("name", tr("your phone"))
            return p

        def show(p):
            best, rows, advice = adbsetup.describe_probe(p)
            lines = "".join(
                f"<tr><td>{'✅' if ok else '–'}</td><td><b>{html.escape(t)}</b></td>"
                f"<td>{html.escape(txt)}</td></tr>" for t, ok, txt in rows)
            QMessageBox.information(self, tr("Fastest connection"),
                                    f"<table cellspacing=6>{lines}</table><p>{html.escape(advice)}</p>")
            current = adbsetup.source_key(self.source) if self.source else None
            if best == "adb_app" and current not in ("adb_app", "adb_manual"):
                self._adb_retry_at = 0           # the poller switches to the cable
            elif best == "app_wifi" and self.source is None and "_app" in p:
                self.bridge.companion_found.emit(p["_app"])

        self.run_job(probe, show)

    # ------------------------------------------------------------------ folders
    def _fill_folder_list(self):
        self.folder_list.clear()
        for f in self.cfg.get("source_folders") or []:
            # the folder itself in the item data: the shown text (translated) is never parsed
            it = QListWidgetItem(tr("%s   (Camera)", f) if f == CAMERA_FOLDER else f)
            it.setData(Qt.UserRole, f)
            self.folder_list.addItem(it)

    def _keep_structure_changed(self, on):
        self.cfg["keep_structure"] = bool(on)
        self._save_profile()

    def _dcim_keep_changed(self, on):
        self.cfg["dcim_keep"] = bool(on)
        self._save_profile()

    @staticmethod
    def dcim_check_text(subs):
        """The text of the DCIM check box, with the sub-folders found (at most three named)."""
        names = [s[len("DCIM/"):] if s.startswith("DCIM/") else s for s in subs]
        shown = ", ".join(names[:3]) + (" …" if len(names) > 3 else "")
        return tr("Sub-folders in DCIM (%s): keep their folder structure instead of sorting them into "
                  "year/month folders like the camera photos", shown)

    def _dcim_subs_of(self, key, folders):
        """The DCIM sub-folders known for backup `key`: found on the phone, or chosen in its list."""
        from .layout import in_dcim_subfolder
        subs = list(backuplist.profile(self.cfg, key).get("dcim_subs") or []) if key else []
        subs += [f for f in getattr(self, "_dcim_subs_now", []) if f not in subs]
        subs += [f for f in folders if in_dcim_subfolder(f.strip("/") + "/x") and f not in subs]
        return subs

    def _update_dcim_check(self):
        """Shown only when sub-folders in DCIM were found (user request 2026-12-24)."""
        if not hasattr(self, "dcim_keep_check"):
            return
        subs = self._dcim_subs_of(self._profile_key(), list(self.cfg.get("source_folders") or []))
        if subs:
            self.dcim_keep_check.label.setText(self.dcim_check_text(subs))
            self.dcim_keep_check.setToolTip(tr("Found on the phone:") + "\n" + "\n".join(subs[:20]))
        self.dcim_keep_check.setVisible(bool(subs))
        if hasattr(self, "_update_backup_dcim_check"):
            self._update_backup_dcim_check()

    def _note_dcim_subs(self, key, subs):
        """Sub-folders of DCIM read from the phone: remembered for this backup, check box shown."""
        subs = list(subs or [])
        if key and subs != list(backuplist.profile(self.cfg, key).get("dcim_subs") or []):
            backuplist.save_profile(self.cfg, key, dcim_subs=subs)
        self._update_dcim_check()

    # ---- every backup ("Galaxy A55 - Kim") has its own folder list - never another phone's
    def _profile_key(self):
        phone, owner = self.phone_edit.text().strip(), self.owner_edit.text().strip()
        return backup_parent_name(phone, owner) if phone and owner else ""

    def _save_profile(self):
        key = self._profile_key()
        if key:                    # only these two fields - drives and import folders stay
            backuplist.save_profile(self.cfg, key, folders=list(self.cfg.get("source_folders") or []),
                                    keep_structure=bool(self.cfg.get("keep_structure", False)),
                                    dcim_keep=bool(self.cfg.get("dcim_keep", False)))
        else:
            config.save(self.cfg)
        self._update_dcim_check()

    def _load_profile(self):
        self._apply_dest_filter()
        self._update_conn_hints()
        key = self._profile_key()
        if not key:
            return
        if getattr(self, "_folders_unsaved", False) and key not in (self.cfg.get("backup_profiles") or {}):
            self._folders_unsaved = False             # the choice made on this page becomes this backup's
            self._save_profile()
            return
        self._folders_unsaved = False
        prof = backuplist.profile(self.cfg, key)      # without its own list: the standard folders
        if (prof["folders"] != self.cfg.get("source_folders")
                or prof["keep_structure"] != bool(self.cfg.get("keep_structure", False))
                or prof["dcim_keep"] != bool(self.cfg.get("dcim_keep", False))):
            self.cfg["source_folders"] = list(prof["folders"])
            self.cfg["keep_structure"] = bool(prof["keep_structure"])
            self.cfg["dcim_keep"] = bool(prof["dcim_keep"])
            for box, on in ((self.keep_structure_check, self.cfg["keep_structure"]),
                            (self.dcim_keep_check, self.cfg["dcim_keep"])):
                box.blockSignals(True)
                box.setChecked(on)
                box.blockSignals(False)
            config.save(self.cfg)
            self._fill_folder_list()
        self._update_dcim_check()

    def _set_folders(self, folders):
        self.cfg["source_folders"] = list(folders)
        # chosen before the phone name and owner are known: kept for the backup they then name
        # (user 2026-12-24, Windows: the choice was replaced by "DCIM/Camera" when the phone connected)
        self._folders_unsaved = not self._profile_key()
        self._save_profile()
        self._fill_folder_list()

    def _add_camera_folder(self):
        folders = list(self.cfg.get("source_folders") or [])
        if CAMERA_FOLDER not in folders:
            folders.insert(0, CAMERA_FOLDER)
        self._set_folders(folders)

    def _remove_folder(self):
        names = {it.data(Qt.UserRole) or it.text() for it in self.folder_list.selectedItems()}
        if not names:
            QMessageBox.information(self, tr("Remove"), tr("Select one or more folders in the list first "
                                                       "(Ctrl- or Shift-click, or “Select all”)."))
            return
        self._set_folders([f for f in self.cfg.get("source_folders") or [] if f not in names])

    def _choose_folders(self):
        src = self.source
        current = list(self.cfg.get("source_folders") or ["DCIM/Camera"])
        # user 2026-12-20: without "Other folders than Camera …" ticked only the DCIM folders
        only_dcim = not self.keep_structure_check.isChecked()
        roots = ["DCIM"] if only_dcim else None
        note = (tr("Only the camera folders (DCIM) are shown. For other folders – screenshots, "
                   "WhatsApp, downloads … – first tick “Other folders than Camera …” below the list.")
                if only_dcim else None)
        dlg = FolderDialog(self, [], current, src is not None, loading=src is not None, note=note)
        state = {"keep": current, "dropped": []}

        def on_loaded(d, candidates):
            if "DCIM" in (roots or ["DCIM"]):     # the sub-folders of DCIM found (2026-12-24)
                self._dcim_subs_now = list(getattr(candidates, "dcim_subs", ()) or ())
                self._note_dcim_subs(self._profile_key(), self._dcim_subs_now)
            # judged by every folder of the phone, also those not offered (no photos/videos, 2026-12-24)
            keep, dropped = _split_by_phone(current, list(candidates) + list(getattr(candidates, "existing", ())),
                                            roots)   # never another phone's
            state.update(keep=keep, dropped=dropped)
            if dropped:
                d.remove(dropped)
                QMessageBox.information(
                    d, tr("Folders on the phone"),
                    trp("%d folder in the list is not on this phone (probably from another "
                        "phone) and was left out:",
                        "%d folders in the list are not on this phone (probably from another "
                        "phone) and were left out:", len(dropped), len(dropped))
                    + "\n\n" + "\n".join(dropped[:15])
                    + ("\n…" if len(dropped) > 15 else ""))

        dlg.on_loaded = on_loaded
        if src is not None:
            self.load_phone_folders(src, dlg, roots)
        if dlg.exec() == QDialog.Accepted:
            self._set_folders(dlg.folders() or [CAMERA_FOLDER])
        elif state["dropped"]:
            self._set_folders(state["keep"] or [CAMERA_FOLDER])

    def load_phone_folders(self, src, dlg, roots=None):
        """Read the phone's folders for an open FolderDialog. Over ADB in an own thread: every
        call is its own adb process, so it need not wait for a job in the queue (a pairing, a
        background check … – user 2026-12-20: ~2 minutes). Other connections are not made for
        two threads at once and go through the queue as before; the window is open meanwhile."""
        def read():
            try:
                return phone_folders(src, roots), None
            except Exception as e:  # noqa: BLE001 - shown in the window
                return [], str(e) or e.__class__.__name__

        if isinstance(src, AdbSource):
            threading.Thread(target=lambda: dlg.loaded.emit(*read()), daemon=True).start()
        else:
            self.run_job(read, lambda r: dlg.loaded.emit(*r), busy=False)

    # ------------------------------------------------------------------ backup
    def _update_preview(self):
        owner = self.owner_edit.text().strip()
        phone = self.phone_edit.text().strip()
        dests = self.dest_list.selected_paths()
        if not dests:
            self.preview.setText(f"<i>{tr('No destination ticked.')}</i>")
            return
        name = setfolders.rel(phone or tr("<phone>"), owner or tr("<owner>"))   # Owner/Phone
        lines = []
        for d in dests:
            ok = os.path.isdir(d)
            p = html.escape(str(Path(d) / name))
            plan = self._plan_preview(d, name)
            lines.append(f"{p}  <span style='color:{GRAY}'>– {html.escape(plan)}</span>" if ok else
                         f"<span style='color:{GRAY}'>{tr('%s (drive not connected – skipped)', p)}</span>")
        self.preview.setText(f"<b>{tr('Files will be saved to:')}</b><br>" + "<br>".join(lines))

    def _plan_preview(self, base, name):
        from . import plans
        set_dir = Path(base) / name
        have = plans.folder_plan(set_dir)
        plan = have or plans.plan_of(self.cfg, base)
        if plan == plans.SIMPLE:
            return tr("Simple (one folder, new files are added)")
        runs = []
        if have == plans.GFS:
            cat = Catalog(set_dir)
            runs = cat.runs()
            cat.close()
        mode, _why = gfs.choose(runs)
        return tr("Grandfather-Father-Son – this backup will be: %s (%s)", tr(gfs.ROLE[mode]), mode)

    def _mount_selected(self, location_list):
        """Mount ticked drives that are attached but not mounted yet."""
        msgs = mount_for_paths_status(location_list.selected_paths())
        _log_mount_msgs(msgs)
        if msgs:
            location_list.update_status()
            self._update_preview()

    def _start_backup(self, folders_once=None):
        """folders_once: back up these phone folders this time (the standard folders stay)."""
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self._mount_selected(self.dest_list)
        finally:
            QApplication.restoreOverrideCursor()
        owner = self.owner_edit.text().strip()
        phone = self.phone_edit.text().strip()
        dests = self.dest_list.selected_available()
        folders = list(folders_once or self.cfg.get("source_folders") or [])
        problems = []
        if not folders:
            problems.append(tr("Choose at least one folder on the phone (e.g. “Camera”)."))
        if not owner:
            problems.append(tr("Enter the owner's name."))
        if self.source is None:
            problems.append(tr("Connect the phone (or click “Connect phone”)."))
        if not phone:
            problems.append(tr("Enter the name of the smartphone."))
        if not dests:
            problems.append(tr("Tick at least one connected destination drive."))
        if problems:
            if self._auto_mode:
                ui.warn(tr("Automatic backup not started: %s", " ".join(problems)))
                self._auto_mode = False
                return
            QMessageBox.warning(self, tr("Cannot start yet"), "\n".join(problems))
            return
        src = self.source
        for d in dests:                       # old 'Phone - Owner' folders -> Owner/Phone first,
            setfolders.relocate(d, self.cfg)  # so the phone check sees the existing backup
        parents = [Path(d) / setfolders.rel(phone, owner) for d in dests]
        self._phone_listing = None
        confirmed = self._check_phone(src, phone, owner, parents, folders)
        if confirmed is not None:
            checked = self._check_folders(src, folders, keep_list=folders_once is None)
            if checked is None:
                return
            if list(checked) != list(folders):   # other folders: the phone's list is read again
                self._phone_listing = None
            folders = checked
        if confirmed is None:
            return
        pid, results = confirmed
        # old month folders: asked only in a backup started by hand – an automatic backup leaves
        # them as they are (nothing is changed without a choice; user 2026-11-23)
        if not self._auto_mode and not ask_layout(self, self.cfg, parents):
            return
        listing = None
        no_window, self._no_start_window = getattr(self, "_no_start_window", False), False
        # how many files are new, how long (with "Skip check") – not after a tap on "Back up now" on the
        # phone / here: that tap was the start (user 2026-11-23: the window waited for "Start backup",
        # looked like a finished update and the 2 new photos were not backed up)
        if not self._auto_mode and not no_window:
            from . import gui_precheck
            header, warn = getattr(self, "_start_question", ("", False))
            res = gui_precheck.ask(self, src, folders, dests, setfolders.rel(phone, owner), self.cfg,
                                   header, warn, listing=getattr(self, "_phone_listing", None))
            if res is False:
                return
            listing = res.listing if res is not None else None
        self.cfg["owner"] = owner
        self._save_profile()
        self.last_folder = str(parents[0])
        self._running_backup = (phone, owner, folders, list(self.dest_list.selected_paths()))
        ui.title(tr("Backup %s – %s", phone, owner))

        guard = None
        if isinstance(src, CompanionSource):
            guard = AppGuard(src.client, "wifi")
        elif isinstance(src, AdbSource) and getattr(src, "link", None):
            guard = AppGuard(src.link.client, "wifi-adb" if src.wireless else "usb")
        guards = [guard]
        auto = self._auto_mode
        # the connection may change during the backup (user request 2026-11-23): plugging in the USB
        # cable continues over the cable; a pulled cable / lost Wi-Fi waits for another way (Wi-Fi)
        switch = SourceSwitch(patience=self._reconnect_patience)
        self._switch = switch
        self._switch_phone = src.device_name or phone
        self._switched_to = None
        self._switch_offered = None

        def on_switch(old, new):            # backup thread, between two files
            if guards[0]:
                guards[0].stop_beats()
            if isinstance(new, CompanionSource):              # phone app over Wi-Fi
                guards[0] = AppGuard(new.client, "wifi")
            else:                                             # USB cable / Wireless debugging
                link, _why = link_over_cable(new, self.cfg)
                new.link = link
                guards[0] = AppGuard(link.client, "wifi-adb" if new.wireless else "usb") if link else None
            if guards[0]:
                guards[0].start()
            self._switched_to = new
            ui.info(tr("Connection switched to %s", tr(new.kind)))
            self.bridge.backup_conn.emit(new)   # the status shows the new connection (user 2026-12-24)
        self._switch_cb = on_switch

        guard_src = [src]
        self._extra_lanes = []

        def on_change(live):                # backup thread: the connections copying now (lanes.py)
            if not live:
                return
            best = next((s for s in live if isinstance(s, AdbSource) and not s.wireless), live[0])
            self._extra_lanes = [s for s in live if s is not best]
            if self._extra_lanes:
                self._lanes_used = True         # not one connection's speed: not remembered
            if best is not guard_src[0]:    # the phone app's guard follows the best connection
                guard_src[0] = best
                on_switch(None, best)
            else:
                self.bridge.backup_conn.emit(best)
            if not (isinstance(best, AdbSource) and not best.wireless):
                self._switch_offered = None     # the cable plugged in again counts
        parallel = bool(self.cfg.get("parallel_connections", True))
        if parallel:
            switch.on_change = on_change

        def job():
            if not src.is_connected():
                raise RuntimeError(tr("The phone is no longer connected - please reconnect it."))
            again = phoneid.identify(src)          # double check right before the first file
            if not phoneid.same_phone(pid, again):
                raise RuntimeError(tr("The phone changed after the check (%s → %s). Nothing was copied.",
                                      pid.label, again.label))
            for parent, result in zip(parents, results):
                phoneid.learn(parent, pid, result)
            ui.ok(tr("Phone checked twice: %s", pid.label)
                  + (tr(", serial %s", pid.serial) if pid.serial else "")
                  + (tr(", phone-app key verified") if pid.app_id else "") + ".")
            if guards[0]:                # the app switches the other connection off, "still here"
                guards[0].start()
            elif (isinstance(src, AdbSource) and src.wireless
                  and self.cfg.get("debugging_off_after", True)):
                try:                     # one connection per backup: USB debugging off
                    src.control("usb_debugging_off", timeout=10)
                except Exception:  # noqa: BLE001
                    pass
            try:
                return perform_backup(src, phone, owner, folders, dests, self.cfg,
                                      interactive=not auto, cancel=self.cancel_event,
                                      keep_structure=bool(self.cfg.get("keep_structure", False)),
                                      dcim_keep=bool(self.cfg.get("dcim_keep", False)),
                                      switch=switch, listing=listing, parallel=parallel)
            finally:
                self._switch = None
                self._extra_lanes = []
                if guards[0]:
                    off = bool(self.cfg.get("debugging_off_after", True))
                    last = self._switched_to or src
                    if self._keep_on_cable(last):
                        # any backup over the cable: USB debugging and backup mode stay on while the
                        # cable is in – the phone app switches them off 5 minutes after unplugging
                        # (automatic: user 2026-11-24; every backup: user 2026-12-20)
                        guards[0].end(switch_off=False)
                    elif off and isinstance(last, AdbSource) and getattr(last, "link", None):
                        # over the cable / Wireless debugging: NOT /guard/end first – it switched the
                        # debugging off, and the following "/done" (_backup_done) could no longer reach
                        # the phone: backup mode stayed on, "Allow backup" showed on, but no connection
                        # was possible (user 2026-11-22). "/done" ends backup mode AND the debugging.
                        guards[0].stop_beats()
                    else:
                        guards[0].end(switch_off=off)

        self._backup_t0 = time.time()        # "since" of the next "how many are new?" question
        self.run_job(job, self._backup_done, awake=N_("Backup"), log_dir=self.last_folder,
                     disks=list(dests))

    def _check_folders(self, src, folders, keep_list=True):
        """Folders of the list that are not on this phone (e.g. from another phone): say so and
        leave them out. Returns the folders to back up, or None (cancelled)."""
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            found = []
            for root in PHONE_FOLDER_ROOTS:
                found += [root] if src.folder_exists(root) else []
                found += src.list_subfolders(root)
            keep, drop = _split_by_phone(folders, found)
            drop = [f for f in drop if not src.folder_exists(f)]      # deeper folders: ask directly
            keep = [f for f in folders if f not in drop]
        except Exception:  # noqa: BLE001 - the backup itself reports missing folders
            return folders
        finally:
            QApplication.restoreOverrideCursor()
        if not drop:
            return folders
        if self._auto_mode:                   # automatic: the folders that are there, list unchanged
            return keep or None
        if not keep:
            QMessageBox.warning(self, tr("Folders on the phone"), tr("None of the chosen folders is on this "
                                "phone. Choose its folders with “Choose folders…”."))
            return None
        if QMessageBox.question(
                self, tr("Folders not on this phone"),
                trp("%d of the chosen folders is not on this phone (probably from another phone):",
                    "%d of the chosen folders are not on this phone (probably from another phone):",
                    len(drop), len(drop))
                + "\n\n" + "\n".join(drop[:15]) + ("\n…" if len(drop) > 15 else "")
                + "\n\n" + tr("Remove them from this backup's list and start?")) != QMessageBox.Yes:
            return None
        if keep_list:                  # the standard folders - not for a one-time choice
            self._set_folders(keep)
        return keep

    def _check_phone(self, src, phone, owner, parents, folders=()):
        """Is the connected phone the one this backup belongs to? Returns (PhoneId, results) or
        None (refused / cancelled). Also tells the user if the connection is not the fastest."""
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            pid = phoneid.identify(src)
        except Exception as e:  # noqa: BLE001
            QApplication.restoreOverrideCursor()
            if self._auto_mode:
                ui.warn(tr("Automatic backup not started: the phone could not be identified (%s).", e))
                return None
            QMessageBox.critical(self, tr("Phone check"), tr("The phone could not be identified:") + f"\n{e}")
            return None
        QApplication.restoreOverrideCursor()
        target = f"“{lastbackup.title({'owner': owner, 'phone': phone})}”"
        results = [phoneid.compare(phoneid.load(p), pid) for p in parents]
        if self._auto_mode:
            # automatic backups only for a phone that is certainly the one of this backup – over file
            # transfer (no serial number) the files must clearly match it (user test 2026-11-23)
            if phoneid.PROBABLE in results and phoneid.MISMATCH not in results and folders:
                try:
                    listing = src.list_files(folders)
                    self._phone_listing = listing
                    ev = [(i, phoneid.overlap(src, listing[0], parents[i]))
                          for i, r in enumerate(results) if r == phoneid.PROBABLE]
                except Exception:  # noqa: BLE001 - without the comparison: not certain
                    ev = []
                if ev and all(o.strong for _i, o in ev):
                    results = list(results)
                    for i, _o in ev:
                        results[i] = phoneid.MATCH
                    ui.info(tr("%s: the photos and videos on the phone match this backup – it is the right phone.",
                               pid.label))
            if phoneid.MISMATCH in results or phoneid.PROBABLE in results or \
                    (not phoneid._same(pid.model, phone) and all(r == phoneid.NEW for r in results)):
                ui.warn(tr("Automatic backup not started: the phone could not be matched with certainty "
                           "to the backup %s – start it by hand once.", target))
                return None
            ui.info(tr("Automatic backup: %s – %s.", pid.label, target))
            return pid, results
        if phoneid.MISMATCH in results:
            QMessageBox.critical(
                self, tr("Wrong phone – backup NOT started"),
                (tr("The connected phone is a %s (serial %s), but the backup %s belongs to a different "
                    "phone.", pid.label, pid.serial, target) if pid.serial else
                 tr("The connected phone is a %s, but the backup %s belongs to a different phone.",
                    pid.label, target))
                + "\n\n" + tr("Nothing was copied. Connect the right phone, or choose the right "
                               "smartphone name and owner."))
            return None
        name_ok = phoneid._same(pid.model, phone)
        evidence = []                        # files in common with the backup (user request 2026-11-22)
        if phoneid.PROBABLE in results and folders:
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                listing = src.list_files(folders)
                self._phone_listing = listing             # the check before the backup reuses it
                evidence = [(i, phoneid.overlap(src, listing[0], parents[i]))
                            for i, r in enumerate(results) if r == phoneid.PROBABLE]
            except Exception:  # noqa: BLE001 - without the comparison: the plain question
                evidence = []
            finally:
                QApplication.restoreOverrideCursor()
        strong = bool(evidence) and all(o.strong for _i, o in evidence)
        if phoneid.PROBABLE in results:
            q = tr("The connected %s could only be compared by its model name (this "
                   "connection gives no serial number). Is it really the phone of %s?", pid.label, target)
            texts = [t for t in (phoneid.overlap_text(o) for _i, o in evidence) if t]
            if texts:
                q += "\n\n" + "\n\n".join(dict.fromkeys(texts))
        elif not name_ok and all(r == phoneid.NEW for r in results):
            q = tr("The connected phone is a %1$s, but the backup is named %2$s.\n\n"
                   "Only continue if this %1$s really is that phone (for example because you "
                   "gave it your own name).", pid.label, target)
        else:
            q = None
        if q is not None and phoneid.PROBABLE in results and strong and name_ok \
                and not (phoneid.MISMATCH in results):
            # the files on the phone clearly match this backup: no question (user decision 2026-11-23)
            ui.info(tr("%s: the photos and videos on the phone match this backup – it is the right phone.",
                       pid.label))
            results = list(results)
            for i, _o in evidence:
                results[i] = phoneid.MATCH
            q = None
        if q is not None:
            box = QMessageBox(QMessageBox.Warning, tr("Is this the right phone?"), q, parent=self)
            yes = box.addButton(tr("Yes, back up this %s", pid.model) if pid.model else
                                tr("Yes, back up this phone"), QMessageBox.AcceptRole)
            cancel = box.addButton(tr("Cancel"), QMessageBox.RejectRole)
            box.setDefaultButton(yes if strong else cancel)
            box.exec()
            if box.clickedButton() is not yes:
                return None
            if strong:                       # confirmed + clear evidence: the folder learns the phone
                results = list(results)
                for i, _o in evidence:
                    results[i] = phoneid.MATCH
        self._start_question = ("", False)
        one_click, self._one_click = getattr(self, "_one_click", False), False
        self._no_start_window = one_click    # "Jetzt sichern" / "Back up now": no "Start backup?" window either
        if one_click:                        # the click on "Update backup" was the "yes"
            ui.info(tr("Backup of %s starts – connection: %s.", pid.label, pid.connection))
            return pid, results
        on_cable = adbsetup.detect_usb_phone() if pid.connection != "usb-adb" else ""
        fastest, advice = phoneid.speed_advice(
            pid, phoneid.usb_speed_mbit() if (pid.connection == "usb-adb" or on_cable) else None,
            on_cable)
        how = {"usb-adb": tr("USB cable (USB debugging)"), "wifi-adb": tr("Wi-Fi (Wireless debugging)"),
               "app-wifi": tr("Wi-Fi (phone app)"), "mtp": tr("USB file transfer (MTP)")}.get(pid.connection,
                                                                                         pid.connection)
        text = (tr("Phone: %s", pid.label) + (tr("  ·  serial %s", pid.serial) if pid.serial else "")
                + (tr("  ·  phone-app key verified") if pid.app_id else "")
                + "\n" + tr("Backup: %s", target) + "\n" + tr("Connection: %s", how) + "\n\n" + advice)
        # asked together with "how many files are new" (gui_precheck, user request 2026-11-22)
        self._start_question = (text, not fastest)
        return pid, results

    @staticmethod
    def _keep_on_cable(src):
        """After a backup over the USB cable with the phone app: leave USB debugging and backup mode
        ("Allow backup") on – the phone app's guard switches them off 5 minutes after the cable is
        unplugged. Without the phone app there is no guard on the phone, so then debugging is switched
        off as before; over Wireless debugging too.
        User 2026-11-24: after an automatic backup; user 2026-12-20: after EVERY backup over the cable –
        a cancelled one could not be continued, and after a finished one the phone was gone although
        the cable was still in."""
        return isinstance(src, AdbSource) and not src.wireless and getattr(src, "link", None) is not None

    def _end_adb_session(self):
        """Backup mode on the phone off ("/done" over the phone app), then USB / Wireless debugging off;
        the phone counts as no longer connected."""
        src, self.source = self.source, None
        self._adb_retry_at = time.monotonic() + 30

        def off(src=src):
            link = getattr(src, "link", None)
            if link is not None:                # backup mode on the phone off, then debugging
                try:
                    link.client.request("POST", "/done", {})
                except Exception:  # noqa: BLE001 - phone gone: the guard there switches off
                    pass
                link.close()
            src.switch_off_debugging()

        threading.Thread(target=off, daemon=True).start()
        what = tr("Wireless debugging") if src.wireless else tr("USB debugging")
        ui.ok(tr("%s on the phone was switched off.", what))
        self._set_phone_status(tr("Backup done – %s on the phone was switched off. "
                                  "You can unplug the phone.", what), GRAY)

    def _backup_done(self, res):
        status, paths, results, verdict = res
        phone, owner, folders, dests = self._running_backup
        auto, self._auto_mode = self._auto_mode, False
        switched = getattr(self, "_switched_to", None) is not None
        if switched:                                  # continued over another connection
            self.source, self._switched_to = self._switched_to, None
            self._set_phone_status(self._conn_subtitle(self.source), GREEN)
        new = [r for r in results if r.newly_written]
        t = ui.last_transfer
        lanes_used, self._lanes_used = getattr(self, "_lanes_used", False), False
        if t and self.source is not None and not lanes_used:   # real speed of this connection, for the hints
            connspeed.remember(self.cfg, connspeed.current_key(adbsetup.source_key(self.source)),
                               t.get("bytes", 0), t.get("seconds", 0))
        if self.source is not None and not switched and not lanes_used and status.startswith("COMPLETED"):
            # the speed of the WHOLE backup – file list, copying, the check on every drive, the
            # reports (user 2026-12-24: "about 11 minutes", it took 17): the next estimate uses it
            secs = time.time() - (getattr(self, "_backup_t0", None) or time.time())
            connspeed.remember_backup(self.cfg, connspeed.current_key(adbsetup.source_key(self.source)),
                                      sum(r.sf.size for r in new), secs)
        lastbackup.record(self.cfg, phone, owner, folders, dests, len(new),
                          sum(r.sf.size for r in new), status,
                          model=getattr(self.source, "device_name", "") or "",
                          keep_structure=bool(self.cfg.get("keep_structure", False)),
                          started=getattr(self, "_backup_t0", None))
        key = setfolders.key(phone, owner)
        standard = backuplist.profile(self.cfg, key).get("folders") or []
        resumable = self._remember_resume(status, phone, owner, folders, standard, t)
        if status == "COMPLETED" and set(folders) >= set(standard):
            # the phone's last count ("6 photos … not backed up yet") is out of date now – the phone
            # is not asked again after the backup (backup mode is switched off), user 2026-11-23
            self._new_counts[key] = (0, 0, 0)
            self._update_home()
        if isinstance(self.source, CompanionSource):     # switch backup mode off on the phone
            src, self.source = self.source, None
            threading.Thread(target=src.finish, daemon=True).start()
            self._set_phone_status(tr("Backup done – backup mode on the phone was switched off."), GRAY)
        elif self._keep_on_cable(self.source):
            # the cable stays usable (user 2026-11-24 and 2026-12-20) – the phone app's guard switches
            # USB debugging and backup mode off 5 minutes after the cable is unplugged
            self._auto_cable_seen = self.source          # no automatic backup again over this connection
            self._set_phone_status(self._conn_subtitle(self.source), GREEN)
        elif isinstance(self.source, AdbSource) and self.cfg.get("debugging_off_after", True):
            self._end_adb_session()
        if auto:                                  # no window to click away (user request 2026-11-17)
            self._set_phone_status(tr("Automatic backup finished: %s", _status_text(verdict)), GRAY)
            ui.info(tr("Automatic backup finished: %s", _status_text(verdict)))
            shown = self.progress_label.text()
            QTimer.singleShot(60_000, lambda: self.progress_label.text() == shown and not self.busy
                              and self.progress_label.setText(""))
        else:
            self._finished(status, paths, verdict, N_("Backup"),
                           extra=(tr("Continue backup"), self._continue_backup) if resumable else None)
        self._fill_export_sources()
        from . import plans
        if status == "COMPLETED":                 # Grandfather-Father-Son drives: suggest cleanup
            name = setfolders.rel(phone, owner)
            for base in dests:
                set_dir = Path(base) / name
                if plans.folder_plan(set_dir) == plans.GFS:
                    self._cleanup_exports(after_export=True, tparent=set_dir)
            # no question any more (user 2026-11-22: "the app compares that"): every photo and video of
            # the phone's folders secured and SHA-256 checked on every drive = complete
            self._mark_complete_auto(phone, owner, [d for d in dests if (Path(d) / name).is_dir()],
                                     results, verdict)

    # ---- continue a stopped backup (user request 2026-12-20, simple variant): the same backup is
    # started again – files already on the drives are skipped (as with "Update backup"), the file
    # that was cut off is copied again from its start.
    def _remember_resume(self, status, phone, owner, folders, standard, transfer):
        """After a backup: remember a stopped/cancelled one (cfg["resume_backup"]), forget it after a
        finished one. True if it can be continued."""
        key = setfolders.key(phone, owner)
        st = str(status or "")
        old = self.cfg.get("resume_backup")
        if not st.startswith(("ABORTED", "CANCELLED")):
            if old and old.get("key") == key:
                self.cfg.pop("resume_backup", None)
                config.save(self.cfg)
            return False
        t = transfer or {}
        self.cfg["resume_backup"] = {
            "key": key, "phone": phone, "owner": owner,
            "model": getattr(self.source, "device_name", "") or getattr(self, "_switch_phone", "") or phone,
            "folders_once": None if set(folders) >= set(standard) else list(folders),
            "done": int(t.get("files") or 0), "total": int(t.get("total_files") or 0)}
        config.save(self.cfg)
        self._resume_asked = set()
        return True

    def _resume_phone_here(self, r):
        src = self.source
        name = getattr(src, "device_name", "") or "" if src is not None else ""
        return bool(name) and (lastbackup._same_phone(name, r.get("model")) or lastbackup._same_phone(name, r["phone"]))

    def _continue_backup(self):
        """"Continue backup": at once if the phone is connected, else as soon as it is."""
        r = self.cfg.get("resume_backup")
        if not r or self.busy:
            return
        if not self._resume_phone_here(r):
            self._resume_wanted = True
            self._set_phone_status(tr("Connect %s again – the stopped backup then continues.",
                                      lastbackup.title(r)), ORANGE)
            return
        self._resume_wanted = False
        # the click on "Continue backup" was the "yes": no "Start backup?" window again (user 2026-12-20)
        self._one_click = True
        try:
            self._update_latest(r["key"], folders_once=r.get("folders_once"))
        finally:
            if not self.busy:
                self._one_click = False

    def _offer_resume(self):
        """The phone of a stopped backup is connected: continue it? (asked once per program start)"""
        r = self.cfg.get("resume_backup")
        if not r or self.busy or self.connecting or self._auto_mode or not self._resume_phone_here(r):
            return
        if r["key"] not in (self.cfg.get("phones") or {}):            # backup removed from the list
            self.cfg.pop("resume_backup", None)
            config.save(self.cfg)
            return
        if getattr(self, "_resume_wanted", False):                    # "Continue backup" was clicked
            self._continue_backup()
            return
        asked = getattr(self, "_resume_asked", None)
        if asked is None:
            asked = self._resume_asked = set()
        if r["key"] in asked:
            return
        if QApplication.activeModalWidget() is not None:              # another question first
            QTimer.singleShot(3000, self._offer_resume)
            return
        asked.add(r["key"])
        text = tr("The last backup of %s was stopped before it was finished.", lastbackup.title(r))
        if r.get("total"):
            text += " " + tr("%d of %d files were done.", min(r.get("done", 0), r["total"]), r["total"])
        text += "\n\n" + tr("Continue it now? Files that are already on the backup drives are skipped.")
        box = QMessageBox(QMessageBox.Question, tr("Continue backup?"), text, parent=self)
        yes = box.addButton(tr("Continue backup"), QMessageBox.AcceptRole)
        box.addButton(tr("Later"), QMessageBox.RejectRole)
        drop = box.addButton(tr("Do not continue"), QMessageBox.DestructiveRole)
        box.setDefaultButton(yes)
        box.exec()
        if box.clickedButton() is yes:
            self._continue_backup()
        elif box.clickedButton() is drop:
            self.cfg.pop("resume_backup", None)
            config.save(self.cfg)

    def _mark_complete_auto(self, phone, owner, drives, results, verdict):
        """After a backup from the phone: when every photo and video of the backed-up phone folders
        is on the drives (no file with errors, every drive reachable – the verdict says "everything
        copied correctly"), the backup counts as complete; the other drives of the backup are
        compared with it (Manage backups → Backup drives / Overview). Nothing is asked."""
        if not drives or not str(verdict).startswith("EVERYTHING"):
            return
        completeness.mark_complete(self.cfg, backup_parent_name(phone, owner), drives)
        ui.ok(tr("Every photo and video from the phone is in the backup and checked with SHA-256 – "
                 "the backup is complete."))

    def _job_time(self):
        j = getattr(self, "_job", None)
        return ui.human_duration(time.monotonic() - j["t0"]) if j else "–"

    def _job_summary(self):
        """'Time … · Copied … · Average speed …' of the job that just ended."""
        parts = [tr("Time: %s", self._job_time())]
        t = ui.last_transfer
        if t and t["bytes"]:
            parts.append(trp("Copied: %s file, %s", "Copied: %s files, %s", t["files"],
                             f"{t['files']:,}", ui.human_size(t["bytes"])))
            parts.append(tr("Average speed: %s/s", ui.human_size(t["bytes"] / max(t["seconds"], 0.001))))
        elif t:
            parts.append(tr("Nothing new to copy"))
        return parts

    def _save_job_log(self, outcome):
        """The window log of this job as a text file (also when the job stopped with an error)."""
        from .adbdownload import data_dir
        from .report import logs_dir
        j = self._job
        lines = self.log.toPlainText().split("\n")[j["log_from"]:]
        text = (f"{APP_NAME} – {tr(j['name'])} {outcome}\n"
                + "\n".join(f"  {x}" for x in self._job_summary()) + "\n\n"
                + "\n".join(lines) + "\n")
        name = time.strftime(f"{j['name']} log %Y-%m-%d %H-%M-%S.txt", time.localtime(j["started"]))
        # in the Logs folder of the backup (user request 2026-11-11); the app's data folder when
        # there is none (Google Drive jobs) or the drive cannot be written (e.g. unplugged)
        places = ([logs_dir(j["log_dir"])] if j.get("log_dir") and Path(j["log_dir"]).is_dir() else []) \
            + [Path(data_dir()) / "logs"]
        err = None
        for d in places:
            try:
                d.mkdir(parents=True, exist_ok=True)
                p = d / name
                p.write_text(text, encoding="utf-8")
                return p
            except OSError as e:
                err = e
        ui.warn(tr("Could not write the log file: %s", err))
        return None

    def _finished(self, status, paths, verdict, what, good=None, extra=None, left_out=()):
        """extra: (button text, function) – one more button in the result window.
        left_out: [(path, phone model)] – files of another phone an import left out, listed in a
        scrolling box below the text (user request 2026-12-26)."""
        html_reports = [p for p in paths if str(p).endswith(".html")]
        if html_reports:
            self.last_report = str(html_reports[0])
            self.report_btn.setEnabled(True)
        if self.last_folder:
            self.folder_btn.setEnabled(True)
        summary = self._job_summary()
        what_t, status_t = tr(what), _status_text(status)      # `what`: an N_() text
        self.progress_label.setText(f"{what_t}: {status_t}  ·  " + "  ·  ".join(summary))
        ui.info(f"{what_t}: " + " · ".join(summary))
        txt = [p for p in paths if str(p).endswith(".txt")]
        log = txt[0] if txt else (self._save_job_log(status_t.lower()) if getattr(self, "_job", None) else None)
        if log:
            ui.info(tr("Log file (report): %s", log))
        if good is None:
            good = _verdict_good(verdict)        # compared in English, not the shown text
        if good:
            self.progress.setValue(1000)
        text = (f"{_status_text(verdict)}\n\n" + tr("Status: %s", status_t) + "\n\n" + "\n".join(summary)
                + ("\n\n" + tr("Log file (report): %s", log) if log else ""))
        st = str(status or "")                   # English status: the title says what happened (2026-11-23)
        title = (tr("%s cancelled", what_t) if st.startswith("CANCELLED") else
                 tr("%s stopped", what_t) if st.startswith("ABORTED") else tr("%s finished", what_t))
        if left_out:
            text += "\n\n" + trp("%d photo/video was made by another phone and was left out – it is still "
                                  "in the source folder:",
                                  "%d photos/videos were made by another phone and were left out – they "
                                  "are still in the source folder:", len(left_out), len(left_out))
        box = QMessageBox(QMessageBox.Information if good else QMessageBox.Warning, title, text, parent=self)
        extra_btn = box.addButton(extra[0], QMessageBox.AcceptRole) if extra else None
        open_btn = box.addButton(tr("Open report"), QMessageBox.AcceptRole) if html_reports else None
        log_btn = box.addButton(tr("Open log file"), QMessageBox.ActionRole) if log else None
        box.addButton(QMessageBox.Close)
        if left_out:
            box.setDetailedText("\n".join(f"{Path(path).name}  –  {model}   ({Path(path).parent})"
                                          for path, model in left_out))
            mine = {b for b in (extra_btn, open_btn, log_btn) if b is not None}
            for b in box.buttons():        # the list open at once – it scrolls inside the window
                if box.buttonRole(b) == QMessageBox.ActionRole and b not in mine:
                    QTimer.singleShot(0, b.click)
        if extra_btn is not None:
            box.setDefaultButton(extra_btn)
        box.exec()
        self._job = None
        if not self.busy:     # the result was in the window – the line at the bottom goes (user 2026-11-23)
            self.progress_label.setText("")
            self.progress.hide()
        if extra_btn is not None and box.clickedButton() is extra_btn:
            extra[1]()
        elif open_btn is not None and box.clickedButton() is open_btn:
            self._open(self.last_report)
        elif log_btn is not None and box.clickedButton() is log_btn:
            self._open(log)

    @staticmethod
    def _open(path):
        if path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    # ------------------------------------------------------------------ export
    def _export_sets(self):
        """{backup name: [copies]} – backups on the saved drives plus folders chosen with Browse…
        (Grandfather-Father-Son backups are not exported: they already keep older states.)"""
        from . import plans
        sets = {}
        for name, copies in self._backup_sets().items():
            simple = [p for p in copies if plans.folder_plan(p) != plans.GFS]
            if simple:
                sets[name] = simple
        for e in self.cfg.get("extra_export_sources", []):
            if os.path.isdir(e) and e not in sets.get(setfolders.key_of(e), []):
                sets.setdefault(setfolders.key_of(e), []).append(e)
        return sets

    def _fill_export_sources(self, select=None, mount=False):
        if mount:
            _log_mount_msgs(mount_for_paths_status(self.cfg.get("destinations", [])))
        cur_path = select or self.export_src.currentData()
        cur_name = setfolders.key_of(cur_path) if cur_path else self.export_set.currentText()
        self.export_set.blockSignals(True)
        self.export_set.clear()
        for name in sorted(self._export_sets()):
            self.export_set.addItem(name)
        idx = self.export_set.findText(cur_name) if cur_name else -1
        self.export_set.setCurrentIndex(idx if idx >= 0 else 0)
        self.export_set.blockSignals(False)
        self._fill_export_copies(select=cur_path)

    def _fill_export_copies(self, select=None):
        cur = select or self.export_src.currentData()
        self.export_src.blockSignals(True)
        self.export_src.clear()
        for p in self._export_sets().get(self.export_set.currentText(), []):
            self.export_src.addItem(p, p)
        idx = self.export_src.findData(cur) if cur else -1
        self.export_src.setCurrentIndex(idx if idx >= 0 else 0)
        self.export_src.setEnabled(self.export_src.count() > 1)
        self.export_src.blockSignals(False)
        self._refresh_export_info()

    def _update_export_size(self):
        src = self.export_src.currentData()
        self.export_size.setText(tr("Size of the backup: %s", f"<b>{describe_totals(backup_totals(src))}</b>")
                                 if src else "")

    def _browse_export_src(self):
        p = QFileDialog.getExistingDirectory(self, tr("Choose the backup folder (the folder named like the phone, e.g. “Pixel 10 Pro”)"),
                                             (self.cfg.get("destinations") or [str(Path.home())])[0])
        if not p:
            return
        if not is_backup_folder(p):
            QMessageBox.warning(self, tr("Secure backups"), tr("This is not a backup folder of this app.\n\nChoose the folder named "
                                "like the phone, e.g. “Pixel 10 Pro” (it contains the year folders)."))
            return
        extra = self.cfg.get("extra_export_sources", [])
        if p not in extra:
            self.cfg["extra_export_sources"] = extra + [p]
            config.save(self.cfg)
        self._fill_export_sources(select=p)

    def _export_target_parent(self, target=None):
        """(backup, target base, target folder) of the shown target (or `target`); None if it is
        not connected."""
        src = self.export_src.currentData()
        tgt = target or self.export_targets.current_path()
        if not src or not tgt or is_cloud(tgt) or not os.path.isdir(tgt):
            return src, None, None
        return src, tgt, Path(tgt) / setfolders.rel_of(src)

    def _target_mode(self, target):
        """The safety copy type of one target – each remembers its own (2026-12-14: two at once)."""
        cloud = is_cloud(target)
        mode = (self.cfg.get("export_modes") or {}).get(target) or (
            self.cfg.get("gdrive_export_mode", "mirror") if cloud else self.cfg.get("export_mode", "auto"))
        if mode not in ("mirror", "auto", "full", "differential", "incremental") or (mode == "mirror" and not cloud):
            mode = "mirror" if cloud else "auto"
        return mode

    # ---- cloud storage (Google Drive): a mirror, only new files, nothing deleted
    def _add_cloud(self, service):
        if service != "gdrive":
            return
        if not gdrive.is_configured(self.cfg):
            QMessageBox.information(self, "Google Drive", tr("Google Drive is not set up in this version yet "
                                                             "(the app's Google key is missing)."))
            return
        if gdrive.signed_in_email():
            self.export_targets.add_cloud(GDRIVE)
            self._gdrive_refresh_account()
            return
        if self._gdrive_blocked_by_hotspot():          # the sign-in page is on the internet too
            return
        if QMessageBox.question(
                self, tr("Add Google Drive"),
                tr("The backup is mirrored to Google Drive: same year/month folders "
                   "in “My Drive/%s”, each safety copy uploads only new files, and "
                   "nothing on Google Drive is ever deleted or overwritten.\n\nThe "
                   "app gets access ONLY to the files it uploads itself – nothing "
                   "else in your Google Drive.\n\nSign in with Google in the browser now?", gdrive.ROOT_NAME)) != QMessageBox.Yes:
            return
        ui.title(tr("Google Drive sign-in"))
        ui.info(tr("Finish the sign-in in the browser window (Cancel stops waiting)."))

        def job():
            try:
                return True, gdrive.sign_in(self.cfg, cancel=self.cancel_event)
            except Cancelled:
                return False, None                 # None = cancelled (no text compared)
            except gdrive.DriveError as e:
                return False, str(e)

        self.run_job(job, self._gdrive_signed_in)

    def _gdrive_signed_in(self, res):
        ok, text = res
        cancelled = not ok and text is None
        if cancelled:
            text = tr("Sign-in cancelled.")
        if ok:
            ui.ok(tr("Signed in to Google Drive as %s.", text))
            self.progress_label.setText(tr("Signed in to Google Drive."))
            self.export_targets.add_cloud(GDRIVE)
            self._gdrive_runs.clear()          # possibly another Google account
            self._gdrive_sets = None
            self._fill_restore_sets()
        else:
            ui.warn(text)
            self.progress_label.setText(text)
            if not cancelled:
                QMessageBox.warning(self, "Google Drive", text)
        self._gdrive_refresh_account()

    def _gdrive_refresh_account(self):
        self.export_targets.update_status()
        if not (gdrive.is_configured(self.cfg) and gdrive.signed_in_email()
                and GDRIVE in self.export_targets.paths()):
            return

        def get():
            # Direct Wi-Fi: this computer IS the network – no internet, nothing to ask Google
            if wireless.hotspot_active():
                return {"offline": True}
            try:
                return gdrive.Drive(self.cfg).account()
            except gdrive.DriveOffline:
                return {"offline": True}
            except gdrive.DriveError as e:
                return {"error": str(e)}

        self.run_job(get, self._gdrive_account_done, busy=False)

    def _gdrive_account_done(self, acct):
        if acct and "error" in acct:
            ui.warn(tr("Google Drive: %s", acct['error']))
        elif acct and acct.get("offline"):
            # not an error (backups need no internet) – just look again in a minute
            self.export_targets.cloud_info[GDRIVE] = acct
            if not getattr(self, "_gdrive_retry", False):
                self._gdrive_retry = True

                def again():
                    self._gdrive_retry = False
                    self._gdrive_refresh_account()
                QTimer.singleShot(60_000, again)
        else:
            self.export_targets.cloud_info[GDRIVE] = acct
        self.export_targets.update_status()
        self._refresh_export_info()

    # ---- export type: Google Drive has "Copy (mirror)" in addition to the HDD types
    def _show_modes(self, cloud):
        self.mode_buttons["mirror"].setVisible(cloud)
        cur = self.export_targets.current_path() if hasattr(self, "export_targets") else None
        if cur is not None and is_cloud(cur) == cloud:
            mode = self._target_mode(cur)
        else:
            key, default = ("gdrive_export_mode", "mirror") if cloud else ("export_mode", "auto")
            mode = self.cfg.get(key, default)
            if mode not in self.mode_buttons or (mode == "mirror" and not cloud):
                mode = default
        self.mode_buttons[mode].setChecked(True)

    def _mode(self):
        return [m for m, b in self.mode_buttons.items() if b.isChecked()][0]

    def _load_gdrive_runs(self, name, then=None):
        """Read the GFS exports of one phone on Google Drive (in the background)."""
        self._gdrive_runs[name] = "loading"

        def get():
            try:
                return gdrive_gfs.runs_of(name, self.cfg)
            except getattr(gdrive_gfs, "NoGfsBackup", ()):    # by type, not by its (translated) text
                return [], {}
            except gdrive.DriveOffline:
                return {"offline": True}
            except gdrive.DriveError as e:
                if "No Grandfather-Father-Son backup" in str(e):
                    return [], {}
                return {"error": str(e)}

        def done(res):
            if isinstance(res, dict):
                if "error" in res:                   # offline: nothing to report
                    ui.warn(tr("Google Drive: %s", res['error']))
                self._gdrive_runs.pop(name, None)
                return
            self._gdrive_runs[name] = res
            self._refresh_export_info()
            self._refresh_restore_runs()
            if then:
                then()

        self.run_job(get, done, busy=False)

    def _refresh_gdrive_export_info(self, src):
        self.export_mode_group.setVisible(True)
        self.export_cleanup_btn.setEnabled(False)
        self.export_runs.clear()
        mode = self._mode()
        name = setfolders.rel_of(src) if src else None       # Google Drive: 'Owner/Phone'
        signed = gdrive.signed_in_email()
        info, warn = [], []
        if mode == "mirror":
            for m in ("differential", "incremental"):
                self.mode_buttons[m].setEnabled(True)
            if name:
                for p in gdrive.last_reports(name):
                    it = QListWidgetItem(p.stem)
                    it.setData(Qt.UserRole, str(p))
                    it.setToolTip(tr("Double-click to open the report"))
                    self.export_runs.addItem(it)
            info.append(html.escape(tr("Google Drive: a copy of the backup in “My Drive/%s/%s” – only files "
                                       "that are not there yet are uploaded, nothing is deleted or overwritten.",
                                       gdrive.ROOT_NAME, name or tr("Backup"))))
        else:
            info.append(html.escape(tr(
                "Google Drive – Grandfather-Father-Son in “My Drive/%s/%s”. Every photo is stored "
                "once: new files are uploaded, a full or differential safety copy links to files "
                "already on Google Drive (shortcuts – no extra space, also to the Copy if there is one).",
                gdrive.ROOT_NAME, gdrive_gfs.folder_name(name) if name else tr("Backup"))))
            cached = self._gdrive_runs.get(name) if name else None
            if name and signed and cached is None:
                self._load_gdrive_runs(name)
                cached = "loading"
            if cached == "loading":
                info.append(tr("Reading the safety copies on Google Drive …"))
                for m in ("differential", "incremental"):
                    self.mode_buttons[m].setEnabled(False)
            elif cached:
                runs, sizes = cached
                act = gfs.active(runs)
                has_full = any(r.type == "full" and r.status == "COMPLETED" for r in act)
                for r in reversed(act):
                    self.export_runs.addItem(f"{r.folder}    {gfs.label(r)}    "
                                             + tr("%s stored", ui.human_size(sizes.get(r.id, 0)))
                                             + f"    [{_status_text(r.status)}]")
                self.export_cleanup_btn.setEnabled(bool(gfs.to_retire(runs)))
                for m in ("differential", "incremental"):
                    self.mode_buttons[m].setEnabled(has_full)
                if not has_full and mode in ("differential", "incremental"):
                    self.mode_buttons["full"].setChecked(True)
                    warn.append(tr("There is no full safety copy on Google Drive "
                                   "yet – the first safety copy must be a full one."))
                if mode == "auto":
                    m, why = gfs.choose(runs)
                    info.append(tr("This safety copy will be: %s (%s).", f"<b>{tr(gfs.ROLE[m])} – {m}</b>",
                                   html.escape(why)))
        if not src:
            warn.append(tr("No backup found – connect the backup drive and click “Refresh”, or use “Browse…”."))
        if not signed:
            warn.append(tr("Not signed in – click “Add to cloud storage” → Google Drive."))
        self.export_hint.setText("<br>".join(info + [f"<span style='color:{ORANGE}'>{html.escape(h)}</span>"
                                                     for h in warn]))

    def _gdrive_blocked_by_hotspot(self):
        """Google Drive is on the internet; with Direct Wi-Fi on, this computer has none. Explain
        it (and offer to switch Direct Wi-Fi off) instead of failing with a network error.
        Returns True when the Google Drive action must not start now."""
        if not wireless.hotspot_active():
            return False
        box = QMessageBox(QMessageBox.Information, tr("Google Drive needs the internet"), tr(
            "Direct Wi-Fi is on: this computer is running its own Wi-Fi network for the phone, so it "
            "is not in your normal Wi-Fi at the moment – and has no internet connection. Google Drive "
            "is on the internet, so it cannot be reached now.\n\n"
            "Do it in two steps:\n"
            "1. Back up the phone over Direct Wi-Fi (that needs no internet).\n"
            "2. Switch Direct Wi-Fi off – the computer goes back to your normal Wi-Fi – and then "
            "start the Google Drive action again."), parent=self)
        off = box.addButton(tr("Switch Direct Wi-Fi off now"), QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.exec()
        if box.clickedButton() is off:
            def done(res):
                ok, msg = res
                if ok:
                    ui.ok(tr("Direct Wi-Fi is off. As soon as the computer is back in your normal "
                             "Wi-Fi, start the Google Drive action again."))
                else:
                    ui.warn(tr("Direct Wi-Fi could not be switched off: %s", msg))
                self._gdrive_refresh_account()
            self.run_job(wireless.stop_hotspot, done, busy=False)
        return True

    def _cleanup_gdrive(self, name, after_export=False):
        cached = self._gdrive_runs.get(name)
        if not isinstance(cached, tuple):
            return
        runs, sizes = cached
        retire = gfs.to_retire(runs)
        if not self._confirm_cleanup(retire, sizes, f"Google Drive: {gdrive_gfs.folder_name(name)}",
                                     after_export):
            return
        ids = [r.id for r in retire]
        if self._gdrive_blocked_by_hotspot():
            return
        ui.title(tr("Clean up Google Drive: %s", gdrive_gfs.folder_name(name)))

        def done(res):
            removed, problems, freed = res
            self._cleanup_done((removed, problems), freed)
            self._gdrive_runs.pop(name, None)
            self._load_gdrive_runs(name)
            self._gdrive_refresh_account()

        self.run_job(lambda: gdrive_gfs.remove_runs(name, self.cfg, ids), done, awake=N_("Clean up"))

    def _refresh_export_info(self):
        self._update_export_size()
        cur = self.export_targets.current_path()
        if cur and is_cloud(cur):
            self._show_modes(cloud=True)
            self._refresh_gdrive_export_info(self.export_src.currentData())
            return
        self._show_modes(cloud=False)
        self.export_mode_group.setVisible(True)
        src, tgt, tparent = self._export_target_parent()
        self.export_runs.clear()
        runs = []
        if tparent and has_catalog(tparent):
            cat = Catalog(tparent)
            runs = cat.runs()
            cat.close()
        act = gfs.active(runs)
        has_full = any(r.type == "full" and r.status == "COMPLETED" for r in act)
        for r in reversed(act):
            self.export_runs.addItem(f"{r.folder}    {gfs.label(r)}    [{_status_text(r.status)}]")
        self.export_cleanup_btn.setEnabled(bool(tparent) and bool(gfs.to_retire(runs)))
        for m in ("differential", "incremental"):
            self.mode_buttons[m].setEnabled(has_full)
        hints, info = [], []
        if not src:
            hints.append(tr("No backup found – connect the backup drive and click “Refresh”, or use “Browse…”."))
        if not tgt:
            hints.append(tr("Choose a connected safety copy drive."))
        sel = self.export_targets.selected_paths()
        if len(sel) > 1:
            info.append(tr("This safety copy goes to both ticked places, one after the other: %s.",
                           html.escape(" + ".join("Google Drive" if is_cloud(t) else t for t in sel))))
        if tparent and has_catalog(tparent):
            un = [r for r in act if export_unfinished(r)]
            if un and un[-1] is act[-1]:
                info.append(tr("The safety copy of %s did not finish – the next one continues it.",
                               html.escape(un[-1].started)))
        if src and tgt and not has_full and not self.mode_buttons["auto"].isChecked():
            self.mode_buttons["full"].setChecked(True)
            hints.append(tr("There is no full safety copy on this drive yet – the first safety copy must be a full one."))
        if src and tgt and self.mode_buttons["auto"].isChecked():
            mode, why = gfs.choose(runs)
            info.append(tr("This safety copy will be: %s (%s).", f"<b>{tr(gfs.ROLE[mode])} – {mode}</b>",
                           html.escape(why)))
        if src and tgt and same_volume(src, tgt):
            hints.append(tr("WARNING: the safety copy drive is the same drive as the "
                            "backup – this does not protect against a drive failure."))
        self.export_hint.setText("<br>".join(info + [f"<span style='color:{ORANGE}'>{html.escape(h)}</span>"
                                                     for h in hints]))

    def _export_mode_clicked(self, _id):
        mode = self._mode()
        cur = self.export_targets.current_path()
        self.cfg["gdrive_export_mode" if cur and is_cloud(cur) else "export_mode"] = mode
        if cur:
            self.cfg.setdefault("export_modes", {})[cur] = mode
        config.save(self.cfg)
        self._refresh_export_info()

    def _cleanup_exports(self, after_export=False, tparent=None):
        """GFS cleanup: list the exports the scheme retires, delete only after confirmation.
        tparent: a Grandfather-Father-Son folder (second storage or backup drive)."""
        if tparent is None:
            cur = self.export_targets.current_path()
            if cur and is_cloud(cur):
                src = self.export_src.currentData()
                if src:
                    self._cleanup_gdrive(setfolders.rel_of(src), after_export)
                return
            _src, _tgt, tparent = self._export_target_parent()
        if not tparent or not has_catalog(tparent):
            return
        cat = Catalog(tparent)
        runs = cat.runs()
        cat.close()
        retire = gfs.to_retire(runs)
        sizes = {r.id: folder_size(Path(tparent) / r.folder) for r in retire}
        if not self._confirm_cleanup(retire, sizes, str(tparent), after_export):
            return
        total = sum(sizes.values())
        ids = [r.id for r in retire]
        ui.title(tr("Clean up %s", tparent))
        # deleting many GB on a HDD takes a while: in the background, computer kept awake
        self.run_job(lambda: remove_runs(tparent, ids), lambda res: self._cleanup_done(res, total),
                     awake=N_("Clean up"), log_dir=str(tparent))

    def _confirm_cleanup(self, retire, sizes, where, after_export):
        if not retire:
            if not after_export:
                QMessageBox.information(self, tr("Clean up"), tr("Nothing to clean up – every safety copy is "
                                        "still kept by the Grandfather-Father-Son scheme."))
            return False
        total = sum(sizes.get(r.id, 0) for r in retire)
        k = gfs.KEEP
        lines = "\n".join(f"  {r.folder}  –  {gfs.label(r)}, {ui.human_size(sizes.get(r.id, 0))}" for r in retire)
        box = QMessageBox(QMessageBox.Question, tr("Clean up old safety copies"),
                          tr("The Grandfather-Father-Son scheme keeps the newest "
                             "%d full, %d differential and %d incremental safety "
                             "copies (and everything they need for a restore).",
                             k['full'], k['differential'], k['incremental']) + "\n\n"
                          + trp("In %s\nthis %d older backup is no longer needed (%s):",
                                "In %s\nthese %d older backups are no longer needed (%s):",
                                len(retire), where, len(retire), ui.human_size(total))
                          + f"\n\n{lines}\n\n"
                          + tr("Delete them now? Their states can then no longer be restored. "
                               "The backup itself is not touched."), parent=self)
        yes = box.addButton(tr("Delete these safety copies"), QMessageBox.DestructiveRole)
        box.addButton(tr("Keep them"), QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is not yes:
            ui.info(tr("Old safety copies kept."))
            return False
        return True

    def _cleanup_done(self, res, total):
        removed, problems = res
        for f in removed:
            ui.ok(tr("Removed old backup %s", f))
        for pr in problems:
            ui.warn(pr)
        ui.info(tr("Clean up: %d removed, %s freed.", len(removed), ui.human_size(total)))
        self.progress_label.setText(trp("Clean up: %d old backup removed, %s freed.",
                                        "Clean up: %d old backups removed, %s freed.",
                                        len(removed), len(removed), ui.human_size(total)))
        self._job = None
        self._refresh_export_info()
        self._fill_restore_sets()

    def _start_export(self):
        """Secure the chosen backup to the ticked target(s) – one, or two at once (user request
        2026-12-14), one after the other in one job; each target keeps its own type."""
        sel = self.export_targets.selected_paths()
        if not sel:
            QMessageBox.warning(self, tr("Cannot start yet"), tr("Tick a safety copy drive or cloud storage."))
            return
        if any(not is_cloud(t) for t in sel):
            self._mount_selected(self.export_targets)
        self._fill_export_sources()
        src = self.export_src.currentData()
        if not src:
            QMessageBox.warning(self, tr("Cannot start yet"), tr("Choose a backup first."))
            return
        steps, layout, missing = [], [src], []
        for t in sel:
            mode = self._target_mode(t)
            if is_cloud(t):
                if self._gdrive_blocked_by_hotspot():
                    return
                if not gdrive.signed_in_email():
                    QMessageBox.warning(self, tr("Cannot start yet"), tr("Sign in to Google Drive first "
                                        "(“Add to cloud storage” → Google Drive)."))
                    return
                name = setfolders.rel_of(src)
                if mode != "mirror" and self._gdrive_runs.get(name) == "loading":
                    QMessageBox.information(self, tr("Safety copy"), tr("Still reading the safety copies on "
                                                                     "Google Drive – please try again in a moment."))
                    return
                if mode == "mirror":
                    fn = (lambda: gdrive.perform_drive_export(src, self.cfg, cancel=self.cancel_event))
                else:
                    fn = (lambda m=mode: gdrive_gfs.perform_drive_gfs_export(src, self.cfg, m,
                                                                            cancel=self.cancel_event))
                steps.append({"target": t, "label": "Google Drive", "mode": mode, "run": fn, "name": name})
                continue
            if not os.path.isdir(t):
                missing.append(t)
                continue
            tparent = Path(t) / setfolders.rel_of(src)
            if same_volume(src, t) and QMessageBox.question(
                    self, tr("Same drive"), tr("The safety copy drive %s is the same drive as the backup.\n"
                                               "Continue anyway?", t)) != QMessageBox.Yes:
                return
            layout.append(tparent)
            steps.append({"target": t, "label": t, "mode": mode, "tparent": tparent,
                          "run": (lambda t=t, m=mode: perform_export(src, t, m, self.cfg, cancel=self.cancel_event))})
        if missing:
            text = tr("Not connected: %s", ", ".join(missing))
            if not steps:
                QMessageBox.warning(self, tr("Cannot start yet"),
                                    text + "\n\n" + tr("Connect the drive (or network drive) and try again."))
                return
            if QMessageBox.question(self, tr("Safety copy"), text + "\n\n" + tr(
                    "Secure only to %s now?", ", ".join(s_["label"] for s_ in steps))) != QMessageBox.Yes:
                return
        if not ask_layout(self, self.cfg, layout):       # which old month folders are kept
            return
        drives = [s_ for s_ in steps if "tparent" in s_]
        self.last_folder = str(drives[0]["tparent"]) if drives else None
        for s_ in steps:
            m = s_["mode"]
            ui.title(tr("Safety copy (%s) of %s to %s",
                        tr("Grandfather-Father-Son") if m == "auto" else tr("copy") if m == "mirror" else m,
                        src, s_["label"]))

        def work():
            out = []
            for s_ in steps:
                if self.cancel_event.is_set():
                    break
                if len(steps) > 1:
                    ui.info(tr("—— Safety copy to %s ——", s_["label"]))
                try:
                    out.append((s_, s_["run"](), None))
                except Exception as e:  # noqa: BLE001 - the other target is secured all the same
                    if len(steps) == 1:
                        raise
                    ui.error(tr("Safety copy to %s: %s", s_["label"], e))
                    out.append((s_, None, e))
            return out

        self.run_job(work, self._export_done, awake=N_("Safety copy"),
                     log_dir=str(drives[0]["tparent"]) if drives else None)

    def _export_done(self, results):
        cloud = [s_ for s_, _r, _e in results if "tparent" not in s_]
        if not cloud:
            self.folder_btn.setEnabled(bool(self.last_folder))
        if len(results) == 1 and results[0][2] is None:
            status, paths, verdict = results[0][1]
            self._finished(status, paths, verdict,
                           N_("Google Drive safety copy") if cloud else N_("Safety copy"))
        else:
            lines, paths, statuses, good = [], [], [], True
            for s_, res, err in results:
                if err is not None:
                    lines.append(f"• {s_['label']}: " + tr("not done – %s", err))
                    statuses.append("STOPPED")
                    good = False
                    continue
                st, p, v = res
                paths += list(p or [])
                statuses.append(st)
                good = good and _verdict_good(v)
                lines.append(f"• {s_['label']}: {_status_text(v)}")
            status = next((x for x in statuses if x != "COMPLETED"), "COMPLETED")
            self._finished(status, paths, "\n\n".join(lines), N_("Safety copy"), good=good)
        for s_, res, _err in results:                   # what is shown, then the clean-up offers
            if "tparent" in s_:
                if res and res[0] == "COMPLETED":
                    self._cleanup_exports(after_export=True, tparent=s_["tparent"])
            elif s_["mode"] != "mirror":
                name = s_["name"]
                self._gdrive_runs.pop(name, None)
                self._gdrive_sets = None
                after = ((lambda n=name: self._cleanup_gdrive(n, after_export=True))
                         if res and res[0] == "COMPLETED" else None)
                self._load_gdrive_runs(name, then=after)
        if cloud:
            self._gdrive_refresh_account()
        self._refresh_export_info()
        self._fill_restore_sets()

    # ------------------------------------------------------------------ restore
    def _fill_restore_sets(self, select=None):
        cur = select or self.restore_set.currentData()
        self.restore_set.blockSignals(True)
        self.restore_set.clear()
        gone = set(self.cfg.get("phones_hidden", [])) | set(self.cfg.get("phones_removing", []))
        items = [p for p in find_export_sets(self.cfg)            # removed backups: nowhere (2026-11-23)
                 if setfolders.key_of(p).replace(setfolders.GFS_SUFFIX, "") not in gone]
        extra = self.cfg.get("extra_restore_sets", [])
        from .gui_backups import _short
        for p in items + [e for e in extra if e not in items and has_catalog(e)]:
            pp = Path(p)                     # <drive>/<folder>/<Owner>/<Phone>: a readable name (2026-11-23)
            who = lastbackup.title({"owner": pp.parent.name,
                                    "phone": pp.name.replace(setfolders.GFS_SUFFIX, "")})
            self.restore_set.addItem(tr("%s – safety copy on %s", who, _short(str(pp.parent.parent))), p)
            self.restore_set.setItemData(self.restore_set.count() - 1, p, Qt.ToolTipRole)
        if gdrive.is_configured(self.cfg) and gdrive.signed_in_email():
            if self._gdrive_sets is None:
                self._load_gdrive_sets()
            for name in self._gdrive_sets or []:
                self.restore_set.addItem(tr("Google Drive: %s", setfolders.shown(name) + gdrive_gfs.SUFFIX),
                                         gdrive_gfs.PREFIX + name)
        idx = self.restore_set.findData(cur) if cur else -1
        self.restore_set.setCurrentIndex(idx if idx >= 0 else 0)
        self.restore_set.blockSignals(False)
        self._refresh_restore_runs()

    def _load_gdrive_sets(self):
        self._gdrive_sets = []                       # loading – not again meanwhile

        def get():
            try:
                return gdrive_gfs.list_sets(gdrive.Drive(self.cfg))
            except gdrive.DriveError as e:
                return {"error": str(e)}

        def done(res):
            if isinstance(res, dict):
                ui.warn(tr("Google Drive: %s", res['error']))
                return
            self._gdrive_sets = res
            if res:
                self._fill_restore_sets()

        self.run_job(get, done, busy=False)

    def _browse_restore_set(self):
        p = QFileDialog.getExistingDirectory(self, tr("Choose the safety copy (the folder named like the phone, e.g. “Pixel 10 Pro”) on the safety copy drive"))
        if not p:
            return
        if not has_catalog(p):
            QMessageBox.warning(self, tr("Restore"), tr("No safety copies found in this folder."))
            return
        extra = self.cfg.get("extra_restore_sets", [])
        if p not in extra:
            self.cfg["extra_restore_sets"] = extra + [p]
            config.save(self.cfg)
        self._fill_restore_sets(select=p)

    def _restore_from_cloud(self, service):
        """Restore from a cloud storage: signed in → its backup sets are listed in the box;
        not signed in → the same sign-in as for "Add to cloud storage"."""
        if service != "gdrive":
            return
        if gdrive.is_configured(self.cfg) and gdrive.signed_in_email():
            self._gdrive_sets = None
            self._fill_restore_sets()
            idx = next((i for i in range(self.restore_set.count())
                        if str(self.restore_set.itemData(i)).startswith(gdrive_gfs.PREFIX)), -1)
            if idx >= 0:
                self.restore_set.setCurrentIndex(idx)
            return
        self._add_cloud(service)

    def _refresh_restore_runs(self):
        self.restore_runs.clear()
        p = self.restore_set.currentData()
        if p and p.startswith(gdrive_gfs.PREFIX):
            name = p[len(gdrive_gfs.PREFIX):]
            cached = self._gdrive_runs.get(name)
            if cached is None:
                self._load_gdrive_runs(name)
            if not isinstance(cached, tuple):
                self.restore_runs.addItem(tr("Reading the safety copies on Google Drive …"))
                return
            runs = cached[0]
        elif not p or not has_catalog(p):
            return
        else:
            cat = Catalog(p)
            runs = cat.runs()
            cat.close()
        runs = gfs.active(runs)
        for r in reversed(runs):
            role = tr(gfs.ROLE[r.type]) if r.type in gfs.ROLE else ""
            it = QListWidgetItem(f"{r.folder}    {role}    [{_status_text(r.status)}]")
            it.setData(Qt.UserRole, r.id)
            self.restore_runs.addItem(it)
        if runs:
            self.restore_runs.setCurrentRow(0)

    def _build_backup_restore_tab(self):
        """Manage backups → Restore: only the backups themselves (user request 2026-11-23; the safety
        copies have their own Restore tab under "Secure backups")."""
        w = QWidget()
        lay = QVBoxLayout(w)
        self.brestore_set = QComboBox()
        self.brestore_set.currentIndexChanged.connect(self._refresh_backup_restore)
        lay.addWidget(_group(tr("Which backup"), self.brestore_set))
        self.brestore_folders = QListWidget()
        lay.addWidget(_group(tr("Which folders – all are ticked"), self.brestore_folders), 1)
        self.brestore_phone_layout = QCheckBox(tr("Put the files back into the phone's folders (e.g. DCIM/Camera) "
                                                  "instead of the year/month folders"))
        lay.addWidget(self.brestore_phone_layout)
        row = QHBoxLayout()
        self.brestore_dest = QLineEdit()
        self.brestore_dest.setPlaceholderText(tr("new or empty folder"))
        b = QPushButton(tr("Browse…"))
        b.clicked.connect(lambda: self._browse_into(self.brestore_dest))
        row.addWidget(self.brestore_dest, 1)
        row.addWidget(b)
        lay.addWidget(_group(tr("Restore into"), row))
        self.brestore_btn = _big_button(tr("Start restore"))
        self.brestore_btn.clicked.connect(self._start_restore_backup)
        return w

    def _browse_into(self, edit):
        p = QFileDialog.getExistingDirectory(self, tr("Restore into which folder"))
        if p:
            edit.setText(p)

    def _fill_backup_restore(self):
        """The backups – one line per connected drive."""
        from .gui_backups import _short
        cur = self.brestore_set.currentData()
        self.brestore_set.blockSignals(True)
        self.brestore_set.clear()
        gone = set(self.cfg.get("phones_hidden", [])) | set(self.cfg.get("phones_removing", []))
        for b in backuplist.known(self.cfg, self._backup_sets()):
            if b["key"] in gone or b.get("hidden"):
                continue
            rel = setfolders.rel(b["phone"], b["owner"])
            for d in b["drives"]:
                sd = Path(d) / rel
                if sd.is_dir():
                    self.brestore_set.addItem(tr("%s – backup on %s", lastbackup.title(b), _short(d)), str(sd))
        if not self.brestore_set.count():
            self.brestore_set.addItem(tr("No backup drive connected"), None)
        idx = self.brestore_set.findData(cur) if cur else -1
        self.brestore_set.setCurrentIndex(max(idx, 0))
        self.brestore_set.blockSignals(False)
        self._refresh_backup_restore()

    def _refresh_backup_restore(self):
        """The folders of the chosen backup, ticked."""
        from . import restorebackup
        self.brestore_folders.clear()
        sd = self.brestore_set.currentData()
        if not sd:
            return
        for d, n, b in restorebackup.folders(sd):
            it = QListWidgetItem(f"{d}    –    " + trp("%d file", "%d files", n, n) + f", {ui.human_size(b)}")
            it.setData(Qt.UserRole, d)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked)
            self.brestore_folders.addItem(it)

    def _start_restore_backup(self):
        """Restore from the normal backup: the ticked folders into a folder outside every backup."""
        from . import destcheck, restorebackup
        set_dir = self.brestore_set.currentData()
        lst = self.brestore_folders
        chosen = [lst.item(i).data(Qt.UserRole) for i in range(lst.count())
                  if lst.item(i).checkState() == Qt.Checked]
        dest = self.brestore_dest.text().strip()
        if not set_dir or not chosen or not dest:
            QMessageBox.warning(self, tr("Cannot start yet"),
                                tr("Choose a backup, tick at least one folder and choose the folder to restore into."))
            return
        inner = destcheck.backup_around(dest)
        if inner:
            QMessageBox.warning(self, tr("Restore"), tr(
                "This folder is inside a backup:\n%s\n\nChoose a folder outside the backups – "
                "e.g. a new folder in your Pictures.", inner))
            return
        phone_layout = self.brestore_phone_layout.isChecked()
        self.last_folder = dest
        ui.title(tr("Restore into %s", dest))
        self.run_job(lambda: restorebackup.restore(set_dir, chosen, dest, phone_layout, cancel=self.cancel_event),
                     self._restore_done, awake=N_("Restore"), log_dir=dest)

    def _browse_restore_dest(self):
        p = QFileDialog.getExistingDirectory(self, tr("Restore into which folder"))
        if p:
            self.restore_dest.setText(p)

    def _start_restore(self):
        tparent = self.restore_set.currentData()
        it = self.restore_runs.currentItem()
        dest = self.restore_dest.text().strip()
        if not tparent or it is None or not dest:
            QMessageBox.warning(self, tr("Cannot start yet"),
                                tr("Choose a safety copy, its state and a target folder."))
            return
        if os.path.isdir(dest) and any(os.scandir(dest)) and QMessageBox.question(
                self, tr("Folder not empty"), tr("The folder is not empty – files with the same name will be "
                                                 "overwritten. Continue?")) != QMessageBox.Yes:
            return
        run_id = it.data(Qt.UserRole)
        if run_id is None:
            return
        if tparent.startswith(gdrive_gfs.PREFIX) and self._gdrive_blocked_by_hotspot():
            return
        self.last_folder = dest
        ui.title(tr("Restore into %s", dest))
        if tparent.startswith(gdrive_gfs.PREFIX):
            name = tparent[len(gdrive_gfs.PREFIX):]
            self.run_job(lambda: gdrive_gfs.perform_restore(name, run_id, dest, self.cfg,
                                                            cancel=self.cancel_event),
                         self._restore_done, awake=N_("Restore"))
            return
        self.run_job(lambda: perform_restore(tparent, run_id, dest, self.cfg, cancel=self.cancel_event),
                     self._restore_done, awake=N_("Restore"), log_dir=dest)

    def _restore_done(self, res):
        status, paths, verdict = res
        self._finished(status, paths, verdict, N_("Restore"))

    # ------------------------------------------------------------------ settings / misc
    def _update_adb_hint(self):
        from .adbdownload import adb_version
        adb = find_adb({"adb_path": self.adb_custom})
        if adb:
            ver = adb_version(adb).replace("Android Debug Bridge version", "version").strip()
            where = tr("your own choice") if self.adb_custom and adb == self.adb_custom else tr("found automatically")
            self.adb_status.setText(f"<span style='color:{GREEN}'>✓ {tr('Ready')}</span> – {html.escape(ver or 'adb')}"
                                    f" <span style='color:{GRAY}'>({where})</span>")
            self.adb_status.setToolTip(adb)
        else:
            self.adb_status.setText(f"<span style='color:{ORANGE}'>{tr('Not installed')}</span> – "
                                    + tr("cable backups then use the slower phone transfer (MTP)."))
            self.adb_status.setToolTip("")
        self.adb_download_btn.setVisible(not adb)

    def _adb_info(self):
        QMessageBox.information(self, tr("What is ADB?"), (
            "<b>ADB (Android Debug Bridge)</b> " + tr("is Google's free tool for talking to an Android phone "
                                                      "over the cable.") + "<br><br>"
            + tr("With ADB the app copies about 3× faster than the normal phone transfer (MTP) and checks "
                 "every file with SHA-256 <i>on the phone</i> before and after copying.") + "<br><br>"
            + f"<b>{tr('Why is it not built into the app?')}</b> "
            + tr("ADB belongs to Google and its licence does not "
                 "allow other programs to ship it. So the app finds an ADB that is already there (like on "
                 "this computer) or downloads Google's official one for you with one click.") + "<br><br>"
            + tr("Normally you never need to change anything here.")))

    def _adb_auto(self):
        self.adb_custom = ""
        self._save_settings()

    def _offer_adb_download(self):
        """Once, when ADB is missing: offer the download instead of hiding it in the settings."""
        if find_adb(self.cfg) or self.cfg.get("adb_offer_declined"):
            return
        box = QMessageBox(QMessageBox.Question, APP_NAME,
                          tr("For fast cable backups the app needs Google's free ADB tool (about 10 MB).\n\n"
                             "Download it now? Without it, the slower phone transfer (MTP) is used."), parent=self)
        yes = box.addButton(tr("Download…"), QMessageBox.AcceptRole)
        box.addButton(tr("Not now"), QMessageBox.RejectRole)
        never = box.addButton(tr("Don't ask again"), QMessageBox.DestructiveRole)
        box.exec()
        if box.clickedButton() is yes:
            self._download_adb()
        elif box.clickedButton() is never:
            self.cfg["adb_offer_declined"] = True
            config.save(self.cfg)

    def _download_adb(self):
        from .adbdownload import LICENSE_URL, download_adb, platform_name
        box = QMessageBox(self)
        box.setWindowTitle(tr("Download ADB"))
        box.setIcon(QMessageBox.Question)
        box.setTextFormat(Qt.RichText)
        box.setTextInteractionFlags(Qt.TextBrowserInteraction)   # licence link clickable
        box.setText(
            tr("The app downloads Google's official <b>Android SDK Platform-Tools</b> "
               "for %s (about 7–15 MB) directly from Google and keeps them in its own folder. "
               "Nothing is installed in the system and no admin rights are needed.",
               'Windows' if platform_name() == 'windows' else platform_name().capitalize()) + "<br><br>"
            + tr("By downloading you accept Google's licence terms for the platform-tools:") + "<br>"
            f"<a href='{LICENSE_URL}'>{LICENSE_URL}</a>"
            + ("<br><br>" + tr("On Linux you can instead install adb with %s.", "<tt>sudo apt install adb</tt>")
               if platform_name() == "linux" else ""))
        ok = box.addButton(tr("Accept and download"), QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.exec()
        if box.clickedButton() is not ok:
            return
        ui.title(tr("Download ADB"))
        self.run_job(lambda: download_adb(cancel=self.cancel_event), self._adb_downloaded)

    def _check_for_update(self):
        from . import selfupdate, updatecheck
        if not updatecheck.due(self.cfg) or getattr(self, "_update_checking", False):
            return
        self._update_checking = True

        def job():
            if wireless.hotspot_active():            # Direct Wi-Fi: no internet – next start
                return None
            before = self.cfg.get("update_checked_at")
            try:
                found = updatecheck.check(self.cfg)
            except Exception as e:  # noqa: BLE001 - offline: the next check tries again
                ui.info(tr("Looking for a new version did not work: %s", e))
                return None
            if self.cfg.get("update_checked_at") != before:
                config.save(self.cfg)
            return found

        def done(found):
            self._update_checking = False
            if not found:
                return
            version, url = found
            ui.info(tr("A new version is available: %s (this is %s) – %s", version, __version__, url))
            exe = selfupdate.program()
            if (updatecheck.auto_install(self.cfg) and exe is not None
                    and version != self.cfg.get("update_failed")):
                # installed by itself as soon as nothing runs (user request 2026-12-24)
                self._auto_update_version = version
                self._auto_update_when_idle()
                return
            if self.busy:                            # never interrupt a running job with a dialog
                return
            self._offer_update(version, url)

        self.run_job(job, done, busy=False)

    def _update_idle(self):
        """Nothing runs and nobody is asked anything: an automatic update may restart the program."""
        return not (self.busy or self.connecting or getattr(self, "_bg_running", False)
                    or getattr(self, "_auto_mode", False) or getattr(self, "_auto_pending", None)
                    or getattr(self, "_auto_asking", False) or getattr(self, "_video_offer_open", False)
                    or QApplication.activeModalWidget() is not None or wireless.hotspot_active())

    def _auto_update_when_idle(self):
        """Called by the timer while a new version waits: installs it when the program is idle."""
        from . import selfupdate
        version = getattr(self, "_auto_update_version", None)
        if not version or getattr(self, "_auto_updating", False) or not self._update_idle():
            return
        exe = selfupdate.program()
        if exe is None:
            self._auto_update_version = None
            return
        self._auto_updating = True
        ui.info(tr("Installing version %s automatically – the program restarts in a moment.", version))
        self._update_now(exe, auto=True)

    def _offer_update(self, version, url):
        from . import selfupdate
        exe = selfupdate.program()
        title = tr("New version available")
        if exe is not None:
            text = tr("%s %s is available (you have %s).\n\nUpdate now? The program downloads the new "
                      "version, checks that it really comes from the project (signature) and restarts. "
                      "Your settings, drives, phones and pairings stay.", APP_NAME, version, __version__)
            yes_text = tr("Update now")
        else:                                        # source code / other system: by hand
            text = tr("%s %s is available (you have %s).\n\nWhat is new and the downloads for Windows and "
                      "Linux are on the release page. To update, replace the program with the new one – your "
                      "settings, drives, phones and pairings stay.", APP_NAME, version, __version__)
            yes_text = tr("Open download page")
        box = QMessageBox(QMessageBox.Information, title, text, parent=self)
        yes = box.addButton(yes_text, QMessageBox.AcceptRole)
        box.addButton(tr("Not now"), QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is not yes:
            return
        if exe is None:
            QDesktopServices.openUrl(QUrl(url))
            return
        self._update_now(exe)

    def _update_now(self, exe, auto=False):
        """auto: the automatic update – a failure is only written to the log (no window), tried
        again at the next check."""
        from . import selfupdate
        ui.title(tr("Update"))
        ui.info(tr("Downloading the new version from GitHub and checking its signature …"))
        prog = {}

        def job():
            def on_size(n):
                prog["p"] = ui.Progress(1, n)

            def on_bytes(n):
                if "p" in prog:
                    prog["p"].update(add_bytes=n, current=tr("Update"))
            try:
                res = selfupdate.prepare(exe, on_bytes=on_bytes, cancel=self.cancel_event, on_size=on_size)
            except Exception as e:  # noqa: BLE001
                if not auto:
                    raise
                ui.warn(tr("The automatic update did not work: %s – it is tried again later.", e))
                return None
            finally:
                if "p" in prog:
                    prog["p"].finish()
            return res

        def done(res):
            self._auto_updating = False
            if res is None:
                return
            if auto and not self._update_idle_after_download():
                return                               # something started meanwhile: next time
            self._install_update(exe, *res, auto=auto)

        self.run_job(job, done)

    def _update_idle_after_download(self):
        """After the download: still nothing else running? (the download itself was the job)"""
        return not (self.connecting or getattr(self, "_bg_running", False) or getattr(self, "_auto_mode", False)
                    or QApplication.activeModalWidget() is not None or wireless.hotspot_active())

    def _install_update(self, exe, version, staged, auto=False):
        """The new program is downloaded and verified: swap, start it, wait for its window."""
        import tempfile
        from . import selfupdate
        config.save(self.cfg)
        try:
            prev = selfupdate.install(exe, staged)
        except OSError as e:
            Path(staged).unlink(missing_ok=True)
            QMessageBox.warning(self, tr("Update"), tr("The update could not be installed: %s", e))
            return
        app = QApplication.instance()
        app.setQuitOnLastWindowClosed(False)
        if not self.close():                         # e.g. the user kept Direct Wi-Fi dialog open
            selfupdate.rollback(exe, prev)
            app.setQuitOnLastWindowClosed(True)
            return
        marker = Path(tempfile.gettempdir()) / f"phonebackup-update-{os.getpid()}.ok"
        marker.unlink(missing_ok=True)
        try:
            env = {selfupdate.MARKER_ENV: str(marker)}
            if auto:
                env[selfupdate.UPDATED_ENV] = __version__
            proc = selfupdate.start(exe, env)
            ok = selfupdate.wait_started(proc, marker)
        except OSError:
            proc, ok = None, False
        marker.unlink(missing_ok=True)
        if not ok:                                   # the new version did not come up: back to this one
            if proc is not None and proc.poll() is None:
                proc.kill()
            selfupdate.rollback(exe, prev)
            selfupdate.start(exe, {selfupdate.FAILED_ENV: version})
        app.quit()

    def _adb_downloaded(self, res):
        path, version = res
        self.adb_custom = ""             # the downloaded adb is found automatically
        self._save_settings()
        self._update_adb_hint()
        self.progress_label.setText(tr("ADB downloaded"))
        QMessageBox.information(self, tr("Download ADB"),
                                tr("ADB is ready:\n%s\n%s\n\nConnect the phone with USB debugging "
                                   "switched on and allow this computer on the phone.", path, version))

    def _browse_adb(self):
        p, _ = QFileDialog.getOpenFileName(self, tr("Choose the adb program"))
        if p:
            self.adb_custom = p
            self._save_settings()

    def _save_settings(self):
        self.cfg["adb_path"] = self.adb_custom
        self.cfg["fsync"] = self.fsync_check.isChecked()
        self.cfg["keep_awake"] = self.awake_check.isChecked()
        self.cfg["update_check"] = self.update_check.isChecked()
        self.cfg["update_auto"] = self.update_auto_check.isChecked()
        self._set_bug_log(self.buglog_check.isChecked())
        config.save(self.cfg)
        if hasattr(self, "adb_status"):
            self._update_adb_hint()
        ui.ok(tr("Settings saved."))

    def _tab_changed(self, idx):
        if idx == 0:
            self._refresh_backups()
            self.import_dest_list.rebuild()
        elif idx == 1:
            self._fill_backup_restore()

    def _periodic(self):
        self._presence_tick()
        if getattr(self, "_auto_update_version", None):
            self._auto_update_when_idle()
        if self.busy:
            self._update_auto_blocks()   # during a backup too (Windows test 2026-12-24: old "Next step")
            return
        self._drives_changed_check()     # drives came or went (VeraCrypt slot, drive letter): scan again
        self.dest_list.update_status()
        self.export_targets.update_status()
        self.import_dest_list.update_status()
        self._update_preview()
        self._update_home()
        if self.pages.currentWidget() is self.more_page:
            self._update_backup_hints()

    # ------------------------------------------------------------------ known phone near?
    PRESENCE_EVERY = 60          # seconds between two searches while no phone is connected
    PRESENCE_EARLY = 180         # the first minutes after the start …
    PRESENCE_EARLY_EVERY = 10    # … search every 10 s until a phone is found

    def _presence_tick(self):
        """Every 3 s (timer): remember the Wi-Fi address of a phone connected over Wi-Fi; while no
        phone is connected, look for known phones in the background (presence.scan, every minute)
        and show the result below "No phone connected"."""
        if not hasattr(self, "nearby_box") or os.environ.get("PHONEBACKUP_NO_PRESENCE"):
            return                      # tests / screenshots: never poke real phones
        if not hasattr(self, "_presence_t0"):
            self._presence_t0 = time.monotonic()
        src = self.source
        if src is not None:
            self._nearby = []
            self._nearby_seen = {}
            addr = (getattr(src, "address", None) if isinstance(src, CompanionSource)
                    else getattr(src, "serial", None) if getattr(src, "wireless", False) else None)
            if addr and getattr(self, "_presence_remembered", None) != addr:
                if presence.remember_wifi(self.cfg, src.device_name or "", addr, self._src_ids(src)[0]):
                    self._presence_remembered = addr
        elif not self.busy and not getattr(self, "_presence_running", False) and \
                time.monotonic() >= getattr(self, "_presence_next", 0):
            self._presence_running = True

            def work():
                try:
                    found = presence.scan(self.cfg)
                except Exception:  # noqa: BLE001 - only a hint; never disturb the program
                    found = []
                self._count_new(found)
                if not hasattr(self, "_nearby_seen"):
                    self._nearby_seen = {}
                self._nearby = presence.keep_seen(self._nearby_seen, found)
                # just started and nothing found yet: the phone app may answer late (user 2026-12-14:
                # "nearby" only after a minute) – look again soon during the first minutes
                early = time.monotonic() - getattr(self, "_presence_t0", 0) < self.PRESENCE_EARLY
                self._presence_next = time.monotonic() + (
                    self.PRESENCE_EARLY_EVERY if early and not self._nearby else self.PRESENCE_EVERY)
                self._presence_running = False
                self._presence_first_done = True      # the "Looking for your phone nearby …" box ends
            threading.Thread(target=work, daemon=True).start()
        self._show_nearby()
        self._auto_check()

    # ------------------------------------------------------------------ automatic backup
    HELLO_FRESH_S = 35 * 60          # a check-in counts as "nearby" this long (the phone: every 30 min)

    def _hello_decide(self, h):
        """Listener thread: does this computer want a backup of the phone that checked in?
        A click on "Update backup" while the phone was away (kept 2 hours), or Auto backup on and due.
        The answer and its reason go into the log (user 2026-11-23: "nothing happens")."""
        want, why = self._hello_want(h)
        h.want, h.why = want, why
        self.bridge.hello.emit(h)                          # bookkeeping + log in the window's thread
        return want

    def _hello_want(self, h):
        pid = h.entry.get("phone_id")
        hit = self._backup_of(h.name, pid)
        if hit is None:
            return False, tr("no backup of this phone on this computer")
        if self.busy:
            return False, tr("the program is busy with another job")
        key, e = hit
        if self.source is not None:
            if self._is_source(e, key, self.source):
                return False, tr("it is connected already – the automatic backup runs over this connection")
            return False, tr("another phone is connected")
        if time.time() - self._wanted.get(key, 0) < 2 * 3600:
            self._auto_pending = {"name": h.name, "id": pid, "until": time.monotonic() + 300, "key": key}
            return True, tr("“Update backup” was clicked")
        # what the phone says right now counts (the window notes it a moment later)
        fresh = {"a": getattr(h, "mode", "") == "auto", "w": getattr(h, "homes", 0),
                 "b": getattr(h, "unrestricted", False)}
        if not self._auto_on(key, e, fresh):
            return False, tr("Auto backup is off")
        # a phone app that counts what is new first (check-in version 3, 2026-11-24): a short pause only
        counts = getattr(h, "version", 1) >= 3
        pause = self._auto_pause(e, counts)
        if not presence.auto_due(self.cfg, phonelink.state_key(h.name, pid), every=pause):
            return False, tr("the last automatic backup started less than %d minutes ago", pause // 60)
        if not self._auto_target(h.name, pid, m=fresh):
            return False, tr("no backup drive of this backup is connected")
        if counts:                      # the phone opens backup mode only if something is new since then
            _k, since, folders, _ready = self._phone_news(h.name, pid)
            h.news = (since or 0, folders)
        self._auto_pending = {"name": h.name, "id": pid, "until": time.monotonic() + 300}
        return True, tr("Auto backup")

    @staticmethod
    def _auto_pause(e, counts_first):
        """Seconds between two automatic backups: 10 minutes when the phone counts what is new first
        and the last backup finished; else an hour (a backup that keeps failing is not retried
        every few minutes)."""
        done = str(e.get("status", "")).startswith("COMPLETED")
        return presence.AUTO_MIN_S if counts_first and done else presence.AUTO_EVERY_S

    def _on_hello(self, h):
        pid = h.entry.get("phone_id")
        self._hellos[pid or h.name] = h
        presence.note_modes(self.cfg, phonelink.state_key(h.name, pid), allow=h.mode == "auto", homes=h.homes,
                            unrestricted=h.unrestricted)
        # any Wi-Fi (user test 2026-11-24, office): remember the phone's address in this network too –
        # "nearby" then also works between two check-ins
        if getattr(h, "address", None) and not os.environ.get("PHONEBACKUP_NO_PRESENCE"):
            presence.remember_wifi(self.cfg, h.name, h.address, pid)  # one quick neighbour-table look-up
        when = time.strftime("%H:%M", time.localtime(h.time))
        if getattr(h, "want", False) and not getattr(h, "trusted", True):
            ui.info(tr("%s checked in (%s) – backup wanted (%s): not a trusted Wi-Fi, so the phone asks "
                       "“Allow backup?”.", h.name, when, h.why))
        elif getattr(h, "want", False):
            if getattr(h, "news", None):
                ui.info(tr("%s checked in (%s) – Auto backup: the phone looks for new photos and videos; "
                           "if there are any, the backup starts.", h.name, when))
            else:
                ui.info(tr("%s checked in (%s) – backup wanted (%s): the backup starts as soon as the phone "
                           "opens backup mode.", h.name, when, h.why))
            pend = self._auto_pending
            if pend and pend.get("name") == h.name and pend.get("id") == pid and pend.get("key"):
                self._wanted.pop(pend["key"], None)
            # the pause starts when a backup really starts (_auto_check), not at a check-in – with
            # nothing new on the phone nothing starts (2026-11-24)
        else:
            ui.info(tr("%s checked in (%s) – no backup: %s.", h.name, when, getattr(h, "why", "")))
        self._fill_phone_rows()

    def _hello_recent(self, e):
        """The check-in of backup entry `e`'s phone in the last 35 minutes, else None – the check-in
        of THIS phone, not of another phone of the same model (2026-11-24)."""
        key = backup_parent_name(e["phone"], e.get("owner", ""))
        for h in self._hellos.values():
            if time.time() - h.time < self.HELLO_FRESH_S and self._backup_of(h.name, h.entry.get("phone_id")) \
                    and self._backup_of(h.name, h.entry.get("phone_id"))[0] == key:
                return h
        return None

    def _auto_reqs(self, key, e, drive_there, m=None):
        """The Auto backup requirements of one backup (autoready), in their order. `m`: the phone's
        modes just reported (check-in), else the last ones noted."""
        from . import autoready
        names = [n for n in (e.get("phone"), e.get("model")) if n]
        pairing = phonelink.pairing_for_backup(self.cfg, key, e)     # THIS phone (same model twice, 2026-11-24)
        pid = (pairing or {}).get("phone_id")
        if m is None:
            m = (presence.modes(self.cfg, pid) if pid else {}) or presence.modes(self.cfg, *names)
        return autoready.requirements(True, drive_there, pairing is not None,
                                      bool(m.get("a")), int(m.get("w") or 0) > 0, bool(m.get("b")))

    def _auto_switched(self, key, on):
        backuplist.save_profile(self.cfg, key, auto=bool(on))
        e = (self.cfg.get("phones") or {}).get(key) or {}
        ui.info(tr("Auto backup of %s: on – the backup runs by itself when the phone is near.", lastbackup.title(e))
                if on else tr("Auto backup of %s: off.", lastbackup.title(e)))

    @staticmethod
    def _auto_same(name, e):
        """Phone `name` is the phone of backup entry `e` – also "Google Pixel 10 Pro" (file transfer)
        = "Pixel 10 Pro" (user test 2026-11-23: the automatic backup never recognised it over MTP)."""
        from .companion import same_phone_name
        return any(lastbackup._same_phone(name, n) or same_phone_name(name, n) for n in (e.get("model"), e.get("phone")) if n)

    def _backups_of(self, name, pid=None, serial=None):
        """[(key, entry)] of the backups of phone `name` – with its pairing id / serial number only
        the backups of THIS phone, also when two phones of the same model are known (2026-11-24)."""
        return phonelink.backups_for(self.cfg, lastbackup.phones(self.cfg), name, pid, serial,
                                     key_of=lambda e: backup_parent_name(e["phone"], e.get("owner", "")))

    def _auto_target(self, name, pid=None, serial=None, m=None):
        """The backup an automatic backup of phone `name` goes into (one clear match with a
        connected backup drive and Auto backup switched on – user request 2026-11-23), else None."""
        hits = [(k, e) for k, e in self._backups_of(name, pid, serial)
                if any(os.path.isdir(d) for d in e.get("destinations", []))
                and self._auto_on(k, e, m)]
        return hits[0][0] if len(hits) == 1 else None

    def _auto_on(self, key, e, m=None):
        """Auto backup really on: switched on AND every needed step done – a greyed switch is off
        (user request 2026-12-13: only when Auto backup is on, otherwise never)."""
        from . import autoready
        return bool(backuplist.profile(self.cfg, key).get("auto")) and \
            autoready.ready(self._auto_reqs(key, e, True, m))

    def _src_ids(self, src):
        """(pairing id, serial number) of the connected phone – tells two phones of the same model
        apart (2026-11-24)."""
        if src is None:
            return None, None
        entry = getattr(src, "entry", None) or getattr(getattr(src, "link", None), "entry", None) or {}
        pid = entry.get("phone_id") if isinstance(entry, dict) else None
        serial = entry.get("serial") if isinstance(src, CompanionSource) else getattr(src, "serial", None)
        if serial and ":" in serial:            # Wi-Fi debugging: "ip:port", not the phone's serial
            serial = None
        if not pid and serial:
            p = next((p for p in paired_phones(self.cfg) if p.get("serial") == serial), None)
            pid = (p or {}).get("phone_id")
        return pid, serial or None

    def _is_source(self, e, key, src):
        """Is `src` the phone of backup `key` (entry `e`)? Name, then pairing id / serial number."""
        name = getattr(src, "device_name", "") or ""
        if not self._auto_same(name, e):
            return False
        pid, serial = self._src_ids(src)
        return any(k == key for k, _e in self._backups_of(name, pid, serial)) if (pid or serial) else True

    def _auto_check(self):
        """Phone app "Automatic backup" (user request 2026-11-17): a known phone that allows it is
        found → backup mode on (no tap on the phone) → connected → "Update backup" without any
        window; at most once per hour per phone (presence.AUTO_EVERY_S). Also when such a phone is
        plugged in with USB debugging."""
        if self.busy or self.connecting or self._auto_mode:
            return
        if QApplication.activeModalWidget() is not None or getattr(self, "_video_offer_open", False):
            return      # a question is open: the backup waits for the answer (user 2026-12-14 – it
                        # ran inside the open video question and sorted the videos before "Yes")
        pend = self._auto_pending
        if pend and time.monotonic() > pend["until"]:
            self._auto_pending = pend = None
            if pend is None and self.source is None and getattr(self, "_one_click_waiting", None):
                self._nearby_info_for = self._one_click_waiting
                self._nearby_info = tr("%s did not connect – plug in the USB cable or use “Connect phone…”.",
                                       self._one_click_waiting)
            self._one_click_waiting = None
        src = self.source
        if src is not None:
            name = src.device_name or ""
            pid, serial = self._src_ids(src)
            same_pend = pend and lastbackup._same_phone(name, pend["name"]) and \
                (not (pend.get("id") and pid) or pend["id"] == pid)        # same model twice (2026-11-24)
            if same_pend:
                self._auto_pending = None
                if pend.get("key"):                 # one click on "Update backup" (2026-11-20)
                    self._one_click_waiting = None
                    self._nearby_info = ""
                    self._one_click = True
                    try:
                        self._update_latest(pend["key"])
                    finally:
                        if not self.busy:
                            self._one_click = False
                else:
                    presence.auto_started(self.cfg, phonelink.state_key(name, pend.get("id") or pid))
                    self._run_auto_backup(name, pid, serial)
            elif self._auto_allowed(name, pid, serial) and getattr(self, "_auto_cable_seen", None) is not src:
                # the phone is connected (USB debugging, file transfer, phone app): the automatic backup
                # runs over this connection – once per connection (user test 2026-11-23: over the
                # cable in file transfer mode nothing happened)
                self._auto_cable_seen = src
                sk = phonelink.state_key(name, pid)
                hit = self._backup_of(name, pid, serial)
                # connected: the computer itself sees what is new – the short pause (2026-11-24)
                pause = self._auto_pause(hit[1], True) if hit else presence.AUTO_EVERY_S
                if presence.auto_due(self.cfg, sk, every=pause) and self._auto_target(name, pid, serial):
                    presence.auto_started(self.cfg, sk)
                    self._run_auto_backup(name, pid, serial)
            return
        self._auto_cable_seen = None
        nearby = list(getattr(self, "_nearby", []) or [])
        for f in nearby:
            if f["how"] == "app":
                sk = phonelink.state_key(f["name"], f.get("id"))
                presence.note_auto(self.cfg, sk, bool(f.get("self")))
                presence.note_modes(self.cfg, sk, allow=bool(f.get("auto")))
        if pend or getattr(self, "_auto_asking", False):
            return
        for f in nearby:
            if not (f.get("self") and f.get("ask") and f.get("entry")):     # "Also start by itself"
                continue
            sk = phonelink.state_key(f["name"], f.get("id"))
            if not presence.auto_due(self.cfg, sk) or not self._auto_target(f["name"], f.get("id")):
                continue
            self._auto_asking = True

            def work(f=f, sk=sk):
                try:
                    state = presence.send_ask(self.cfg, f["entry"], f["ask"], auto=True)
                    if state in ("started", "running"):
                        presence.auto_started(self.cfg, sk)
                        self._auto_pending = {"name": f["name"], "id": f.get("id"), "until": time.monotonic() + 180}
                        ui.info(tr("Automatic backup: %s found – backup mode switched on, connecting …", f["name"]))
                except Exception as e:  # noqa: BLE001 - try again at the next search
                    ui.warn(tr("Automatic backup: %s did not answer (%s).", f["name"], e))
                finally:
                    self._auto_asking = False
            threading.Thread(target=work, daemon=True).start()
            break

    def _auto_allowed(self, name, pid=None, serial=None):
        """The phone allows backups without asking ("Allow without asking", as last reported)."""
        hit = self._backup_of(name, pid, serial) if name else None
        if hit is None:
            return False
        if pid:                                  # this phone's own report (same model twice, 2026-11-24)
            m = presence.modes(self.cfg, pid)
            if m or pid in presence.auto_phones(self.cfg):
                return pid in presence.auto_phones(self.cfg) or bool(m.get("a"))
        names = [n for n in (hit[1].get("phone"), hit[1].get("model"), name) if n]
        return any(n in presence.auto_phones(self.cfg) for n in names) or bool(presence.modes(self.cfg, *names).get("a"))

    def _run_auto_backup(self, name, pid=None, serial=None):
        key = self._auto_target(name, pid, serial)
        if key is None:
            return
        ui.info(tr("Automatic backup of %s starts – only the newest photos and videos are copied.", name))
        self._auto_mode = True
        try:
            self._update_latest(key)
        finally:
            if not self.busy:                   # did not start (the log says why)
                self._auto_mode = False

    # ------------------------------------------------------------------ one click (2026-11-20)
    def _backup_of(self, name, pid=None, serial=None):
        """(key, entry) of the one backup of phone `name` on the start screen, else None. With the
        pairing id / serial number: the backup of THIS phone (two of the same model, 2026-11-24)."""
        hits = self._backups_of(name, pid, serial)
        return hits[0] if len(hits) == 1 else None

    def _nearby_for(self, e, any_way=False):
        """The nearby phone (with the phone app listening) of backup entry `e`, else None.
        any_way: also a phone only seen in the Wi-Fi (the row's "Nearby", 2026-11-24)."""
        key = backup_parent_name(e["phone"], e.get("owner", ""))
        for f in list(getattr(self, "_nearby", []) or []):
            if any_way or (f.get("ask") and f.get("entry")):
                hit = self._backup_of(f["name"], f.get("id"))
                if hit and hit[0] == key:
                    return f
        return None

    def _count_new(self, found):
        """Background thread: ask each nearby phone app how many photos and videos are new since
        the last complete backup (f["new"]: number, or None = not known)."""
        for f in found:
            f["new"] = None
            if not (f.get("ask") and f.get("entry")):
                continue
            key, since, folders, ready = self._phone_news(f["name"], f.get("id"))
            try:
                f["new"] = presence.ask_new(self.cfg, f["entry"], f["ask"], since, folders, ready,
                                            known=knownlist.current(key) if key else ("", ""))
            except Exception:  # noqa: BLE001 - only a hint
                f["new"] = None
            if key and f["new"] is not None:
                self._new_counts[key] = f["new"]

    def _phone_news(self, name, pid=None, serial=None):
        """What this computer tells phone `name` (one-click backup, 2026-11-20): (backup key or None,
        since, folders, ready). ready: "" a backup can start, "no_backup", "no_drive", "busy"."""
        hit = self._backup_of(name, pid, serial)
        if not hit:                      # no backup yet: everything on the phone is new
            return None, 0, backuplist.default_folders(self.cfg), "no_backup"
        key, e = hit
        folders = backuplist.profile(self.cfg, key).get("folders") or e.get("folders") or []
        return key, lastbackup.since(e) or 0, folders, self._ready_code(key, e)

    def _ready_code(self, key, e):
        if self.busy:
            return "busy"
        dests = list(e.get("destinations") or []) + list(backuplist.profile(self.cfg, key).get("destinations") or [])
        if any(os.path.isdir(d) for d in dests):
            return ""
        try:                             # plugged in, not mounted yet: the backup mounts it
            attached = {d["label"] for d in detect_unmounted()}
        except Exception:  # noqa: BLE001
            attached = set()
        return "" if any(lastbackup._label(d) in attached for d in dests) else "no_drive"

    def _status_to_phone(self, src):
        """Background (poller): tell the connected phone app this computer's news, get its counts
        and whether "Back up now" was tapped there."""
        client = (src.client if isinstance(src, CompanionSource)
                  else getattr(getattr(src, "link", None), "client", None))
        if client is None:                   # no phone app: the computer counts itself (2026-11-23)
            self._count_here(src)
            return
        key, since, folders, ready = self._phone_news(src.device_name or "", *self._src_ids(src))
        k, d = knownlist.current(key) if key else ("", "")
        try:
            ans = client.request("POST", "/status", {"s": int(since), "f": folders, "r": ready, "k": k}) or {}
            if k and ans.get("k", k) != k:       # the phone has another file list: give it ours (2026-11-23)
                ans = {**ans, **(client.request("POST", "/known", {"k": k, "d": d}) or {})}
        except Exception as e:  # noqa: BLE001 - older phone app / gone: say why nothing is counted
            if key:
                self._count_why[key] = str(e) or type(e).__name__
            return
        counts = presence.counts_of(ans)
        if key and counts is not None:
            self._new_counts[key] = counts
            self._count_why.pop(key, None)
        elif key:              # the phone app could not count (2026-12-24: "Connected" without a number)
            self._count_why[key] = tr("the phone app could not count them – open the app on the phone and "
                                      "allow access to all photos and videos")
        want = ans.get("want") or 0
        if want and want != self._want_seen:       # once per tap on the phone
            self._want_seen = want
            self.bridge.phone_wants.emit()

    def _dcim_subs_from_phone(self, src):
        """Background (poller): the sub-folders of DCIM and of the camera folder on the connected
        phone – then the check box "Sub-folders in DCIM …" is shown (user request 2026-12-24).
        Only USB debugging and the phone app (no second connection needed)."""
        from .layout import in_dcim_subfolder
        try:
            subs = src.list_subfolders("DCIM")
            if CAMERA_FOLDER in subs:
                subs = subs + src.list_subfolders(CAMERA_FOLDER)
        except Exception:  # noqa: BLE001 - only an offer
            return
        found = [f for f in subs if in_dcim_subfolder(f + "/x") and media_folder_name(f)]
        self.bridge.dcim_subs.emit(src, found)

    def _on_dcim_subs(self, src, found):
        if src is not self.source:
            return
        self._dcim_subs_now = list(found)
        hit = self._backup_of(src.device_name or "", *self._src_ids(src))
        self._note_dcim_subs(hit[0] if hit else "", found)

    def _modes_from_phone(self, src):
        """Background (poller, also during a backup – the client has one connection per thread): the
        phone app's settings again ("Allow without asking", trusted Wi-Fi, battery). They were read
        only when it connected; a change on the phone never reached this computer (Windows test
        2026-12-24). GET /info does not keep the phone awake."""
        client = (src.client if isinstance(src, CompanionSource)
                  else getattr(getattr(src, "link", None), "client", None))
        if client is None:
            return
        try:
            info = client.request("GET", "/info") or {}
        except Exception:  # noqa: BLE001 - only a display
            return
        if isinstance(info, dict) and "auto_backup" in info:
            self.bridge.phone_modes.emit(src, info)

    def _count_here(self, src):
        """Background (poller), a phone without the phone app: "not backed up yet" by the backup's
        file list and the phone's file list, once per connection. Over MTP (slow) first from the
        phone's list of last time, then checked with its real list; a difference is announced
        (user request 2026-11-23)."""
        if getattr(self, "_counted_src", None) is src or getattr(self, "_counting", False):
            return                           # done for this connection / one reading at a time
        self._counted_src = src
        self._counting = True

        def run():
            try:
                self._count_here_job(src)
            finally:
                self._counting = False
        threading.Thread(target=run, daemon=True).start()

    def _count_here_job(self, src):
        key, _since, folders, _ready = self._phone_news(src.device_name or "", *self._src_ids(src))
        known = knownlist.load(key) if key else None
        if not known or not folders:
            if key:           # say so instead of showing nothing (Windows test 2026-12-24)
                self._count_why[key] = tr("the list of the last backup was not found on this computer") \
                    if not known else tr("no phone folders are chosen for this backup")
            return
        blob = known["blob"]
        mtp = not isinstance(src, AdbSource)
        before = None
        if mtp:
            saved = knownlist.load_phone(key, folders)
            if saved is not None:
                before = knownlist.count(saved, blob)
                self._new_counts[key] = before
        try:
            files, _missing = src.list_files(folders)
        except Exception as e:  # noqa: BLE001 - only a display; the backup reads the phone again
            ui.warn(tr("The phone's file list could not be read: %s", e))
            if key:
                self._count_why[key] = str(e) or type(e).__name__
            return
        if self.source is not src:
            return                           # disconnected meanwhile
        listed = [(f.rel, f.size) for f in files]
        knownlist.save_phone(key, listed, folders)
        now = knownlist.count(listed, blob)
        self._new_counts[key] = now
        self._count_why.pop(key, None)
        if before is not None and now != before:
            text = tr("Checked with the phone: %s (the saved list said: %s).",
                      self._counts_text(now), self._counts_text(before))
            self.bridge.list_changed.emit(key, text)

    def _on_list_changed(self, key, text):
        """Announced: on the phone's row and in the log."""
        ui.info(text)
        self._list_notes[key] = text
        self._fill_phone_rows()

    def _on_phone_wants(self):
        """"Back up now" on the phone: the same as one click on "Update backup" here."""
        src = self.source
        if src is None or self.busy or self._auto_mode:
            return
        hit = self._backup_of(src.device_name or "", *self._src_ids(src))
        if not hit:
            self._set_phone_status(tr("The phone asks for a backup, but there is no backup of it yet – click "
                                      "“New backup…”."), ORANGE)
            return
        ui.info(tr("“Back up now” was tapped on %s.", src.device_name))
        self._one_click = True
        try:
            self._update_latest(hit[0])
        finally:
            if not self.busy:
                self._one_click = False

    def _one_click_start(self, key, f):
        """"Update backup" while the phone is only nearby: open backup mode on the phone (no tap
        when the app allows it, else "Allow backup?" there), wait for the connection – the cable
        if plugged in (the phone switches USB debugging on), else the phone app's Wi-Fi – then
        the backup starts by itself (_auto_check)."""
        name = f["name"]
        if self._auto_pending or getattr(self, "_auto_asking", False):
            return
        self._auto_asking = True
        self._nearby_info_for = name
        self._nearby_info = tr("Opening the phone for the backup …")
        self._show_nearby()

        def work():
            try:
                state = presence.send_ask(self.cfg, f["entry"], f["ask"], auto=True)
                if state == "not_auto":              # "Ask me" on the phone: one tap there
                    state = presence.send_ask(self.cfg, f["entry"], f["ask"])
                wait = 300 if state == "asked" else 120
                self._one_click_waiting = name
                self._auto_pending = {"name": name, "id": f.get("id"), "until": time.monotonic() + wait, "key": key}
                self._nearby_info = (tr("Tap “Allow” on %s – the backup then starts by itself.", name)
                                     if state == "asked" else
                                     tr("%s is open – the backup starts as soon as it is connected.", name))
            except Exception as e:  # noqa: BLE001 - short on the screen, the details only in the log
                ui.warn(tr("%s did not answer: %s", name, e))
                self._nearby_info = tr("%s did not answer – a VPN on the phone can block it. Plug in the USB "
                                       "cable or use “Connect phone…”.", name)
            finally:
                self._auto_asking = False
        threading.Thread(target=work, daemon=True).start()

    def _new_text(self, f):
        return self._counts_text(f.get("new"))

    @staticmethod
    def _counts_text(counts):
        """(photos, videos, bytes) → "23 photos and 4 videos (1.5 GB) not backed up yet" (user
        requests 2026-11-20)."""
        if not counts:
            return ""
        p, v, size = counts
        if p == 0 and v == 0:
            return tr("everything is backed up")
        both = tr("%s and %s", trp("%d photo", "%d photos", p, p), trp("%d video", "%d videos", v, v))
        if size is not None:
            both += f" ({ui.short_size(size)})"
        return tr("%s not backed up yet", both)

    def _fill_phone_rows(self):
        """Each phone row: "Nearby – 23 photos and 4 videos not backed up yet" (or connected), and
        "Update backup" grey while one click cannot start the backup (user request 2026-11-20 – a
        click then says what is missing)."""
        connected = self._connected_phone()
        for key, w in getattr(self, "_phone_widgets", {}).items():
            e = (self.cfg.get("phones") or {}).get(key)
            if e is None:
                continue
            here = bool(connected) and (lastbackup._same_phone(connected, e.get("model"))
                                        or lastbackup._same_phone(connected, e.get("phone"))) \
                and (self.source is None or self._is_source(e, key, self.source))   # same model twice
            g = None if here or self.source is not None else self._nearby_for(e, any_way=True)
            # the number of new photos only when the phone itself could be asked – never an old number
            counts = self._new_counts.get(key) if (here or (g is not None and g.get("ask"))) else None
            news = self._counts_text(counts)
            h = None if here or g is not None else self._hello_recent(e)
            text = (tr("Connected") if here else tr("Nearby") if g is not None else
                    tr("Nearby – checked in at %s", time.strftime("%H:%M", time.localtime(h.time))) if h else "")
            if text and news:
                text += " – " + news
            elif here and not news and self._count_why.get(key):
                text += " – " + tr("new photos and videos not counted: %s", self._count_why[key])
            note = self._list_notes.get(key, "") if here else ""
            if note:
                text = (text + "\n" if text else "") + note
            w.nearby.setText(text)
            w.nearby.setVisible(bool(text))
            dests = list(e.get("destinations") or []) + list(backuplist.profile(self.cfg, key).get("destinations") or [])
            ready = (here or g is not None) and any(os.path.isdir(d) for d in dests) and not self.busy
            # the phone connected, or its phone app answering over the Wi-Fi (one click starts the
            # backup): clickable – else grey and not clickable (user 2026-12-14)
            can = (here or self._nearby_for(e) is not None) and not self.busy
            if w.button.isEnabled() != can:
                w.button.setEnabled(can)
            tip = (w.button.toolTip().split("\n\n" + tr("Connect the phone first"))[0] if can else
                   w.button.toolTip().split("\n\n" + tr("Connect the phone first"))[0] + "\n\n" +
                   tr("Connect the phone first: plug in the USB cable, or open “My Mobile Media Backup” on "
                      "the phone (over the Wi-Fi). The automatic backup does not need this button."))
            if w.button.toolTip() != tip:
                w.button.setToolTip(tip)
            want = _BIG_BUTTON_CSS + ("" if ready else "QPushButton{background:#5a5a5a;color:#c8c8c8}")
            if w.button.styleSheet() != want:
                w.button.setStyleSheet(want)

    def _presence_pending(self):
        """The first search for nearby phones is still running (only when phones are known)."""
        return (not getattr(self, "_presence_first_done", False) and not os.environ.get("PHONEBACKUP_NO_PRESENCE")
                and bool(paired_phones(self.cfg) or lastbackup.phones(self.cfg)))

    def _no_phone_text(self):
        """Below the headline "No phone connected" – no repetition of it (user request 2026-11-23):
        what to do on the phone, the install hint only if the phone app cannot be seen on a nearby
        phone, and the recommendation."""
        # only the recommendation – no "Switch on …" line any more (user request 2026-11-23)
        return tr("Recommended: connect USB cable – fastest and most reliable.")

    def _show_nearby(self):
        self._fill_phone_rows()
        last = getattr(self, "_last_status", None)
        silent = getattr(self, "_app_silent", None)
        if (self.source is None and not self.connecting and silent
                and time.monotonic() - silent[1] < self.APP_SILENT_WAIT + 30):
            # the phone app did not answer (VPN on the phone?) – the reason stays until the next try
            # (user test 2026-11-24: it was replaced by "No phone connected" within 3 seconds)
            if not last or last[0] != silent[2]:
                self._set_phone_status(silent[2], RED)
        elif self.source is None and not self.connecting and getattr(self, "_no_phone_shown", False) and last:
            want = tr("Looking for a phone …") if self._presence_pending() else self._no_phone_text()
            if want != last[0]:                   # the first search is done: "No phone connected" + hint
                self._set_phone_status(self._no_phone_text(), GRAY)
        # a phone is connected (e.g. over the cable) or connecting: no "… is nearby" (user 2026-12-20)
        found = ([] if self.source is not None or self.busy or self.connecting
                 else list(getattr(self, "_nearby", []) or []))
        self._auto_ask_nearby(found)
        # while the first search runs: only the moving line (the red box says "Looking for a phone …");
        # the headline and the button when a phone was found (user requests 2026-11-23)
        searching = not found and self.source is None and not self.busy and self._presence_pending()
        self.nearby_box.setVisible(bool(found) or searching)
        self.nearby_label.setVisible(bool(found))
        self.nearby_btn.setVisible(bool(found))
        self._fill_nearby_rows(found[1:])
        if not found:
            return
        text, button = self._nearby_row(found[0], first=True)
        self.nearby_label.setText(text)
        self.nearby_btn.setVisible(button is not None)
        if button is not None:
            self.nearby_btn.setText(button)

    def _nearby_row(self, f, first=False):
        """Text (rich text) and button text (None = no button) of one nearby phone."""
        # headline in one line, then the hint, then the photos not backed up yet (user request 2026-11-23);
        # the recommendation is in the "No phone connected" box now
        how = {"app": tr("Allow connection on the phone app."), "wifi": tr("It is in the same Wi-Fi."),
               "bluetooth": tr("It was found over Bluetooth.")}[f["how"]]
        # the answer of the last request goes to the phone it was about (the first one if unknown)
        info = getattr(self, "_nearby_info", "")
        about = getattr(self, "_nearby_info_for", None)
        if info and (about != f["name"] if about else not first):
            info = ""
        # whose phone (user request 2026-11-19): the owner of the backup of this phone, if it is clear
        owners = {e.get("owner", "") for e in lastbackup.phones(self.cfg)
                  if presence._norm(e.get("phone")) == presence._norm(f["name"])} - {""}
        head = (lastbackup.title({"owner": owners.pop(), "phone": f["name"]}) if len(owners) == 1 else f["name"])
        head = tr("%s is nearby", head)
        # no "6 photos … not backed up yet" here – it is in "Your phones" (user request 2026-11-23)
        lines = ["<b>" + html.escape(head) + "</b>", html.escape(how)]
        if not f.get("ask"):            # its phone app does not answer (yet): say how (user 2026-12-14)
            lines[0] += " – " + html.escape(tr("open “My Mobile Media Backup” on the phone to connect"))
        if info:
            lines.append(f"<i>{html.escape(info)}</i>")
        # Auto backup looks after this phone (its app not listening): only "… is nearby" – it shows the
        # program sees the phone; no promise, no button (user 2026-11-24: "starts soon" was not true)
        if self._auto_waiting(f):
            return lines[0], None
        button = (tr("Back up now") if f.get("ask") and self._backup_of(f["name"], f.get("id"))
                  else tr("Ask the phone for a backup") if f.get("ask")
                  else tr("Connect over Wi-Fi instead"))
        return "<br>".join(lines), button

    def _fill_nearby_rows(self, more):
        """One row (text + button) for each further nearby phone (user request 2026-12-20: all of them)."""
        rows = self._nearby_rows
        while len(rows) < len(more):
            i = len(rows) + 1                        # index in the found list
            row = QHBoxLayout()
            label = QLabel()
            label.setWordWrap(True)
            label.setTextFormat(Qt.RichText)
            btn = QPushButton()
            btn.clicked.connect(lambda _=False, i=i: self._connect_nearby(i))
            row.addWidget(label, 1)
            row.addWidget(btn, 0, Qt.AlignVCenter)
            self.nearby_more.addLayout(row)
            rows.append((label, btn))
        for k, (label, btn) in enumerate(rows):
            if k < len(more):
                text, button = self._nearby_row(more[k])
                label.setText(text)
                label.show()
                btn.setVisible(button is not None)
                if button is not None:
                    btn.setText(button)
            else:
                label.hide()
                btn.hide()

    def _auto_waiting(self, f):
        """Nearby phone `f` is looked after by Auto backup: switched on, allowed, its app not listening."""
        return (not f.get("ask") and self._auto_target(f["name"], f.get("id")) is not None
                and self._auto_allowed(f["name"], f.get("id")))

    def _auto_ask_nearby(self, found):
        """A phone with the phone app is nearby and not connected (no USB debugging): ask it for the
        connection by itself – once each time it comes near (user request 2026-11-23); the user only
        taps "Allow" on the phone. The backup itself starts with "Back up now" (phone or here)."""
        asked = getattr(self, "_auto_asked", None)
        if asked is None:
            asked = self._auto_asked = set()
        names = {f.get("id") or f["name"] for f in found}
        asked &= names                       # gone away: asked again when it comes back
        if self.source is not None or self.busy or self.connecting or self._auto_mode \
                or self._auto_pending or getattr(self, "_auto_asking", False):
            return                           # the automatic backup is already talking to the phone
        for f in found:
            fk = f.get("id") or f["name"]
            if fk in asked or not (f.get("ask") and f.get("entry")) or not self._backup_of(f["name"], f.get("id")):
                continue
            if f.get("self") and presence.auto_due(self.cfg, phonelink.state_key(f["name"], f.get("id"))) \
                    and self._auto_target(f["name"], f.get("id")):
                continue                     # "Also start by itself" on the phone: _auto_check does it
            asked.add(fk)

            def work(entry=f["entry"], addr=f["ask"], name=f["name"]):
                try:
                    state = presence.send_ask(self.cfg, entry, addr)
                    self._nearby_info = (tr("Backup mode is already on – the backup can start.") if state == "running"
                                         else tr("Request sent – tap “Allow” on the phone."))
                    self._presence_next = time.monotonic() + 15        # look again soon
                except Exception as e:  # noqa: BLE001 - only a convenience; the button still works
                    ui.warn(tr("%s did not answer: %s", name, e))
            threading.Thread(target=work, daemon=True).start()

    def _connect_nearby(self, index=0):
        """Button of nearby phone number `index` (0 = the first row)."""
        found = list(getattr(self, "_nearby", []) or [])
        f = found[index] if 0 <= index < len(found) else (found[0] if found else None)
        hit = self._backup_of(f["name"], f.get("id")) if f and f.get("ask") and f.get("entry") else None
        if hit:                                  # "Back up now": the same one click as "Update backup"
            self._update_latest(hit[0])
            return
        if f and f.get("ask") and f.get("entry"):
            self._nearby_info_for = f["name"]
            self._nearby_info = tr("Asking the phone …")
            self._show_nearby()

            def work(entry=f["entry"], addr=f["ask"]):
                try:
                    state = presence.send_ask(self.cfg, entry, addr)
                    self._nearby_info = (tr("Backup mode is already on – the backup can start.") if state == "running"
                                         else tr("Request sent – tap “Allow” on the phone."))
                    self._presence_next = time.monotonic() + 15        # look again soon
                except Exception as e:  # noqa: BLE001 - short on the screen, the details only in the log
                    ui.warn(tr("%s did not answer: %s", f["name"], e))
                    self._nearby_info = tr("%s did not answer – a VPN on the phone can block it. Plug in the "
                                           "USB cable or use “Connect phone…”.", f["name"])
            threading.Thread(target=work, daemon=True).start()
            return
        QMessageBox.information(self, tr("Connect over Wi-Fi"), tr(
            "The phone must allow the connection once:\n\n"
            "• Phone app: open “My Mobile Media Backup” and switch on “Allow backup”, or\n"
            "• Wireless debugging: switch it on (quick-settings tile, or “Allow backup” in the app).\n\n"
            "The program connects by itself as soon as the phone is ready. Tip: in the phone app, "
            "choose “Ask me” under “When your computer wants a backup” – then the program can ask the "
            "phone and you only tap “Allow” (or “Allow without asking”: no tap at all)."))
        self._connect_phone_dialog()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_backup_columns()

    def _fit_backup_columns(self):
        """Backup page: two columns when they fit side by side, otherwise one below the other."""
        cols = getattr(self, "_backup_cols", None)
        if cols is None:
            return
        if not hasattr(self, "_backup_two_cols_width"):
            cols.setDirection(QBoxLayout.LeftToRight)
            self._backup_two_cols_width = self._backup_cols_w.minimumSizeHint().width() + 40
        want = (QBoxLayout.LeftToRight if self.width() >= self._backup_two_cols_width
                else QBoxLayout.TopToBottom)
        if cols.direction() != want:
            cols.setDirection(want)

    def closeEvent(self, event):
        if getattr(self, "_bg_running", False):
            if QMessageBox.question(self, tr("Job running"), tr(
                    "“%s” is still running in the background.\nCancel it and quit?", self.bg_title)) != QMessageBox.Yes:
                event.ignore()
                return
            self.bg_cancel.set()          # stops within a moment (reading checks it every 1 MB)
        if self.busy:
            if QMessageBox.question(self, tr("Job running"), tr("A job is still running.\n"
                                    "Cancel it and quit after the current file?")) == QMessageBox.Yes:
                self._close_when_idle = True
                self._cancel()
            event.ignore()
            return
        if wireless.hotspot_active():
            ans = QMessageBox.question(self, tr("Direct Wi-Fi"),
                                       tr("Direct Wi-Fi (the computer's own hotspot) is still on.\n"
                                          "Stop it so the computer gets its normal Wi-Fi back?"),
                                       QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel)
            if ans == QMessageBox.Cancel:
                event.ignore()
                return
            if ans == QMessageBox.Yes:
                wireless.stop_hotspot()
        self._stop.set()
        ui.set_handler(None)
        self.executor.shutdown(wait=False)
        if self.source is not None:
            try:
                self.source.close()
            except Exception:  # noqa: BLE001
                pass
        event.accept()


def _apply_theme(app, name):
    """The look (Starship / Classic) for the whole program - before any window is built."""
    theme.apply(app, name)
    if not theme.starship():
        return
    from . import gui_backups, gui_setup, gui_wireless
    theme.recolor(sys.modules[__name__], gui_backups, gui_setup, gui_wireless)
    StatusBanner.SYMBOL = {GREEN: "●", ORANGE: "▲", RED: "✕", GRAY: "○"}
    StatusBanner.LEVELS = theme.banner_levels(StatusBanner.LEVELS)


class PlainButtonsStyle(QProxyStyle):
    """Yes / No / OK / Cancel without the desktop theme's round coloured icons – just the words
    (user request 2026-11-20)."""

    def styleHint(self, hint, option=None, widget=None, data=None):
        if hint == QStyle.SH_DialogButtonBox_ButtonsHaveIcons:
            return 0
        return super().styleHint(hint, option, widget, data)


def main():
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName(DESKTOP_ID)   # Wayland: lets the desktop show our icon in the dock
    app.setWindowIcon(app_icon())
    if sys.platform.startswith("win"):
        try:  # own taskbar group + icon instead of the generic python icon
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(DESKTOP_ID)
        except Exception:  # noqa: BLE001
            pass
    app.setStyle(PlainButtonsStyle("Fusion"))
    _apply_theme(app, theme.choice(config.load()))
    if i18n.current().rtl:               # right-to-left interface language
        app.setLayoutDirection(Qt.RightToLeft)
    from . import selfupdate
    selfupdate.clean_previous()          # old version kept by an update that worked
    w = MainWindow()
    if w.cfg.get("bug_log"):                # bug and crash log (user request 2026-12-14)
        w._set_bug_log(True)
    # start maximized – on Windows the window was taller than the screen and parts were cut off
    # (user 2026-12-20); the same 1040 x 860 window does not fit small Linux laptop screens either,
    # and the user asked for a maximized start (2026-11-07). Maximized, not borderless full screen:
    # title bar and taskbar / panel stay.
    w.showMaximized()
    QTimer.singleShot(1200, w._ask_bug_log)
    from . import stallwatch                # diagnosis: what blocks the window (2026-12-11)
    w._stallwatch = stallwatch.start()
    QTimer.singleShot(1500, selfupdate.report_started)   # "the new version runs" after an update
    failed = os.environ.pop(selfupdate.FAILED_ENV, "")
    updated_from = os.environ.pop(selfupdate.UPDATED_ENV, "")
    if updated_from and not failed:          # automatic update: said once, no window (2026-12-24)
        ui.ok(tr("Updated automatically from version %s to %s.", updated_from, __version__))
        w.progress_label.setText(tr("Updated automatically from version %s to %s.", updated_from, __version__))
    if failed:                               # not tried automatically again for this version
        w.cfg["update_failed"] = failed
        config.save(w.cfg)
        QTimer.singleShot(800, lambda: QMessageBox.warning(w, tr("Update"), tr(
            "Version %s did not start on this computer, so this version (%s) was put back. Your "
            "settings are unchanged. You can download the new version by hand from the release page.",
            failed, __version__)))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

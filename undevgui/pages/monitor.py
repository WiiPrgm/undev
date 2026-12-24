"""Disc access monitor: every read the console makes while undev serves a disc, which file
it was, how long it took and whether it came from the read-ahead cache, plus a map of where
on the disc the reads go and a per-file summary."""
import csv, os, time
from PySide6.QtCore import Qt, QTimer, QAbstractTableModel, QModelIndex, QSortFilterProxyModel
from PySide6.QtGui import QPainter, QColor, QPen
from PySide6.QtWidgets import (QGridLayout, QWidget, QLineEdit, QTableView, QAbstractItemView, QHeaderView,
                               QTabWidget, QFileDialog, QToolTip, QHBoxLayout)
import undev
from undevlib.discbuild import MapAxis as Axis
from .base import Page
from ..widgets import Card, StatTile, button, section, banner, muted
from ..jobs import background
from ..theme import ACCENT, OK, WARN, DANGER, MUTED, BORDER

MAX_EVENTS = 200_000
BUCKETS = 720
RECENT_S = 2.0
KIND_LABEL = {"read": "Read", "seek": "Seek", "audio": "Audio"}

# an event: [wall time, kind, offset, length, seconds, cached bytes, error, generation,
#            file name, kind of region, offset in file]
T, KIND, OFF, LEN, SECS, CACHED, ERR, GEN, FILE, RKIND, FOFF = range(11)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1000 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1000.0


def err_text(e):
    if not e:
        return ""
    if e == -1:
        return "cut off by a drive reset"
    return "%06X %s" % (e, undev.E_NAMES.get(e, ("",))[0])


class ReadsModel(QAbstractTableModel):
    COLS = ["Time", "Kind", "Offset", "Length", "File", "Offset in file", "Took", "Cache", "Error"]

    def __init__(self, page):
        super().__init__()
        self.page = page
        self.rows = page.events

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return len(self.COLS)

    def headerData(self, s, o, role=Qt.DisplayRole):
        if o == Qt.Horizontal and role == Qt.DisplayRole:
            return self.COLS[s]
        return None

    def data(self, idx, role=Qt.DisplayRole):
        ev = self.rows[idx.row()]
        c = idx.column()
        if role == Qt.DisplayRole:
            if c == 0:
                return time.strftime("%H:%M:%S", time.localtime(ev[T])) + ".%03d" % int(ev[T] * 1000 % 1000)
            if c == 1:
                return KIND_LABEL.get(ev[KIND], ev[KIND])
            if c == 2:
                return "%#011x" % ev[OFF]
            if c == 3:
                return "%#x" % ev[LEN] if ev[LEN] else ""
            if c == 4:
                return ev[FILE] or ("…" if ev[FILE] is None else "–")
            if c == 5:
                return "%#x" % ev[FOFF] if ev[FILE] else ""
            if c == 6:
                return ("%.1f ms" % (ev[SECS] * 1000)) if ev[KIND] != "audio" else ""
            if c == 7:
                if ev[KIND] != "read" or not ev[LEN]:
                    return ""
                if ev[CACHED] >= ev[LEN]:
                    return "cache"
                return "disc" if not ev[CACHED] else "%d%% cache" % (100 * ev[CACHED] // ev[LEN])
            if c == 8:
                return err_text(ev[ERR])
        elif role == Qt.ForegroundRole:
            if ev[ERR]:
                return QColor(DANGER)
            if c == 7 and ev[KIND] == "read" and ev[CACHED] >= ev[LEN] > 0:
                return QColor(OK)
            if c == 1 and ev[KIND] != "read":
                return QColor(MUTED)
        elif role == Qt.ToolTipRole and c == 4 and ev[FILE]:
            return ev[FILE]
        elif role == Qt.UserRole:                        # for the filter
            return ev[FILE] or ""
        return None

    def append(self, n):
        """n events were added at the end of page.events."""
        first = len(self.rows) - n
        self.beginInsertRows(QModelIndex(), first, len(self.rows) - 1)
        self.endInsertRows()


class FilesModel(QAbstractTableModel):
    COLS = ["File", "Reads", "Data", "Share", "First read", "Last read"]

    def __init__(self):
        super().__init__()
        self.rows = []            # [name, reads, bytes, first, last]
        self.total = 0

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return len(self.COLS)

    def headerData(self, s, o, role=Qt.DisplayRole):
        if o == Qt.Horizontal and role == Qt.DisplayRole:
            return self.COLS[s]
        return None

    def data(self, idx, role=Qt.DisplayRole):
        r = self.rows[idx.row()]
        c = idx.column()
        if role == Qt.DisplayRole:
            if c == 0:
                return r[0]
            if c == 1:
                return "{:,}".format(r[1])
            if c == 2:
                return human(r[2])
            if c == 3:
                return "%.1f%%" % (100.0 * r[2] / self.total) if self.total else ""
            if c in (4, 5):
                t = r[3 if c == 4 else 4]
                return time.strftime("%H:%M:%S", time.localtime(t)) + ".%03d" % int(t * 1000 % 1000)
        elif role == Qt.UserRole:                        # sort keys
            return (r[0].lower(), r[1], r[2], r[2], r[3], r[4])[c]
        elif role == Qt.ToolTipRole and c == 0:
            return r[0]
        return None

    def set(self, files, total):
        self.beginResetModel()
        self.rows = [[k] + v for k, v in files.items()]
        self.total = total
        self.endResetModel()


class DiscHeat(QWidget):
    """Where on the disc the reads went: brighter is more data, the flash is the last two
    seconds, the line is the last read. Hover for the file at that spot."""

    def __init__(self, page):
        super().__init__()
        self.page = page
        self.setMinimumHeight(70)
        self.setMouseTracking(True)

    def _frac(self, x):
        w = self.width() - 20
        return min(max(0.0, (x - 10) / max(1, w)), 1.0)

    def mouseMoveEvent(self, e):
        p = self.page
        if not p.disc_size:
            return
        f = self._frac(e.position().x())
        off = p.axis.offset(f)
        if isinstance(off, tuple):
            text = "%#x – %#x: nothing on the disc here" % off
        else:
            m = p.maps.get(p.gen)
            hit = m.lookup(off) if m else None
            b = min(BUCKETS - 1, int(f * BUCKETS))
            text = "%#x  %s\n%s read around here" % (off, (hit[0] if hit else "–"), human(p.buckets[b]))
        QToolTip.showText(e.globalPosition().toPoint(), text, self)

    def paintEvent(self, e):
        import math
        p = self.page
        g = QPainter(self)
        r = self.rect().adjusted(0, 0, -1, -1)
        g.setPen(QColor(BORDER)); g.setBrush(QColor("#11161C")); g.drawRoundedRect(r, 8, 8)
        x0, w, top, h = 10, r.width() - 20, 10, r.height() - 34
        X = lambda f: x0 + w * f                         # noqa: E731
        g.setPen(QColor(MUTED))
        lab = r.adjusted(10, 0, -10, -6)
        if not p.disc_size:
            g.drawText(r, Qt.AlignCenter, "No disc being served")
            g.end()
            return
        ax = p.axis
        for s_, e_, f0, f1 in ax.segs:                   # the stretches that hold something
            g.fillRect(int(X(f0)), top, max(1, int(X(f1) - X(f0))), h, QColor("#161D26"))
        peak = max(p.buckets) or 1
        bw = w / BUCKETS
        for i, v in enumerate(p.buckets):
            if v:
                c = QColor(ACCENT); c.setAlpha(min(255, 50 + int(205 * math.log1p(v) / math.log1p(peak))))
                g.fillRect(int(x0 + i * bw), top, max(1, int(bw + 0.999)), h, c)
        now = time.time()
        for t, off, n in p.recent:
            if now - t < RECENT_S:
                c = QColor("#FFFFFF"); c.setAlpha(int(230 * (1 - (now - t) / RECENT_S)))
                for f0, f1, _ in ax.spans(off, max(n, 1)) or [(ax.frac(off), ax.frac(off), 0)]:
                    g.fillRect(int(X(f0)), top - 4, max(2, int(X(f1) - X(f0))), h + 8, c)
        if p.last_off is not None:
            x = X(ax.frac(p.last_off))
            g.setPen(QPen(QColor(WARN), 2)); g.drawLine(int(x), top - 6, int(x), top + h + 6)
        g.setPen(QColor(MUTED))
        for i, (s_, e_, f0, f1) in enumerate(ax.segs):
            if i:                                        # a break: an empty stretch left out
                xb = X(f0 - Axis.BREAK / 2)
                pen = QPen(QColor("#4A5566"), 1, Qt.DashLine)
                g.setPen(pen)
                g.drawLine(int(xb - 3), top - 2, int(xb - 3), top + h + 2)
                g.drawLine(int(xb + 3), top - 2, int(xb + 3), top + h + 2)
                g.setPen(QColor(MUTED))
            label = "%#x" % s_ if s_ else "0 (inner edge)"
            room = (X(ax.segs[i + 1][2]) if i + 1 < len(ax.segs) else X(1.0) - 90) - X(f0)
            if room > 90:
                g.drawText(int(X(f0)) + (4 if i else 0), r.bottom() - 6, label)
        end = "%#x" % ax.segs[-1][1]
        g.drawText(lab, Qt.AlignRight | Qt.AlignBottom, end)
        g.end()


class MonitorPage(Page):
    title = "Disc access monitor"

    def __init__(self, win):
        super().__init__(win)
        self.events = []
        self.maps = {}                  # generation -> DiscMap
        self.pending_map = {}           # generation -> [events waiting for the map]
        self.gen = 0
        self._emu = None
        self._img = None
        self.disc_size = 0
        self.axis = Axis(1)
        self.frozen = False
        self.reset_stats()

        self.freeze_btn = button("Freeze view", tip="Stop updating the tables and map (reads are still recorded)")
        self.freeze_btn.setCheckable(True)
        self.freeze_btn.toggled.connect(self._freeze)
        self.header.addWidget(self.freeze_btn)
        self.header.addWidget(button("Clear", fn=self.clear))
        self.header.addWidget(button("Export CSV…", fn=self.export))

        self.note = banner("Serve a disc on the Disc drive page, or through a hub on the Network hub page: the "
                           "console's reads show up here as it makes them, with the file each one is in, how long "
                           "it took, and whether it came from the read-ahead cache.")
        self.lay.addWidget(self.note)
        g = QGridLayout(); g.setSpacing(12)
        self.t_reads, self.t_data = StatTile("Reads"), StatTile("Data")
        self.t_rate, self.t_busy = StatTile("Throughput"), StatTile("Busiest file")
        for i, t in enumerate((self.t_reads, self.t_data, self.t_rate, self.t_busy)):
            g.addWidget(t, 0, i)
        self.lay.addLayout(g)

        hc = Card(pad=16)
        row = QHBoxLayout(); row.addWidget(section("Where on the disc"), 1)
        self.map_note = muted("")
        row.addWidget(self.map_note)
        hc.lay.addLayout(row)
        self.heat = DiscHeat(self)
        hc.lay.addWidget(self.heat)
        self.lay.addWidget(hc)

        self.filter = QLineEdit(); self.filter.setPlaceholderText("Filter by file name…")
        self.filter.setClearButtonEnabled(True)
        self.tabs = QTabWidget()
        self.reads_model = ReadsModel(self)
        self.reads_proxy = QSortFilterProxyModel(); self.reads_proxy.setSourceModel(self.reads_model)
        self.reads_proxy.setFilterRole(Qt.UserRole); self.reads_proxy.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.reads_view = self._view(self.reads_proxy, stretch=4)
        for col, wd in enumerate((100, 64, 112, 84, 0, 104, 76, 84, 170)):
            if wd:
                self.reads_view.setColumnWidth(col, wd)
        self.files_model = FilesModel()
        self.files_proxy = QSortFilterProxyModel(); self.files_proxy.setSourceModel(self.files_model)
        self.files_proxy.setSortRole(Qt.UserRole)
        self.files_proxy.setFilterKeyColumn(0); self.files_proxy.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.files_view = self._view(self.files_proxy, stretch=0)
        self.files_view.setSortingEnabled(True)
        for col, wd in enumerate((0, 80, 90, 70, 110, 110)):
            if wd:
                self.files_view.setColumnWidth(col, wd)
        self.files_view.sortByColumn(2, Qt.DescendingOrder)
        self.tabs.addTab(self.reads_view, "Reads")
        self.tabs.addTab(self.files_view, "Files")
        bar = QHBoxLayout(); bar.addWidget(self.tabs, 1)
        self.filter.textChanged.connect(self._filter)
        self.tabs.setCornerWidget(self.filter, Qt.TopRightCorner)
        self.filter.setMinimumWidth(260)
        self.lay.addLayout(bar, 1)

        self.timer = QTimer(self); self.timer.setInterval(250); self.timer.timeout.connect(self.tick)
        self.timer.start()
        self.update_tiles()

    def _view(self, model, stretch):
        v = QTableView(); v.setObjectName("MonitorTable")
        v.setModel(model)
        v.verticalHeader().setVisible(False)
        v.verticalHeader().setDefaultSectionSize(26)
        v.setShowGrid(False)
        v.setSelectionBehavior(QAbstractItemView.SelectRows)
        v.setEditTriggers(QAbstractItemView.NoEditTriggers)
        v.setTextElideMode(Qt.ElideMiddle)
        v.setWordWrap(False)
        h = v.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.Interactive)
        h.setStretchLastSection(False)
        h.setSectionResizeMode(stretch, QHeaderView.Stretch)
        h.setDefaultSectionSize(110)
        return v

    # ------------------------------------------------------------------ data
    def reset_stats(self):
        self.n_reads = self.n_bytes = self.n_cached = self.n_errors = 0
        self.files = {}                 # name -> [reads, bytes, first, last]
        self.buckets = [0] * BUCKETS
        self.recent = []                # (t, off, length) of the last few seconds
        self.last_off = None
        self.t_first = None

    def clear(self):
        self.reads_model.beginResetModel()
        del self.events[:]
        self.reads_model.endResetModel()
        self.pending_map = {}
        self.reset_stats()
        self.files_model.set({}, 0)
        self.update_tiles()
        self.heat.update()

    def _freeze(self, on):
        self.frozen = on
        if not on:
            self.refresh_views()

    def _filter(self, text):
        self.reads_proxy.setFilterFixedString(text)
        self.files_proxy.setFilterFixedString(text)

    def current_emu(self):
        """The local drive emulator, else the disc a connected hub serves (undevlib.hub.HubDrive)."""
        job = self.state.serving
        emu = getattr(job, "emu", None) if job else None
        return emu if emu is not None else getattr(self.state, "remote_drive", None)

    def tick(self):
        emu = self.current_emu()
        if emu is not self._emu:
            if emu is not None:
                self.clear()                         # a new serving session starts afresh
            self._emu, self._img = emu, None
        if emu is None:
            self.note.setVisible(not self.events)
            return
        self.note.hide()
        if emu.img is not self._img:                 # served disc (or a disc change)
            self._img = emu.img
            self.gen += 1
            self.disc_size = emu.img.size
            self.axis = Axis(self.disc_size)
            self.buckets = [0] * BUCKETS
            self.map_note.setText("reading the disc's file system…")
            gen, img = self.gen, emu.img
            keys = self.win.key_files(getattr(img, "path", None))
            from undevlib.discbuild import disc_map
            mapper = getattr(emu, "disc_map", None)       # a hub's disc: its map comes from the hub
            background(self.win, lambda job: mapper(keys) if mapper else disc_map(img, keys), log=False,
                       on_done=lambda m: self._map_ready(gen, m),
                       on_fail=lambda e: self.map_note.setText("can't map the disc: " + e.split("\n")[0]))
        new = []
        q = emu.access
        while q and len(new) < 20000:
            t, kind, off, n, secs, cached, err = q.popleft()
            new.append([t, kind, off, n, secs, cached, err, self.gen, None, None, 0])
        if new:
            self.ingest(new)
        if not self.frozen:
            if new:
                self.reads_model.append(len(new))
                if self.reads_view.verticalScrollBar().value() >= self.reads_view.verticalScrollBar().maximum() - 40:
                    self.reads_view.scrollToBottom()
            self.update_tiles()
            self.heat.update()

    def ingest(self, new):
        m = self.maps.get(self.gen)
        now = time.time()
        for ev in new:
            self.events.append(ev)
            if m is not None:
                self._attribute(ev, m)
            else:
                self.pending_map.setdefault(ev[GEN], []).append(ev)
            if ev[KIND] == "read":
                self.n_reads += 1
                if ev[ERR]:
                    self.n_errors += 1
                got = ev[LEN] if not ev[ERR] else ev[CACHED]
                self.n_bytes += got
                self.n_cached += min(ev[CACHED], ev[LEN])
                if self.t_first is None:
                    self.t_first = ev[T]
            if ev[LEN] and self.disc_size and ev[GEN] == self.gen:
                self._bucket(ev[OFF], ev[LEN])
            self.recent.append((ev[T] + ev[SECS], ev[OFF], ev[LEN]))
            self.last_off = ev[OFF]
        self.recent = [r for r in self.recent[-400:] if now - r[0] < RECENT_S]
        if len(self.events) > MAX_EVENTS:
            drop = len(self.events) - MAX_EVENTS + MAX_EVENTS // 10
            self.reads_model.beginResetModel()
            del self.events[:drop]
            self.reads_model.endResetModel()
        if not self.frozen:
            self.files_model.set(self.files, self.file_total())

    def _bucket(self, off, n):
        for f0, f1, k in self.axis.spans(off, n):
            b0 = min(BUCKETS - 1, int(f0 * BUCKETS))
            b1 = min(BUCKETS - 1, max(b0, int(f1 * BUCKETS - 1e-9)))
            per = k / (b1 - b0 + 1)
            for b in range(b0, b1 + 1):
                self.buckets[b] += per

    def _rebucket(self):
        self.buckets = [0] * BUCKETS
        for ev in self.events:
            if ev[LEN] and ev[GEN] == self.gen:
                self._bucket(ev[OFF], ev[LEN])

    def _attribute(self, ev, m):
        hit = m.lookup(ev[OFF])
        ev[FILE], ev[RKIND], ev[FOFF] = (hit[0], hit[1], hit[2]) if hit else ("", None, 0)
        if ev[KIND] in ("read", "audio") and ev[LEN] and not ev[ERR]:
            for name, kind, foff, n in m.spans(ev[OFF], ev[LEN]):
                f = self.files.get(name)
                if f is None:
                    self.files[name] = [1, n, ev[T], ev[T]]
                else:
                    f[0] += 1
                    f[1] += n
                    f[3] = ev[T]

    def _map_ready(self, gen, m):
        self.maps[gen] = m
        if gen == self.gen:
            self.map_note.setText(m.note or ("%d files" % m.files) + (
                " · decrypted with %s" % os.path.basename(m.key_file) if m.key_file else ""))
            self.axis = Axis.from_map(m, self.disc_size)
            self._rebucket()
        for ev in self.pending_map.pop(gen, []):
            self._attribute(ev, m)
        self.refresh_views()

    def refresh_views(self):
        if self.events:
            self.reads_model.dataChanged.emit(self.reads_model.index(0, 0),
                                              self.reads_model.index(len(self.events) - 1, len(ReadsModel.COLS) - 1))
        self.files_model.set(self.files, self.file_total())
        self.update_tiles()
        self.heat.update()

    def file_total(self):
        return max(1, sum(v[1] for v in self.files.values()))

    def update_tiles(self):
        if not self.n_reads and not self.events:
            for t in (self.t_reads, self.t_data, self.t_rate, self.t_busy):
                t.set("–", "")
            self.t_reads.set("0", "0xA8 commands")
            return
        pc = (100.0 * self.n_cached / self.n_bytes) if self.n_bytes else 0
        self.t_reads.set("{:,}".format(self.n_reads), "0xA8 commands · %.0f%% from the read-ahead cache%s"
                         % (pc, (" · %d failed" % self.n_errors) if self.n_errors else ""))
        self.t_data.set(human(self.n_bytes), "since serving began")
        now = time.time()
        win = [ev for ev in self.events[-5000:] if ev[KIND] == "read" and now - (ev[T] + ev[SECS]) <= 5.0]
        b = sum(ev[LEN] for ev in win if not ev[ERR])
        span = min(5.0, max(0.25, now - self.t_first)) if self.t_first else 5.0
        self.t_rate.set("%.1f MB/s" % (b / span / 1e6) if win else "idle", "last 5 s")
        if self.files:
            name, f = max(self.files.items(), key=lambda kv: kv[1][1])
            self.t_busy.set(os.path.basename(name) or name, "%.1f%% of the data · %s" % (
                100.0 * f[1] / self.file_total(), name))
        else:
            self.t_busy.set("–", "waiting for the disc's file list" if self.events else "")

    # ------------------------------------------------------------------ export
    def export(self):
        if not self.events:
            return
        p, _ = QFileDialog.getSaveFileName(self, "Export reads", "disc-reads.csv", "CSV files (*.csv)")
        if not p:
            return
        with open(p, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["time", "kind", "offset", "length", "file", "offset_in_file", "seconds",
                        "bytes_from_cache", "error"])
            for ev in self.events:
                w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ev[T])) + ".%03d" % int(ev[T] * 1000 % 1000),
                            ev[KIND], "%#x" % ev[OFF], ev[LEN], ev[FILE] or "", "%#x" % ev[FOFF] if ev[FILE] else "",
                            "%.6f" % ev[SECS], ev[CACHED], err_text(ev[ERR])])
        self.win.log("[monitor] exported %d rows to %s" % (len(self.events), p))

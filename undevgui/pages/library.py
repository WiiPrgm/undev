"""Game library: every disc undev can serve in the games folder (and its subfolders)."""
import os, subprocess, sys
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QHBoxLayout, QGridLayout, QLineEdit, QFileDialog, QTableWidgetItem,
                               QAbstractItemView, QHeaderView)
from .base import Page
from ..jobs import run_job
from ..widgets import Card, banner, button, muted, section, table, kv_grid, set_banner, human
from ..theme import DANGER, MUTED, WARN
from undevlib import library

COLS = ["Title", "Game ID", "Type", "Signed", "Size", "Served", "File"]
TITLE, FILE = 0, 6
SHORT = {".rpf": ".rpf", ".dlf": ".dlf", ".rvm": ".rvm", ".iso": ".iso", ".gcm": ".gcm", ".wbfs": ".wbfs",
         "folder": "folder"}
TONES = {"bad": DANGER, "warn": WARN, "muted": MUTED}


def short_name(g):
    """File name (or folder name) for the table; the full path is in the tooltip and details."""
    rel = g["rel"].rstrip("\\/")
    return os.path.basename(rel) + ("/" if g["kind"] == "folder" else "")


def reveal(path):
    """Show a file in the system's file manager."""
    path = os.path.normpath(path)
    try:
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", path])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            subprocess.Popen(["xdg-open", path if os.path.isdir(path) else os.path.dirname(path)])
    except OSError:
        pass


class LibraryPage(Page):
    title = "Game library"

    def __init__(self, win):
        super().__init__(win)
        self.header.addWidget(button("Change folder…", fn=self.change_folder,
                                     tip="Choose the folder undev looks through for games"))
        self.rescan_btn = button("Rescan", fn=win.rescan_library)
        self.header.addWidget(self.rescan_btn)
        self.serve_btn = button("Serve", "Primary", self.serve, "Load the selected game in the disc drive")
        self.header.addWidget(self.serve_btn)

        top = QHBoxLayout()
        self.where = muted("")
        self.where.setTextInteractionFlags(Qt.TextSelectableByMouse)
        top.addWidget(self.where, 1)
        self.filter = QLineEdit(); self.filter.setPlaceholderText("Filter by title, game ID or file")
        self.filter.setFixedWidth(300); self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(lambda _t: self.fill())
        top.addWidget(self.filter)
        self.lay.addLayout(top)
        self.banner = banner("")
        self.lay.addWidget(self.banner)

        row = QHBoxLayout(); row.setSpacing(16)
        self.table = table(COLS, stretch=FILE, mono=False)
        self.table.setTextElideMode(Qt.ElideRight)
        self.table.horizontalHeader().setSectionResizeMode(TITLE, QHeaderView.Interactive)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(TITLE, Qt.AscendingOrder)
        self.table.itemSelectionChanged.connect(self.selected)
        self.table.doubleClicked.connect(lambda _i: self.serve())
        row.addWidget(self.table, 3)

        d = Card(pad=18, spacing=10); d.setFixedWidth(320)
        self.d_title = section("No game selected"); self.d_title.setWordWrap(True)
        d.lay.addWidget(self.d_title)
        self.d_w, self.d_set = kv_grid()
        d.lay.addWidget(self.d_w)
        g = QGridLayout(); g.setSpacing(8)
        self.b_serve = button("Serve", "Primary", self.serve)
        self.b_unpack = button("Unpack…", fn=self.unpack, tip="Unpack this .rpf into an editable game folder")
        self.b_build = button("Build…", fn=self.build, tip="Open this game on the Make DLF / RPF / RVM page")
        self.b_show = button("Show file", fn=lambda: reveal(self.current["path"]) if self.current else None)
        self.b_master = button("Master…", fn=self.master, tip="Write an RVT-R master (.rvm) of this game")
        self.b_unlock = button("Save unlocked copy…", fn=self.unlock,
                               tip="A copy of this password-protected master that needs no password")
        self.b_verify = button("Verify", fn=self.verify, tip="Check this master's disc against the CRC-16 its "
                                                           "header records (reads the whole file)")
        self.verified = {}           # (path, mtime, bytes) -> verify_master's result
        for i, b in enumerate((self.b_serve, self.b_show, self.b_unpack, self.b_build, self.b_master, self.b_unlock,
                               self.b_verify)):
            g.addWidget(b, i // 2, i % 2)
        d.lay.addLayout(g)
        d.lay.addStretch(1)
        row.addWidget(d)
        self.lay.addLayout(row, 1)
        self.current = None
        self.rows = {}               # path -> row index
        self.fill()

    # ---------------------------------------------------------------- data
    def visible(self):
        f = self.filter.text().strip().lower()
        out = []
        for g in self.state.library:
            info = self.state.library_info.get(g["path"], {})
            hay = " ".join(str(x) for x in (g["rel"], info.get("game_id"), info.get("title"))).lower()
            if not f or f in hay:
                out.append(g)
        return out

    def row_values(self, g):
        info = self.state.library_info.get(g["path"])
        served = self.win.last_served().get(os.path.normcase(os.path.abspath(g["path"])))
        if info is None:
            return ["reading…", "", SHORT[g["kind"]], "", human(g["bytes"]), library.ago(served), short_name(g)], None
        if info.get("locked") in ("password", "wrong"):
            return ["(password-protected)", "", SHORT[g["kind"]], "password", human(g["bytes"]), library.ago(served),
                    short_name(g)], None
        if info.get("error"):
            return [info["error"][:60], "", SHORT[g["kind"]], "", human(g["bytes"]), library.ago(served), short_name(g)], "bad"
        signed = {"debug (dev)": "dev", "retail": "retail"}.get(info.get("signed"), info.get("signed") or "–")
        if info.get("ios") is not None:
            signed += " · IOS %s" % info["ios"]
        if g["kind"] == "folder":
            signed = "not built"
        elif info.get("gamecube"):
            signed = "GameCube"
        size = info.get("bytes") if g["kind"] in (".dlf", "folder") else g["bytes"]
        tone = "warn" if info.get("retail") else ("muted" if g["kind"] == "folder" else None)
        title = info.get("title") or ("(password-protected)" if info.get("locked") else
                                      "(not a Wii disc)" if not (info.get("wii") or info.get("gamecube"))
                                      and g["kind"] != "folder" else "")
        return [title, info.get("game_id") or "", SHORT[g["kind"]], signed, human(size),
                library.ago(served), short_name(g)], tone

    def fill(self):
        keep = self.current["path"] if self.current else None
        self.table.setSortingEnabled(False)
        games = self.visible()
        self.table.setRowCount(len(games))
        self.rows = {}
        from PySide6.QtGui import QColor
        for r, g in enumerate(games):
            vals, tone = self.row_values(g)
            for c, v in enumerate(vals):
                it = QTableWidgetItem(v)
                it.setData(Qt.UserRole, g["path"])
                it.setToolTip(g["rel"])
                if tone:
                    it.setForeground(QColor(TONES[tone]))
                self.table.setItem(r, c, it)
            self.rows[g["path"]] = r
        self.table.setSortingEnabled(True)               # re-sorts: find rows by path again
        self.rows = {self.table.item(r, 0).data(Qt.UserRole): r for r in range(self.table.rowCount())}
        self.table.resizeRowsToContents()
        self.table.resizeColumnToContents(TITLE)
        self.table.setColumnWidth(TITLE, min(max(self.table.columnWidth(TITLE), 160), 280))
        if keep in self.rows:
            self.table.blockSignals(True)
            self.table.selectRow(self.rows[keep])
            self.table.blockSignals(False)
        self.status()

    def library_updated(self, path):
        """One game's details arrived."""
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it and it.data(Qt.UserRole) == path:
                g = next((x for x in self.state.library if x["path"] == path), None)
                if g:
                    vals, tone = self.row_values(g)
                    from PySide6.QtGui import QColor
                    for c, v in enumerate(vals):
                        cell = self.table.item(r, c)
                        cell.setText(v)
                        cell.setForeground(QColor(TONES[tone]) if tone else self.table.palette().text().color())
                if self.current and self.current["path"] == path:
                    self.show_details()
                break

    def status(self):
        folder = self.win.games_folder()
        n = len(self.state.library)
        scanning = self.state.library_scanning
        self.where.setText("%s  ·  %s" % (folder, "scanning…" if scanning else "%d disc%s" % (n, "" if n == 1 else "s")))
        self.rescan_btn.setEnabled(not scanning)
        if self.state.library_note:
            set_banner(self.banner, self.state.library_note, warn=True)
        elif not n and not scanning:
            set_banner(self.banner, "No games found in %s or its subfolders. Put .rpf, .rvm, .iso, .gcm or .wbfs discs or "
                                    "unpacked game folders there, or click Change folder…" % folder)
        else:
            set_banner(self.banner, "")

    # ---------------------------------------------------------------- selection
    def selected(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            self.current = None
        else:
            path = self.table.item(rows[0].row(), 0).data(Qt.UserRole)
            self.current = next((g for g in self.state.library if g["path"] == path), None)
        self.show_details()

    def show_details(self):
        g = self.current
        for b in (self.b_serve, self.b_unpack, self.b_build, self.b_show, self.b_master, self.b_unlock, self.b_verify):
            b.setEnabled(g is not None)
        self.serve_btn.setEnabled(g is not None and g["kind"] != "folder")
        retail = bool(g and (self.state.library_info.get(g["path"]) or {}).get("retail"))
        for b in (self.serve_btn, self.b_serve):
            b.setText("Convert…" if retail else "Serve")
            b.setToolTip("Rebuild this retail disc as a dev disc the NDEV can boot" if retail else
                         "Load the selected game in the disc drive")
        if not g:
            self.d_title.setText("No game selected")
            self.d_set([("", "Pick a game to see its details. Double-click to serve it.")])
            return
        info = self.state.library_info.get(g["path"]) or {}
        self.d_title.setText(" · ".join(x for x in (info.get("game_id"), info.get("title")) if x) or g["rel"])
        rows = [("File", g["rel"]), ("Type", library.KIND[g["kind"]])]
        size = info.get("bytes") if g["kind"] in (".dlf", "folder") else g["bytes"]
        rows.append(("Size", human(size)))
        if info.get("files") is not None:
            rows.append(("Files", info["files"]))
        if info.get("signed"):
            rows.append(("Signed", "%s · IOS %s" % (info["signed"], info.get("ios"))))
            rows.append(("Title ID", info.get("title_id")))
        if info.get("wii"):
            rows.append(("Hashing / encryption", "%s / %s" % ("on" if info.get("hashing") else "off",
                                                             "on" if info.get("encryption") else "off")))
        elif info.get("gamecube"):
            rows.append(("Format", "GameCube disc"))
            rows.append(("Audio streaming", "yes, buffer size %d" % info["stream_buffer"]
                         if info.get("audio_streaming") else "no"))
        if "master_layout" in info or info.get("protected"):
            rows.append(("Master", info.get("master_layout") or "password-protected"))
            v = self.verified.get(self._vkey(g))
            if v is not None:
                rows.append(("Checksums", "header and disc OK (CRC-16 %04X)" % v["computed"] if v["crc_ok"] else
                             "problem: " + (v["note"] or "couldn't be checked")))
            elif info.get("master_header"):
                rows.append(("Checksums", "header problem: " + info["master_header"]))
            elif "master_header" in info:
                rows.append(("Checksums", "header OK · disc not checked yet (Verify reads the whole file)"))
        served = self.win.last_served().get(os.path.normcase(os.path.abspath(g["path"])))
        rows.append(("Last served", library.ago(served)))
        if info.get("locked") in ("password", "wrong"):
            rows.append(("Password", "made with makervm -e, and undev couldn't work it out: it asks for the password "
                                     "when you serve it"))
        elif info.get("error"):
            rows.append(("Problem", info["error"]))
        for n in info.get("notes", []):
            rows.append(("Note", n))
        self.d_set(rows)
        self.b_serve.setEnabled(g["kind"] != "folder")
        self.b_unpack.setEnabled(g["kind"] == ".rpf")
        self.b_build.setEnabled(g["kind"] in ("folder", ".dlf"))
        self.b_build.setText({"folder": "Build .dlf…", ".dlf": "Pack .rpf…"}.get(g["kind"], "Build…"))
        self.b_master.setEnabled(not info.get("retail") and not info.get("error"))
        self.b_unlock.setEnabled(bool(info.get("protected")))
        self.b_verify.setEnabled("master_layout" in info or bool(info.get("protected")))

    # ---------------------------------------------------------------- actions
    def serve(self):
        g = self.current
        if not g or g["kind"] == "folder":
            return
        if (self.state.library_info.get(g["path"]) or {}).get("retail"):
            return self.win.convert_retail(g["path"])
        if self.state.serving:
            self.win.alert("Game library", "The disc drive is already serving a game. Stop it first.")
            return
        self.win.serve_game(g["path"])

    def unpack(self):
        g = self.current
        if g and g["kind"] == ".rpf":
            make = self.win.pages[self.win.page_labels.index("Make DLF / RPF / RVM")]
            tab = make.tabs.widget(1).widget()
            tab.src.set(g["path"]); tab.dst.set(os.path.splitext(g["path"])[0])
            make.tabs.setCurrentIndex(1)
            self.win.goto("Make DLF / RPF / RVM")

    def build(self):
        g = self.current
        if not g:
            return
        if (self.state.library_info.get(g["path"]) or {}).get("retail"):
            return self.win.convert_retail(g["path"])
        make = self.win.pages[self.win.page_labels.index("Make DLF / RPF / RVM")]
        if g["kind"] == "folder":
            b = make.build
            b.folder.set(g["path"]); b.load_folder(g["path"])
            b.as_dlf.setChecked(True)
            b.out.set(os.path.join(g["path"], os.path.basename(g["path"].rstrip("\\/")) + ".dlf"))
            make.tabs.setCurrentIndex(0)
        else:
            tab = make.tabs.widget(2).widget()
            tab.src.set(g["path"]); tab.dst.set(os.path.splitext(g["path"])[0] + ".rpf")
            make.tabs.setCurrentIndex(2)
        self.win.goto("Make DLF / RPF / RVM")

    def _vkey(self, g):
        return (g["path"], g.get("mtime"), g.get("bytes"))

    def verify(self):
        g = self.current
        if not g:
            return
        make = self._make_page()
        if not make.master._can_open(g["path"]):
            return
        path, key = g["path"], self._vkey(g)

        def work(job):
            import undev
            return undev.verify_master(path, progress=lambda d, t: job.progress.emit(d, t, "Checking"),
                                       cancel=lambda: job.cancel)

        def done(res):
            self.verified[key] = res
            self.win.log("[verify] %s: %s" % (os.path.basename(path), "the disc matches its header's CRC-16 (%04X)"
                                              % res["computed"] if res["crc_ok"] else res["note"]))
            if not res["crc_ok"]:
                self.win.alert("Verify", "%s: %s." % (os.path.basename(path), res["note"]))
            self.show_details()
        run_job(self.win, "Checking %s" % os.path.basename(path), work, done)

    def _make_page(self):
        return self.win.pages[self.win.page_labels.index("Make DLF / RPF / RVM")]

    def master(self):
        g = self.current
        if g:
            self._make_page().show_master(g["path"])
            self.win.goto("Make DLF / RPF / RVM")

    def unlock(self):
        g = self.current
        if g:
            import undev
            make = self._make_page()
            tab = make.master
            tab.usrc.set(g["path"]); tab.udst.set(undev.default_unlocked_name(g["path"]))
            make.tabs.setCurrentIndex(3)
            self.win.goto("Make DLF / RPF / RVM")
            tab.unlock()

    def change_folder(self):
        p = QFileDialog.getExistingDirectory(self, "Games folder", self.win.games_folder())
        if p:
            self.win.set_games_folder(os.path.normpath(p))

    def refresh(self):
        self.fill()
        self.show_details()

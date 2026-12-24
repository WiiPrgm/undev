import bisect, os
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QHBoxLayout, QComboBox, QCheckBox, QFileDialog, QGridLayout, QLabel, QMenu
from .base import Page
from ..widgets import Card, StatTile, banner, button, muted, section, kv_grid, set_banner, human
from ..jobs import background
from .. import controller
import undev

FILTER = "Disc images (*.rpf *.dlf *.rvm *.gcm *.iso *.wbfs);;All files (*)"


class DrivePage(Page):
    title = "Disc drive"

    def __init__(self, win):
        super().__init__(win)
        self.serve_btn = button("Serve", "Primary", self.serve,
                                "Emulate the console's disc drive with this image")
        self.stop_btn = button("Stop", fn=self.stop)
        self.header.addWidget(self.stop_btn); self.header.addWidget(self.serve_btn)
        self.banner = banner("")
        self.lay.addWidget(self.banner)

        row = QHBoxLayout(); row.setSpacing(16)
        left = Card(pad=20, spacing=12)
        left.lay.addWidget(section("Disc image"))
        pick = QHBoxLayout()
        self.combo = QComboBox(); self.combo.setMinimumWidth(320)
        self.combo.currentIndexChanged.connect(self._picked)
        pick.addWidget(self.combo, 1)
        self.browse_btn = button("Browse…", fn=self.browse)
        self.rescan_btn = button("Rescan", fn=win.rescan_library, tip="Look through the games folder again")
        pick.addWidget(self.browse_btn); pick.addWidget(self.rescan_btn)
        left.lay.addLayout(pick)
        self.where = muted("")
        left.lay.addWidget(self.where)
        self.info_w, self.set_info = kv_grid()
        left.lay.addWidget(self.info_w)
        self.reset_cb = QCheckBox("Reset the console after loading the disc")
        self.reset_cb.setChecked(win.setting("drive/reset_after", True, type=bool))
        self.reset_cb.toggled.connect(lambda v: win.settings.setValue("drive/reset_after", v))
        self.verbose_cb = QCheckBox("Log every drive command (slower)")
        self.verbose_cb.setChecked(win.setting("drive/verbose", False, type=bool))
        self.verbose_cb.toggled.connect(lambda v: win.settings.setValue("drive/verbose", v))
        left.lay.addWidget(self.reset_cb); left.lay.addWidget(self.verbose_cb)
        left.lay.addStretch(1)
        row.addWidget(left, 3)

        right = QGridLayout(); right.setSpacing(12)
        self.t_state, self.t_reads = StatTile("Drive"), StatTile("Reads")
        self.t_bytes, self.t_last = StatTile("Data sent"), StatTile("Last read")
        right.addWidget(self.t_state, 0, 0); right.addWidget(self.t_reads, 0, 1)
        right.addWidget(self.t_bytes, 1, 0); right.addWidget(self.t_last, 1, 1)
        ctl = Card(pad=16, spacing=10)
        ctl.lay.addWidget(section("Drive controls"))
        cr = QHBoxLayout()
        self.cover_lbl = QLabel("Cover: –")
        self.eject_btn = button("Eject", fn=self.eject_load,
                                tip="Open or close the drive cover (2 seconds each way, like ODEM)")
        self.swap_btn = button("Change disc…", fn=self.swap_menu,
                               tip="Open the cover, put another disc in and close it (two-disc games)")
        cr.addWidget(self.cover_lbl, 1); cr.addWidget(self.eject_btn); cr.addWidget(self.swap_btn)
        ctl.lay.addLayout(cr)
        er = QHBoxLayout()
        er.addWidget(QLabel("Disc errors"))
        self.err_combo = QComboBox()
        self.err_combo.addItems(["Off", "Retry: every read fails (unrecovered read error)",
                                 "Fatal: reads and seeks fail (motor stopped)"])
        self.err_combo.currentIndexChanged.connect(self._err_changed)
        er.addWidget(self.err_combo, 1)
        ctl.lay.addLayout(er)
        self.pause_cb = QCheckBox("Pause reads (the console waits for disc data)")
        self.pause_cb.toggled.connect(self._pause_changed)
        self.speed_cb = QCheckBox("Real drive speed: 3 MiB/s plus seek time")
        self.speed_cb.setChecked(win.setting("drive/real_speed", False, type=bool))
        self.speed_cb.toggled.connect(self._speed_changed)
        ctl.lay.addWidget(self.pause_cb); ctl.lay.addWidget(self.speed_cb)
        ctl.lay.addWidget(muted("For testing how a game handles the disc, like ODEM's Eject, error emulation, "
                                "Pause and transfer-rate emulation. Disc errors and pause switch off when "
                                "serving stops."))
        right.addWidget(ctl, 2, 0, 1, 2)
        right.setRowStretch(3, 1)
        row.addLayout(right, 2)
        self.lay.addLayout(row, 1)

        self.images = []            # [(label, path)]
        self.info = None
        self.filemap = None         # ([abs offsets], [(offset, size, name)])
        self.timer = QTimer(self); self.timer.setInterval(500); self.timer.timeout.connect(self._tick)
        self.scan_games()

    # -------------------------------------------------------------- images
    def scan_games(self):
        """Fill the list from the game library (plus a disc chosen with Browse… elsewhere)."""
        imgs = [(g["rel"], g["path"]) for g in self.state.library if g["kind"] != "folder"]
        seen = {os.path.realpath(p) for _l, p in imgs}
        last = self.win.setting("drive/last", "")
        if last and os.path.exists(last) and os.path.realpath(last) not in seen:
            imgs.insert(0, ("%s  (outside the games folder)" % os.path.basename(last), last))
        cur = self.path()
        self.images = imgs
        self.combo.blockSignals(True)
        self.combo.clear()
        for label, _p in imgs:
            self.combo.addItem(label)
        if not imgs:
            self.combo.addItem("No discs in the games folder: use Browse…" if not self.state.library_scanning
                               else "Looking for games…")
        want = cur if cur and any(p == cur for _l, p in imgs) else last
        idx = next((i for i, (_l, p) in enumerate(imgs) if p == want), 0)
        self.combo.setCurrentIndex(idx)
        self.combo.blockSignals(False)
        if self.path() != cur or self.info is None:
            self._picked(idx)

    library_changed = scan_games

    def select_path(self, path):
        """Show `path` in the list (adding it if it's outside the games folder)."""
        self.win.settings.setValue("drive/last", path)
        self.scan_games()
        i = next((k for k, (_l, p) in enumerate(self.images) if os.path.normcase(p) == os.path.normcase(path)), None)
        if i is not None and i != self.combo.currentIndex():
            self.combo.setCurrentIndex(i)

    def browse(self):
        p, _ = QFileDialog.getOpenFileName(self, "Choose a disc image", self.win.games_folder(), FILTER)
        if p:
            self.select_path(os.path.normpath(p))

    def path(self):
        i = self.combo.currentIndex()
        return self.images[i][1] if 0 <= i < len(self.images) else None

    def _picked(self, i):
        p = self.path()
        self.info, self.filemap = None, None
        if not p:
            self.where.setText("Put discs (.rpf, .dlf, .rvm, .iso, .gcm) in the games folder (%s), or use Browse…" % self.win.games_folder())
            self.set_info([])
            self.refresh()
            return
        self.where.setText(p)
        self.set_info([("Reading…", "")])
        background(self.win, lambda job: self._inspect(p), on_done=self._inspected, log=False,
                   on_fail=lambda e: self._inspected({"path": p, "error": e.split("\n")[0]}))

    def _inspect(self, p):
        from undevlib.discbuild import image_info, read_fst
        info = image_info(p)
        fm = None
        try:
            img = undev.open_image(p)
            pd, sh = info.get("fs_base", 0x840000), info.get("fs_shift", 2)
            if info.get("files") is not None:
                ents = read_fst(lambda o, n: img.read(pd + o, n)[0], sh)[0]
                lst = sorted((pd + off, size, "/".join(parts)) for parts, d, off, size in ents if not d)
                fm = ([e[0] for e in lst], lst)
        except Exception:
            pass
        info["_filemap"] = fm
        return info

    def _inspected(self, info):
        if info.get("path") != self.path():
            return
        self.info, self.filemap = info, info.pop("_filemap", None)
        if info.get("error"):
            self.set_info([("Problem", info["error"])])
        else:
            rows = [("Type", info.get("type")), ("Game ID", info.get("game_id")), ("Title", info.get("title")),
                    ("Size", "%s (emulated disc %#x)" % (human(info.get("bytes")), info.get("size", 0)))]
            if info.get("files") is not None:
                rows.append(("Files", info["files"]))
            if info.get("wii"):
                rows.append(("Hashing / encryption", "%s / %s" % ("on" if info.get("hashing") else "off",
                                                                 "on" if info.get("encryption") else "off")))
                rows.append(("Signed", "%s · IOS %s · title %s" % (info.get("signed") or "?", info.get("ios", "?"),
                                                                    info.get("title_id") or "?")))
            elif info.get("gamecube"):
                rows.append(("Format", "GameCube disc"))
                rows.append(("Audio streaming", "yes, buffer size %d" % info["stream_buffer"]
                             if info.get("audio_streaming") else "no"))
            for n in info.get("notes", []):
                rows.append(("Note", n))
            self.set_info(rows)
        self.refresh()

    # -------------------------------------------------------------- serving
    def serve(self):
        p = self.path()
        if not p or self.state.serving:
            return
        from undevlib.discbuild import image_info
        if image_info(p).get("retail"):
            return self.win.convert_retail(p)
        if not self.state.ready:
            self.win.alert("Disc drive", "The NDEV isn't booted yet. Boot it first (sidebar → Connect).")
            return
        self.win.settings.setValue("drive/last", p)
        self.win.mark_served(p)
        reset, verbose, speed = self.reset_cb.isChecked(), self.verbose_cb.isChecked(), self.speed_cb.isChecked()
        self.win.log("[drive] serving %s" % p)
        job = background(self.win, lambda j: controller.serve(j, p, reset, verbose, speed),
                         on_done=lambda r: self._stopped(None), on_fail=lambda e: self._stopped(e))
        self.state.serving = job
        self.serving_path = p
        self.timer.start()
        self.win.refresh_pages()

    def stop(self):
        job = self.state.serving
        if job is not None:
            job.cancel = True
            if getattr(job, "emu", None):
                job.emu.running = False

    # -------------------------------------------------------------- drive controls
    def _emu(self):
        job = self.state.serving
        return getattr(job, "emu", None) if job else None

    def eject_load(self):
        emu = self._emu()
        if emu:
            emu.eject_load()
            QTimer.singleShot(150, self._tick)

    def swap_menu(self):
        if not self._emu():
            return
        m = QMenu(self)
        cur = os.path.normcase(getattr(self, "serving_path", ""))
        for g in self.state.library:
            info = self.state.library_info.get(g["path"]) or {}
            if g["kind"] == "folder" or info.get("retail") or os.path.normcase(g["path"]) == cur:
                continue
            a = m.addAction("%s  ·  %s" % (info.get("title") or os.path.basename(g["path"]), g["rel"]))
            a.triggered.connect(lambda _=False, p=g["path"]: self.swap_to(p))
        if m.actions():
            m.addSeparator()
        m.addAction("Other file…").triggered.connect(lambda _=False: self._swap_browse())
        m.exec(self.swap_btn.mapToGlobal(self.swap_btn.rect().bottomLeft()))

    def _swap_browse(self):
        p, _ = QFileDialog.getOpenFileName(self, "Change to which disc?", self.win.games_folder(), FILTER)
        if p:
            self.swap_to(os.path.normpath(p))

    def swap_to(self, p):
        emu = self._emu()
        if not emu:
            return
        from undevlib.discbuild import image_info
        if image_info(p).get("retail"):
            return self.win.alert("Disc drive", "%s is retail-signed. Convert it to a dev disc first "
                                                "(Game library → Convert…)." % os.path.basename(p))
        try:
            img = undev.open_image(p)
        except Exception as e:
            return self.win.alert("Disc drive", "Can't open %s: %s" % (os.path.basename(p), e))
        emu.swap(img, os.path.basename(p))
        self.win.log("[drive] changing disc to %s" % p)
        self.serving_path = p
        self.win.mark_served(p)
        self.select_path(p)
        self.refresh()

    def _err_changed(self, i):
        emu = self._emu()
        if emu:
            emu.set_error_mode(undev.ERROR_MODES[i])

    def _pause_changed(self, on):
        emu = self._emu()
        if emu:
            emu.set_paused(on)

    def _speed_changed(self, on):
        self.win.settings.setValue("drive/real_speed", on)
        emu = self._emu()
        if emu:
            emu.set_real_speed(on)

    def _reset_controls(self):
        for w, fn in ((self.err_combo, lambda: self.err_combo.setCurrentIndex(0)),
                      (self.pause_cb, lambda: self.pause_cb.setChecked(False))):
            w.blockSignals(True); fn(); w.blockSignals(False)
        self.cover_lbl.setText("Cover: –")
        self.eject_btn.setText("Eject")

    def _stopped(self, error):
        self.timer.stop()
        self.state.serving = None
        self._reset_controls()
        if error:
            self.win.log("[drive] stopped: " + error)
            set_banner(self.banner, "Stopped: " + error.split("\n")[0], warn=True)
            self.win.refresh_status()
        else:
            self.win.log("[drive] stopped")
        self.win.refresh_pages()

    def _tick(self):
        job = self.state.serving
        emu = getattr(job, "emu", None) if job else None
        if not emu:
            return
        self.t_reads.set("{:,}".format(emu.reads), "0xA8 reads served")
        sp = emu.read_speed
        self.t_bytes.set(human(emu.bytes_read), "%s/s while reading" % human(sp) if sp else "since the disc was loaded")
        st = emu.cover_status()
        self.cover_lbl.setText("Cover: " + {"opening": "opening…", "closing": "closing…"}.get(st, st))
        self.eject_btn.setText("Load" if st in ("open", "opening") else "Eject")
        extra = (" · paused" if emu.paused else "") + (" · streaming audio" if getattr(emu, "playing", False) else "")
        self.t_state.set("Serving", "%s · cover %s%s" % (emu.disc_name or os.path.basename(getattr(self, "serving_path", "")),
                                                        st, extra), "ok")
        if emu.last_read:
            off, ln = emu.last_read
            name = self._file_at(off)
            self.t_last.set("%#x" % off, "%s · %s" % (name or "system area", human(ln)))

    def _file_at(self, off):
        if not self.filemap:
            return None
        starts, lst = self.filemap
        i = bisect.bisect_right(starts, off) - 1
        if i >= 0 and lst[i][0] <= off < lst[i][0] + max(lst[i][1], 1):
            return lst[i][2]
        return None

    def refresh(self):
        serving = self.state.serving is not None
        retail = bool((self.info or {}).get("retail")) and (self.info or {}).get("path") == self.path()
        self.serve_btn.setText("Convert…" if retail else "Serve")
        self.serve_btn.setEnabled(not serving and bool(self.path()) and (self.state.ready or retail) and
                                  not (self.info or {}).get("error"))
        self.stop_btn.setEnabled(serving)
        for wdg in (self.combo, self.browse_btn, self.rescan_btn):
            wdg.setEnabled(not serving)
        for wdg in (self.eject_btn, self.swap_btn, self.err_combo, self.pause_cb):
            wdg.setEnabled(serving)
        if serving:
            self.t_state.set("Serving", os.path.basename(getattr(self, "serving_path", "")), "ok")
            set_banner(self.banner, "Serving %s. Turn on or reset the console to boot it." %
                       os.path.basename(getattr(self, "serving_path", "")))
        else:
            self.t_state.set("Idle", "no disc loaded", "muted")
            if retail:
                set_banner(self.banner, "This disc is retail-signed, so the NDEV can't boot it as it is. Click "
                                        "Convert… to rebuild it as a dev disc (nothing is re-signed).", warn=True)
            elif not self.state.ready:
                set_banner(self.banner, "Boot the NDEV first (sidebar → Connect); then choose an image and click Serve.",
                           warn=self.state.phase in ("none", "failed"))
            elif not self.banner.text().startswith("Stopped"):
                set_banner(self.banner, "")
        if not serving:
            self.t_reads.set("0", "0xA8 reads served"); self.t_bytes.set("0 bytes", "since the disc was loaded")
            self.t_last.set("–", "offset and file")

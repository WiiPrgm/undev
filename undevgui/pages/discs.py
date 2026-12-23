import os
from PySide6.QtWidgets import (QTabWidget, QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QLineEdit, QSpinBox,
                               QComboBox, QCheckBox, QRadioButton, QButtonGroup, QFileDialog)
from .base import Page
from ..widgets import Card, PathRow, banner, button, muted, section, scroll, set_banner, human
from ..jobs import run_job

DISC_FILTER = "Packed or layout discs (*.rpf *.dlf);;Disc images (*.rpf *.dlf *.iso *.rvm);;All files (*)"


class MakePage(Page):
    title = "Make DLF / RPF"

    def __init__(self, win):
        super().__init__(win)
        self.tabs = QTabWidget()
        self.build = BuildTab(win, self)
        self.tabs.addTab(scroll(self.build), "Build from a game folder")
        self.tabs.addTab(scroll(UnpackTab(win, self)), "Unpack an .rpf")
        self.tabs.addTab(scroll(PackTab(win)), "Pack a .dlf into an .rpf")
        self.lay.addWidget(self.tabs, 1)

    def refresh(self):
        self.build.refresh()


def _form():
    f = QFormLayout(); f.setSpacing(10); f.setHorizontalSpacing(18)
    return f


class BuildTab(QWidget):
    def __init__(self, win, page):
        super().__init__()
        self.win, self.page = win, page
        lay = QVBoxLayout(self); lay.setContentsMargins(0, 12, 0, 0); lay.setSpacing(14)
        lay.addWidget(muted("Builds a development disc the way Nintendo's NdevMakeDlf and rdpack do: hashing and "
                            "encryption off, files laid out from the outer edge. Rebuilding Nintendo's own .rpf "
                            "files this way gives byte-identical output. Nothing is re-signed."))
        self.result = banner(""); self.result.hide()
        lay.addWidget(self.result)

        src = Card(pad=18, spacing=10)
        src.lay.addWidget(section("Game folder"))
        self.folder = PathRow("Folder with sys/ (boot.bin, bi2.bin, apploader.img, main.dol) and files/",
                              mode="dir", on_change=self.load_folder)
        src.lay.addWidget(self.folder)
        self.folder_info = muted("An unpacked .rpf (Unpack tab) or an extracted disc (Dolphin, WIT) works. "
                                 "Missing apploader.img or bi2.bin are taken from the SDK.")
        src.lay.addWidget(self.folder_info)
        lay.addWidget(src)

        row = QHBoxLayout(); row.setSpacing(14)
        idc = Card(pad=18, spacing=10)
        idc.lay.addWidget(section("Disc ID ([DiskID])"))
        f = _form()
        self.keep_id = QCheckBox("Use the ID and title in sys/boot.bin")
        self.keep_id.setChecked(True); self.keep_id.toggled.connect(self._id_toggled)
        f.addRow("", self.keep_id)
        self.gid = QLineEdit(); self.gid.setMaxLength(6); self.gid.setPlaceholderText("RABAZZ")
        self.gid.setToolTip("4-character game code + 2-character company code")
        self.dtitle = QLineEdit(); self.dtitle.setMaxLength(63)
        self.discno = QSpinBox(); self.discno.setRange(0, 255)
        self.ver = QSpinBox(); self.ver.setRange(0, 255)
        for s in (self.discno, self.ver):
            s.setButtonSymbols(QSpinBox.NoButtons)
        f.addRow("Game ID", self.gid); f.addRow("Title", self.dtitle)
        f.addRow("Disc number", self.discno); f.addRow("Version", self.ver)
        idc.lay.addLayout(f); idc.lay.addStretch(1)
        row.addWidget(idc, 1)

        lc = Card(pad=18, spacing=10)
        lc.lay.addWidget(section("Layout ([BB2], [Layout], [LbaAlign])"))
        f2 = _form()
        self.size = QComboBox(); self.size.addItems(["Single layer (FSTuserEnd 0x100000000)",
                                                    "Dual layer (FSTuserEnd 0x1DC000000)"])
        self.place = QComboBox(); self.place.addItems(["From the outer edge (Nintendo's default)",
                                                      "From the inner edge"])
        self.align = QLineEdit("*.adp *.wav *.pcm *.dat *.hvqm")
        self.align.setToolTip("Files matching these patterns start on a 32 KiB boundary (ADPCM streaming needs it)")
        self.dbg = QComboBox(); self.dbg.addItems(["Keep bi2.bin's", "0 (no debugger)", "3 (CodeWarrior on NDEV)"])
        f2.addRow("Disc size", self.size); f2.addRow("Placement", self.place)
        f2.addRow("32 KiB aligned", self.align); f2.addRow("DEBUGFLAG", self.dbg)
        lc.lay.addLayout(f2); lc.lay.addStretch(1)
        row.addWidget(lc, 1)
        lay.addLayout(row)

        sa = Card(pad=18, spacing=10)
        sa.lay.addWidget(section("System area: partition table, ticket and TMD"))
        h = QHBoxLayout()
        self.sa = QComboBox(); self.sa.currentIndexChanged.connect(self._sa_changed)
        h.addWidget(self.sa, 1); h.addWidget(button("From another file…", fn=self._sa_browse,
                                                    tip="An SDK rvl.bin, an .rpf or an .rcf"))
        sa.lay.addLayout(h)
        self.sa_info = muted("")
        sa.lay.addWidget(self.sa_info)
        sa.lay.addWidget(muted("Copied byte for byte: Nintendo's tools use the SDK's rvl.bin unchanged, with its "
                               "stock dev-signed ticket and TMD (title 00010000-0000), so nothing needs re-signing. "
                               "The game runs under the IOS this TMD names."))
        lay.addWidget(sa)

        oc = Card(pad=18, spacing=10)
        oc.lay.addWidget(section("Output"))
        rh = QHBoxLayout()
        self.as_rpf = QRadioButton(".rpf: one file, easy to copy and serve")
        self.as_dlf = QRadioButton(".dlf + .rcf + .dsf: points at the files where they are")
        self.as_rpf.setChecked(True)
        grp = QButtonGroup(self); grp.addButton(self.as_rpf); grp.addButton(self.as_dlf)
        self.as_rpf.toggled.connect(self._fmt_changed)
        rh.addWidget(self.as_rpf); rh.addWidget(self.as_dlf); rh.addStretch(1)
        oc.lay.addLayout(rh)
        self.out = PathRow("Output file", mode="save", filt="Packed disc (*.rpf);;Disc layout (*.dlf)")
        oc.lay.addWidget(self.out)
        self.absolute = QCheckBox("Absolute paths in the .dlf (for Nintendo's ODEM; undev reads either)")
        oc.lay.addWidget(self.absolute)
        bh = QHBoxLayout()
        self.go = button("Build", "Primary", self.do_build)
        self.serve_it = button("Serve it", fn=self._serve_it); self.serve_it.hide()
        bh.addWidget(self.go); bh.addWidget(self.serve_it); bh.addStretch(1)
        oc.lay.addLayout(bh)
        lay.addWidget(oc)
        lay.addStretch(1)
        self._fmt_changed(); self._id_toggled(True)
        self.sources = []            # [(label, path or None, kind)]
        self.extra_sa = None
        self.loaded_defaults = False

    # ---------------------------------------------------------------- state
    def refresh(self):
        info = self.win.state.info
        if info and not self.loaded_defaults:
            self.loaded_defaults = True
            from undevlib.ndevinfo import default_ddf
            d = default_ddf(info)
            if d:
                pats = [p for _pr, p, a in d["lba_align"] if a == 0x8000]
                if pats:
                    self.align.setText(" ".join(pats))
                self.size.setCurrentIndex(1 if d["user_end"] > 0x100000000 else 0)
                self.place.setCurrentIndex(0 if not d["layout"] or d["layout"][0][2] > 0 else 1)
                if not self.gid.text():
                    self.gid.setText((d["game_name"] + d["company"])[:6]); self.dtitle.setText(d["title"])
        self._fill_sources()

    def _fill_sources(self):
        cur = self.sa.currentText()
        srcs = []
        folder = self.folder.text()
        if folder:
            for p in (os.path.join(folder, "disc", "rvl.bin"),):
                if os.path.exists(p):
                    srcs.append(("This game folder: disc/rvl.bin", p))
        info = self.win.state.info or {}
        for s in info.get("sdks", []):
            r = s.get("rvl_bin")
            if r:
                srcs.append(("SDK %s rvl.bin · %s · IOS %s" % (s.get("version") or s["name"], r.get("signed"), r.get("ios")),
                             r["path"]))
        if self.extra_sa:
            srcs.append((os.path.basename(self.extra_sa), self.extra_sa))
        self.sources = srcs
        self.sa.blockSignals(True); self.sa.clear()
        for label, _p in srcs:
            self.sa.addItem(label)
        if not srcs:
            self.sa.addItem("None found: choose an SDK rvl.bin or an existing .rpf")
        i = self.sa.findText(cur)
        self.sa.setCurrentIndex(i if i >= 0 else 0)
        self.sa.blockSignals(False)
        self._sa_changed()

    def _sa_path(self):
        i = self.sa.currentIndex()
        return self.sources[i][1] if 0 <= i < len(self.sources) else None

    def _sa_changed(self, *_):
        p = self._sa_path()
        if not p:
            self.sa_info.setText("")
            return
        try:
            from undevlib.discbuild import system_area_from
            from undevlib.ndevinfo import system_area_info
            s = system_area_info(system_area_from(p))
            self.sa_info.setText("Ticket %s · TMD title %s · IOS %s · %s" % (
                s.get("ticket_issuer"), s.get("title_id"), s.get("ios"), s.get("signed")))
        except Exception as e:
            self.sa_info.setText("Can't use this file: %s" % e)

    def _sa_browse(self):
        p, _ = QFileDialog.getOpenFileName(self, "System area source", "", "rvl.bin, .rpf or .rcf (*.bin *.rpf *.rcf);;All files (*)")
        if p:
            self.extra_sa = os.path.normpath(p)
            self._fill_sources()
            self.sa.setCurrentIndex(self.sa.count() - 1)

    def _id_toggled(self, keep):
        for w in (self.gid, self.dtitle, self.discno, self.ver):
            w.setEnabled(not keep)

    def _fmt_changed(self, *_):
        rpf = self.as_rpf.isChecked()
        self.absolute.setEnabled(not rpf)
        t = self.out.text()
        if t:
            self.out.set(os.path.splitext(t)[0] + (".rpf" if rpf else ".dlf"))

    def load_folder(self, folder):
        from undevlib import discbuild as db
        try:
            src = db.load_game_folder(folder)
        except Exception as e:
            self.folder_info.setText("Can't use this folder: %s" % e)
            return
        have = ["%s %s" % (n, "✓" if v else "missing") for n, v in (
            ("boot.bin", src.boot), ("bi2.bin", src.bi2), ("apploader.img", src.apploader), ("main.dol", src.dol))]
        ents = db.scan_dvdroot(src.dvdroot)
        files = [e for e in ents if not e[1]]
        self.folder_info.setText("sys/: %s\nfiles/: %d files, %s%s" % (
            " · ".join(have), len(files), human(sum(e[2] for e in files)),
            "\ndisc/rvl.bin: ✓ (the folder's own system area)" if src.system_area else ""))
        if src.boot:
            self.gid.setText(src.boot[0:6].decode("latin-1")); self.dtitle.setText(
                db._dec(src.boot[0x20:0x60].split(b"\0")[0]))
            self.discno.setValue(src.boot[6]); self.ver.setValue(src.boot[7])
        if not self.out.text():
            name = os.path.basename(os.path.normpath(folder)) or "disc"
            self.out.set(os.path.join(os.path.dirname(os.path.normpath(folder)), name + (".rpf" if self.as_rpf.isChecked() else ".dlf")))
        self._fill_sources()

    # ---------------------------------------------------------------- build
    def _settings(self):
        from undevlib import discbuild as db
        st = db.BuildSettings(keep_boot_id=self.keep_id.isChecked())
        g = (self.gid.text() + "      ")[:6]
        st.game_name, st.company = g[:4], g[4:6]
        st.title, st.disc_number, st.game_version = self.dtitle.text(), self.discno.value(), self.ver.value()
        st.user_end = 0x1DC000000 if self.size.currentIndex() else 0x100000000
        st.outer = self.place.currentIndex() == 0
        st.lba_align = [(1, p, 0x8000) for p in self.align.text().split() if p]
        st.debug_flag = {0: None, 1: 0, 2: 3}[self.dbg.currentIndex()]
        return st

    def do_build(self):
        folder, out, sap = self.folder.text(), self.out.text(), self._sa_path()
        if not folder or not out:
            self.win.alert("Build", "Choose a game folder and an output file.")
            return
        if not sap:
            self.win.alert("Build", "Choose where the system area comes from (an SDK rvl.bin or an existing .rpf).")
            return
        st, as_dlf, absolute = self._settings(), out.lower().endswith(".dlf") or self.as_dlf.isChecked(), self.absolute.isChecked()
        if as_dlf and not out.lower().endswith(".dlf"):
            out = os.path.splitext(out)[0] + ".dlf"
        sdk = next((s for s in (self.win.state.info or {}).get("sdks", [])), None)

        def work(job):
            from undevlib import discbuild as db
            src = db.load_game_folder(folder, system_area=db.system_area_from(sap))
            for attr, key in (("apploader", "apploader"), ("bi2", "bi2")):
                if getattr(src, attr) is None and sdk and sdk.get(key):
                    setattr(src, attr, open(sdk[key]["path"], "rb").read())
                    job.log("[build] %s: using the SDK's (%s)" % (attr, sdk[key]["path"]))
            lay = db.make_layout(src, st)
            for w in lay.warnings:
                job.log("[build] warning: " + w)
            job.log("[build] " + lay.summary())
            if as_dlf:
                files = db.write_dlf(lay, out, absolute=absolute)
                return out, lay, files
            db.write_rpf(lay, out, progress=lambda d, t: job.progress.emit(d, t, "Writing"),
                         cancel=lambda: job.cancel)
            return out, lay, [out]

        def done(res):
            path, lay, files = res
            self.built = path
            set_banner(self.result, "Built %s: %s" % (os.path.basename(path), lay.summary()))
            self.serve_it.show()
            self.win.log("[build] wrote " + ", ".join(files))
        run_job(self.win, "Building %s" % os.path.basename(out), work, done)

    def _serve_it(self):
        self.win.settings.setValue("drive/last", self.built)
        self.win.goto("Disc drive")
        drive = self.win.pages[self.win.page_labels.index("Disc drive")]
        drive.scan_games()


class UnpackTab(QWidget):
    def __init__(self, win, page):
        super().__init__()
        self.win, self.page = win, page
        lay = QVBoxLayout(self); lay.setContentsMargins(0, 12, 0, 0); lay.setSpacing(14)
        c = Card(pad=18, spacing=10)
        c.lay.addWidget(section("Unpack into a game folder"))
        c.lay.addWidget(muted("Like Nintendo's rdpack -u, but the result is also easy to edit: sys/ (boot.bin, bi2.bin, "
                              "apploader.img, main.dol), files/, disc/rvl.bin (the system area) and a .dlf that serves "
                              "the folder as it is. Change files or main.dol, then rebuild on the first tab."))
        f = _form()
        self.src = PathRow(".rpf, .dlf or an unencrypted image", filt=DISC_FILTER, on_change=self._src)
        self.dst = PathRow("Output folder", mode="dir")
        f.addRow("Disc", self.src); f.addRow("Folder", self.dst)
        c.lay.addLayout(f)
        bh = QHBoxLayout()
        bh.addWidget(button("Unpack", "Primary", self.go))
        self.to_build = button("Open on the Build tab", fn=self._to_build); self.to_build.hide()
        bh.addWidget(self.to_build); bh.addStretch(1)
        c.lay.addLayout(bh)
        self.result = muted("")
        c.lay.addWidget(self.result)
        lay.addWidget(c)
        lay.addStretch(1)

    def _src(self, p):
        if p and not self.dst.text():
            self.dst.set(os.path.splitext(p)[0])

    def go(self):
        src, dst = self.src.text(), self.dst.text()
        if not src or not dst:
            self.win.alert("Unpack", "Choose a disc and an output folder.")
            return
        if os.path.exists(dst) and os.listdir(dst):
            self.win.alert("Unpack", "The output folder isn't empty. Choose a new folder.")
            return

        def work(job):
            import undev
            from undevlib import discbuild as db
            img = undev.open_image(src)
            info = db.image_info(src)
            if info.get("encryption") and type(img).__name__ not in ("RpfImage", "DlfImage"):
                raise db.BuildError("this image is encrypted; only .rpf, .dlf or unencrypted images can be unpacked")
            name = os.path.splitext(os.path.basename(src))[0]
            return db.unpack(img, dst, name=name, progress=lambda d, t: job.progress.emit(d, t, "Unpacking"),
                             cancel=lambda: job.cancel)

        def done(lay):
            self.result.setText("Unpacked to %s\n%s" % (dst, lay.summary()))
            self.to_build.show()
            self.win.log("[unpack] %s -> %s" % (src, dst))
        run_job(self.win, "Unpacking %s" % os.path.basename(src), work, done)

    def _to_build(self):
        b = self.page.build
        b.folder.set(self.dst.text()); b.load_folder(self.dst.text())
        self.page.tabs.setCurrentIndex(0)


class PackTab(QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        lay = QVBoxLayout(self); lay.setContentsMargins(0, 12, 0, 0); lay.setSpacing(14)
        c = Card(pad=18, spacing=10)
        c.lay.addWidget(section("Pack a .dlf into one .rpf"))
        c.lay.addWidget(muted("Like Nintendo's rdpack -d: the .dlf's .rcf, .dsf and every file it lists go into one "
                              "file. Packing an unpacked .rpf's .dlf gives back the original byte for byte."))
        f = _form()
        self.src = PathRow("Disc layout file (.dlf)", filt="Disc layout (*.dlf)", on_change=self._src)
        self.dst = PathRow("Output .rpf", mode="save", filt="Packed disc (*.rpf)")
        f.addRow(".dlf", self.src); f.addRow(".rpf", self.dst)
        c.lay.addLayout(f)
        bh = QHBoxLayout(); bh.addWidget(button("Pack", "Primary", self.go)); bh.addStretch(1)
        c.lay.addLayout(bh)
        self.result = muted("")
        c.lay.addWidget(self.result)
        lay.addWidget(c)
        lay.addStretch(1)

    def _src(self, p):
        if p and not self.dst.text():
            self.dst.set(os.path.splitext(p)[0] + ".rpf")

    def go(self):
        src, dst = self.src.text(), self.dst.text()
        if not src or not dst:
            self.win.alert("Pack", "Choose a .dlf and an output file.")
            return

        def work(job):
            from undevlib import discbuild as db
            lay = db.layout_from_dlf(src)
            db.write_rpf(lay, dst, progress=lambda d, t: job.progress.emit(d, t, "Packing"), cancel=lambda: job.cancel)
            return lay

        def done(lay):
            self.result.setText("Wrote %s\n%s" % (dst, lay.summary()))
            self.win.log("[pack] %s -> %s" % (src, dst))
        run_job(self.win, "Packing %s" % os.path.basename(src), work, done)

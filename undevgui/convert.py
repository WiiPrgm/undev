"""The prompt shown for a retail disc: rebuild it as a dev disc (.rpf, or a folder + .dlf)."""
import os, shutil
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QMessageBox,
                               QRadioButton, QVBoxLayout, QButtonGroup)
from .widgets import PathRow, button, muted, section, human
from .jobs import run_job
import undev


class ConvertDialog(QDialog):
    def __init__(self, win, path):
        super().__init__(win)
        self.win, self.path = win, path
        self.disc = self.area = None
        self.setWindowTitle("Retail disc")
        self.setMinimumWidth(600)
        lay = QVBoxLayout(self); lay.setContentsMargins(24, 22, 24, 20); lay.setSpacing(12)
        self.head = section("")
        self.head.setWordWrap(True)
        lay.addWidget(self.head)
        self.body = muted("")
        self.body.setTextFormat(Qt.RichText)
        lay.addWidget(self.body)
        self.problem_box = QFrame(); self.problem_box.setObjectName("WarnBox")
        pl = QVBoxLayout(self.problem_box); pl.setContentsMargins(14, 10, 14, 10)
        self.problem = QLabel(""); self.problem.setWordWrap(True)
        self.problem.setTextInteractionFlags(Qt.TextSelectableByMouse)
        pl.addWidget(self.problem)
        self.problem_box.hide()
        lay.addWidget(self.problem_box)

        self.opt_rpf = QRadioButton("Convert to .rpf")
        self.d_rpf = muted("")
        self.opt_dlf = QRadioButton("Extract the files and build a .dlf")
        self.d_dlf = muted("")
        grp = QButtonGroup(self); grp.addButton(self.opt_rpf); grp.addButton(self.opt_dlf)
        for w in (self.opt_rpf, self.d_rpf, self.opt_dlf, self.d_dlf):
            lay.addWidget(w)
        for d in (self.d_rpf, self.d_dlf):
            d.setContentsMargins(26, 0, 0, 4)
        lay.addWidget(muted("Save as"))
        self.out = PathRow("", mode="save", filt="Packed dev disc (*.rpf)")
        lay.addWidget(self.out)
        self.facts = muted("")
        self.facts.setTextFormat(Qt.RichText)
        lay.addWidget(self.facts)
        self.serve_after = QCheckBox("Serve it when it's done")
        self.serve_after.setChecked(win.setting("retail/serve_after", True, type=bool))
        lay.addWidget(self.serve_after)

        row = QHBoxLayout()
        self.key_btn = button("Choose key file…", fn=self.choose_key,
                              tip="keys.bin from a BootMii NAND backup, otp.bin or a 16-byte common-key.bin")
        row.addWidget(self.key_btn)
        row.addStretch(1)
        row.addWidget(button("Cancel", fn=self.reject))
        self.go_btn = button("Convert", "Primary", self.go)
        row.addWidget(self.go_btn)
        lay.addLayout(row)

        self.opt_dlf.setChecked(win.setting("retail/kind", "rpf") == "dlf")
        self.opt_rpf.setChecked(not self.opt_dlf.isChecked())
        self.opt_rpf.toggled.connect(lambda _v: self.kind_changed())
        self.load()

    def showEvent(self, e):
        super().showEvent(e)
        self.fit()

    def fit(self):
        """Height for the wrapped text (Qt doesn't grow a dialog for word-wrapped labels by itself)."""
        w = max(self.width(), self.minimumWidth())
        h = self.layout().totalHeightForWidth(w)
        self.setMinimumHeight(h)
        self.resize(w, h)

    # ----------------------------------------------------------------- reading
    def load(self):
        from undevlib import retail
        name = os.path.basename(self.path)
        self.show_problem("")
        self.need = 0
        try:
            self.disc = d = retail.RetailDisc(self.path)
        except Exception as e:
            self.head.setText("Can't read %s" % name)
            self.body.setText(str(e))
            return self.enable(False)
        title = d.title or d.game_id
        self.head.setText("%s is a retail disc" % title)
        self.body.setText(
            "<b>%s</b> (%s) is signed for retail Wii consoles, so the NDEV can't boot it as it is. undev can "
            "rebuild it as a dev disc: the game's files on the dev-signed system area from your SDK, the way "
            "Nintendo's own tools build discs. Nothing is re-signed, and %s isn't changed."
            % (_esc(title), _esc(d.game_id), _esc(name)) if d.retail else
            "<b>%s</b> (%s) isn't retail-signed (%s), so it may serve as it is. You can still rebuild it "
            "on your SDK's system area." % (_esc(title), _esc(d.game_id), _esc(d.signed)))
        areas = undev.sdk_system_areas(self.win.search_dirs())
        self.area = retail.pick_system_area(d.ios, areas)
        facts = []
        if not self.area:
            self.show_problem("No Revolution SDK found next to undev (or in the NDEV folder set in Settings), "
                              "so there's no dev system area (rvl.bin) to put the game on.")
            return self.enable(False, keep_key=True)
        sa_ios = self.area[2]
        line = "System area: %s (dev-signed, boots IOS %s)" % (_esc(self.area[1]), sa_ios)
        if sa_ios != d.ios:
            line += ("<br>The game was made for IOS %d. Most games still run on IOS %s; if this one doesn't, an "
                     "SDK whose rvl.bin boots IOS %d would match." % (d.ios, sa_ios, d.ios))
        facts.append(line)
        try:
            key = d.unlock(retail.key_files(self.win.retail_key_dirs(self.path),
                                            self.win.setting("retail/key_file", "")))
            s = d.summary()
        except Exception as e:
            msg = str(e)
            if msg.startswith("No key file found"):
                msg = ("No key file found. undev reads the Wii common key from your own files and doesn't include "
                       "it: click Choose key file… and pick keys.bin from a BootMii NAND backup (or otp.bin, or a "
                       "16-byte common-key.bin), or put it in undev's folder or the games folder.\n\nOr extract the "
                       "disc with Dolphin (right-click the game → Properties → Filesystem → right-click the disc → "
                       "Extract Entire Disc) into the games folder; it then shows up in the library, ready to build.")
            self.show_problem(msg)
            self.facts.setText("<br>".join(facts))
            return self.enable(False, keep_key=True)
        if key:
            facts.append("Key: %s" % _esc(key))
        self.need = s["bytes"]
        self.d_rpf.setText("One file to serve, about %s. Written straight from %s; nothing else on disk."
                           % (human(self.need), _esc(name)))
        self.d_dlf.setText("A game folder (sys/, files/) you can change or add to, plus a .dlf that serves it. "
                           "About %s." % human(self.need))
        self.facts_base = facts
        self.rpf_out, self.dlf_out = retail.default_outputs(self.path)
        self.kind_changed()
        self.enable(True)

    def show_problem(self, text):
        self.problem.setText(text)
        self.problem_box.setVisible(bool(text))

    def kind_changed(self):
        if not self.disc or self.disc.title_key is None:
            return
        rpf = self.opt_rpf.isChecked()
        self.out.mode = "save" if rpf else "dir"
        self.out.set(self.rpf_out if rpf else self.dlf_out)
        self.update_facts()

    def update_facts(self):
        from undevlib import retail
        facts = list(getattr(self, "facts_base", []))
        out = self.out.text()
        folder = os.path.dirname(out) if self.opt_rpf.isChecked() else (os.path.dirname(out.rstrip("\\/")) or out)
        free = retail.free_space(folder) if os.path.isdir(folder) else None
        if free is not None and free < self.need:
            facts.append("<span style='color:#F2C46D'>Only %s free there; this needs about %s.</span>"
                         % (human(free), human(self.need)))
        self.facts.setText("<br>".join(facts))

    def enable(self, ok, keep_key=False):
        for w in (self.opt_rpf, self.opt_dlf, self.d_rpf, self.d_dlf, self.out, self.serve_after, self.go_btn):
            w.setEnabled(ok)
        self.key_btn.setVisible(not ok and keep_key or bool(self.win.setting("retail/key_file", "")))
        if not ok:
            self.d_rpf.setText("One file to serve.")
            self.d_dlf.setText("A game folder you can change, plus a .dlf that serves it.")

    def choose_key(self):
        start = self.win.setting("retail/key_file", "") or self.win.games_folder()
        p, _ = QFileDialog.getOpenFileName(self, "Wii common key", start,
                                           "Key files (keys.bin otp.bin *key*.bin);;All files (*)")
        if p:
            self.win.settings.setValue("retail/key_file", os.path.normpath(p))
            self.win.log("[settings] retail/key_file = %s" % os.path.normpath(p))
            self.load()
            self.fit()

    # ----------------------------------------------------------------- converting
    def go(self):
        from undevlib import discbuild as db, retail
        rpf = self.opt_rpf.isChecked()
        out = os.path.normpath(self.out.text()) if self.out.text() else ""
        if not out:
            return
        if rpf:
            if not out.lower().endswith(".rpf"):
                out += ".rpf"
            if os.path.abspath(out) == os.path.abspath(self.path):
                return self.win.alert("Retail disc", "That would replace the disc image itself.")
            if os.path.exists(out) and QMessageBox.question(
                    self, "Retail disc", "%s already exists. Replace it?" % os.path.basename(out)) != QMessageBox.Yes:
                return
        elif os.path.isdir(out) and os.listdir(out):
            return self.win.alert("Retail disc", "Choose a new or empty folder for the game's files.")
        self.win.settings.setValue("retail/kind", "rpf" if rpf else "dlf")
        self.win.settings.setValue("retail/serve_after", self.serve_after.isChecked())
        disc, serve_after = self.disc, self.serve_after.isChecked()
        try:
            sa = db.system_area_from(self.area[0])
        except Exception as e:
            return self.win.alert("Retail disc", str(e))
        made_folder = not os.path.exists(out)
        self.accept()
        title = disc.title or disc.game_id
        win = self.win

        def work(job):
            def prog(done, total):
                job.progress.emit(done, total, "Writing" if rpf else "Extracting")
            cancel = lambda: job.cancel
            job.log("[convert] %s -> %s (system area %s)" % (self.path, out, self.area[1]))
            try:
                if rpf:
                    lay = retail.to_rpf(disc, out, sa, progress=prog, cancel=cancel)
                    return out, lay
                lay, dlf = retail.to_folder(disc, out, sa, progress=prog, cancel=cancel)
                return dlf, lay
            except BaseException:
                if rpf and os.path.exists(out + ".part"):
                    os.remove(out + ".part")
                elif not rpf and made_folder and os.path.isdir(out):
                    shutil.rmtree(out, ignore_errors=True)
                raise

        def done(result):
            made, lay = result
            win.log("[convert] wrote %s: %s" % (made, lay.summary()))
            for w in lay.warnings:
                win.log("[convert] note: " + w)
            win.rescan_library()
            if serve_after:
                win.serve_game(made)
            else:
                win.statusBar().showMessage("Converted %s: %s" % (title, made), 10000)
        run_job(win, "Converting %s" % title, work, on_done=done)


def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

"""undev's simple window: only what Nintendo's ODEM offers, and no game library.

Pick a disc with Open… (or from the recent list), Load it, and use the same controls
ODEM has: Eject, Pause, Reset, Console reset, Retry / Fatal error emulation,
Transfer-rate emulation, and a log you can clear or save. Nothing scans for games.

Run with:  python undev.py simple      (or double-click undev-simple.pyw)
Options:   --no-connect   don't boot the NDEV on start
           --no-elevate   Windows: don't ask for administrator rights on start
"""
import os, sys, time
from PySide6.QtCore import Qt, QTimer, QSettings
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
                               QLabel, QPushButton, QComboBox, QCheckBox, QPlainTextEdit, QFileDialog,
                               QMessageBox, QFrame)
import undev
from .theme import QSS, OK, WARN, MUTED, DANGER
from .jobs import background
from . import controller

FILTER = "Disc images (*.rpf *.dlf *.rvm *.gcm *.iso *.wbfs);;All files (*)"
MAX_RECENT = 10
BOOT_RETRY_S = 30
# ODEM's panel words for the cover
STATUS = {"closed": ("READY", OK), "open": ("EJECT", WARN), "closing": ("LOADING", WARN),
          "opening": ("REMOVING", WARN)}


def card():
    f = QFrame(); f.setObjectName("Card")
    v = QVBoxLayout(f); v.setContentsMargins(16, 14, 16, 14); v.setSpacing(10)
    return f, v


class SimpleWindow(QMainWindow):
    def __init__(self, args=()):
        super().__init__()
        self.args = list(args)
        self.settings = QSettings(QSettings.IniFormat, QSettings.UserScope, "undev", "undev")
        self.setWindowTitle("undev")
        self.resize(780, 700)
        self.ready = False
        self.phase = "idle"
        self.job = None                  # the serving Job
        self.serving_path = None
        self._t0 = 0.0

        root = QWidget(); root.setObjectName("Content"); self.setCentralWidget(root)
        v = QVBoxLayout(root); v.setContentsMargins(18, 16, 18, 14); v.setSpacing(12)

        # NDEV ---------------------------------------------------------------
        top = QHBoxLayout(); top.setSpacing(10)
        self.ndev_lbl = QLabel("NDEV: not connected"); self.ndev_lbl.setWordWrap(True)
        self.folder_btn = QPushButton("NDEV folder…")
        self.folder_btn.setToolTip("Where Nintendo's NDEV folder (e.g. NDEV-20100303) is: undev loads the "
                                   "USB chip programs and FPGAs from it.")
        self.folder_btn.clicked.connect(self.choose_ndev_folder); self.folder_btn.hide()
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setToolTip("Find the NDEV and boot it (loads the USB chip programs and FPGAs).")
        self.connect_btn.clicked.connect(self.connect_clicked)
        top.addWidget(self.ndev_lbl, 1); top.addWidget(self.folder_btn); top.addWidget(self.connect_btn)
        v.addLayout(top)

        # Disc ---------------------------------------------------------------
        c, cv = card()
        row = QHBoxLayout(); row.setSpacing(8)
        self.disc = QComboBox(); self.disc.setMinimumWidth(300)
        self.disc.setToolTip("Recently opened discs")
        self.disc.activated.connect(self._picked)
        self.open_btn = QPushButton("Open…"); self.open_btn.clicked.connect(self.open_disc)
        self.open_btn.setToolTip("Choose a disc: .rpf, .dlf, .rvm, .gcm, .iso or .wbfs")
        row.addWidget(self.disc, 1); row.addWidget(self.open_btn)
        cv.addLayout(row)

        row = QHBoxLayout(); row.setSpacing(12)
        self.status = QLabel("STOPPED")
        self.status.setStyleSheet("font-size: 26px; font-weight: 700; color: %s;" % MUTED)
        self.status_sub = QLabel(""); self.status_sub.setObjectName("Muted"); self.status_sub.setWordWrap(True)
        sv = QVBoxLayout(); sv.setSpacing(2); sv.addWidget(self.status); sv.addWidget(self.status_sub)
        self.load_btn = QPushButton("Load"); self.load_btn.setObjectName("Primary")
        self.load_btn.setMinimumWidth(130); self.load_btn.setMinimumHeight(44)
        self.load_btn.clicked.connect(self.load_or_stop)
        row.addLayout(sv, 1); row.addWidget(self.load_btn, 0, Qt.AlignTop)
        cv.addLayout(row)
        v.addWidget(c)

        # Controls (ODEM's Setting and Option menus) ---------------------------
        c, cv = card()
        g = QGridLayout(); g.setHorizontalSpacing(8); g.setVerticalSpacing(8)
        self.eject_btn = QPushButton("Eject"); self.eject_btn.clicked.connect(self.eject_load)
        self.eject_btn.setToolTip("Open or close the disc cover (2 seconds, like ODEM)")
        self.pause_btn = QPushButton("Pause"); self.pause_btn.setCheckable(True)
        self.pause_btn.setToolTip("Hold the console's disc reads until you click it again")
        self.pause_btn.toggled.connect(self._pause)
        self.pause_btn.setStyleSheet("QPushButton:checked { background: #3A2F17; color: %s; border-color: #5C4A22; }"
                                     % WARN)
        self.reset_btn = QPushButton("Reset"); self.reset_btn.clicked.connect(lambda: self.reset(False))
        self.reset_btn.setToolTip("Hardware reset of the console (ODEM's Reset)")
        self.creset_btn = QPushButton("Console reset"); self.creset_btn.clicked.connect(lambda: self.reset(True))
        self.creset_btn.setToolTip("ODEM's Console reset")
        for i, b in enumerate((self.eject_btn, self.pause_btn, self.reset_btn, self.creset_btn)):
            g.addWidget(b, 0, i)
        cv.addLayout(g)
        opts = QHBoxLayout(); opts.setSpacing(18)
        self.retry_cb = QCheckBox("Retry error emulation")
        self.retry_cb.setToolTip("Every read fails with 'unrecovered read error' (the kind a game retries)")
        self.fatal_cb = QCheckBox("Fatal error emulation")
        self.fatal_cb.setToolTip("Reads and seeks fail with 'motor stopped' (the 'can't read the disc' error)")
        self.speed_cb = QCheckBox("Transfer-rate emulation")
        self.speed_cb.setToolTip("Reads take as long as on a real drive: 3 MiB/s plus seek time")
        self.speed_cb.setChecked(self.settings.value("drive/real_speed", False, type=bool))
        self.retry_cb.toggled.connect(lambda on: self._errors("retry", on))
        self.fatal_cb.toggled.connect(lambda on: self._errors("fatal", on))
        self.speed_cb.toggled.connect(self._speed)
        for w in (self.retry_cb, self.fatal_cb, self.speed_cb):
            opts.addWidget(w)
        opts.addStretch(1)
        cv.addLayout(opts)
        v.addWidget(c)

        # Log ------------------------------------------------------------------
        head = QHBoxLayout()
        t = QLabel("Log"); t.setObjectName("SectionTitle")
        clear = QPushButton("Clear"); save = QPushButton("Save…")
        head.addWidget(t); head.addStretch(1); head.addWidget(clear); head.addWidget(save)
        v.addLayout(head)
        self.logw = QPlainTextEdit(); self.logw.setObjectName("Log"); self.logw.setReadOnly(True)
        self.logw.setMaximumBlockCount(5000)
        clear.clicked.connect(self.logw.clear); save.clicked.connect(self.save_log)
        v.addWidget(self.logw, 1)

        self.timer = QTimer(self); self.timer.setInterval(250); self.timer.timeout.connect(self.tick)
        undev.RVM_TABLE_DIRS[:] = self.search_dirs()
        self.fill_recent()
        self.log("undev %s (simple window)" % undev.UNDEV_VERSION)
        self.refresh()

    # ------------------------------------------------------------------ settings
    def search_dirs(self):
        d = self.settings.value("paths/ndev", "", type=str)
        return [d] if d else undev.search_dirs()

    def recent(self):
        r = self.settings.value("simple/recent", [], type=list) or []
        return [p for p in r if isinstance(p, str)]

    def fill_recent(self, select=None):
        r = [p for p in self.recent() if os.path.exists(p)]
        self.disc.blockSignals(True)
        self.disc.clear()
        for p in r:
            self.disc.addItem(os.path.basename(p), p)
            self.disc.setItemData(self.disc.count() - 1, p, Qt.ToolTipRole)
        if not r:
            self.disc.addItem("No disc chosen: click Open…", None)
        self.disc.setCurrentIndex(max(0, r.index(select)) if select in r else 0)
        self.disc.blockSignals(False)

    def remember(self, p):
        r = [p] + [x for x in self.recent() if os.path.normcase(x) != os.path.normcase(p)]
        self.settings.setValue("simple/recent", r[:MAX_RECENT])
        self.fill_recent(select=p)

    def path(self):
        return self.disc.currentData()

    # ------------------------------------------------------------------ disc
    def open_disc(self):
        start = os.path.dirname(self.path() or "") or self.settings.value("simple/dir", "", type=str)
        p, _ = QFileDialog.getOpenFileName(self, "Open disc", start, FILTER)
        if p:
            p = os.path.normpath(p)
            self.settings.setValue("simple/dir", os.path.dirname(p))
            self.choose(p)

    def _picked(self, _i):
        p = self.path()
        if p and self.job and os.path.normcase(p) != os.path.normcase(self.serving_path or ""):
            self.choose(p)

    def check_disc(self, p):
        """None if the disc can be served, else why not."""
        from undevlib.discbuild import image_info
        from .app import ask_rvm_password
        info = image_info(p)
        while info.get("locked") in ("password", "wrong") and ask_rvm_password(self, p, info["locked"]):
            info = image_info(p)
        if info.get("error"):
            return "Can't read %s: %s" % (os.path.basename(p), info["error"])
        if not (info.get("wii") or info.get("gamecube")):
            return "%s doesn't look like a Wii or GameCube disc (no disc header)." % os.path.basename(p)
        if info.get("retail"):
            return ("%s is a retail disc, so the NDEV can't boot it. Convert it to a dev disc first: "
                    "in undev's full window (Game library → Convert…) or with 'python undev.py convert'."
                    % os.path.basename(p))
        return None

    def choose(self, p):
        why = self.check_disc(p)
        if why:
            QMessageBox.warning(self, "Open disc", why)
            self.fill_recent(select=self.serving_path)
            return
        self.remember(p)
        if self.job and getattr(self.job, "emu", None):
            # a disc is loaded: change it like a real disc (eject, swap, close the cover)
            try:
                img = undev.open_image(p)
            except Exception as e:
                return QMessageBox.warning(self, "Open disc", "Can't open %s: %s" % (os.path.basename(p), e))
            self.job.emu.swap(img, os.path.basename(p))
            self.serving_path = p
            self.log("[drive] changing disc to %s" % p)
        elif self.ready:
            self.load()
        self.refresh()

    def load_or_stop(self):
        if self.job:
            self.stop()
        else:
            self.load()

    def load(self):
        p = self.path()
        if not p or self.job:
            return
        if not self.ready:
            QMessageBox.information(self, "Load", "The NDEV isn't booted yet. Turn it on and click Connect.")
            return
        why = self.check_disc(p)
        if why:
            return QMessageBox.warning(self, "Load", why)
        speed = self.speed_cb.isChecked()
        self.log("[drive] loading %s" % p)
        job = background(self, lambda j: controller.serve(j, p, False, False, speed),
                         on_done=lambda r: self._stopped(None), on_fail=lambda e: self._stopped(e))
        self.job, self.serving_path = job, p
        self.timer.start()
        QTimer.singleShot(300, self._apply_options)
        self.refresh()

    def _apply_options(self):
        emu = self.emu()
        if not emu:
            if self.job:
                QTimer.singleShot(200, self._apply_options)
            return
        emu.set_paused(self.pause_btn.isChecked())
        emu.set_error_mode("retry" if self.retry_cb.isChecked() else "fatal" if self.fatal_cb.isChecked() else None)

    def stop(self):
        if self.job:
            self.job.cancel = True
            if getattr(self.job, "emu", None):
                self.job.emu.running = False

    def _stopped(self, error):
        self.timer.stop()
        self.job = None
        if error:
            self.log("[drive] stopped: " + error)
            self.refresh_status()
        else:
            self.log("[drive] stopped")
        self.refresh()

    def emu(self):
        return getattr(self.job, "emu", None) if self.job else None

    # ------------------------------------------------------------------ controls
    def eject_load(self):
        emu = self.emu()
        if emu:
            emu.eject_load()
            QTimer.singleShot(150, self.tick)

    def _pause(self, on):
        emu = self.emu()
        if emu:
            emu.set_paused(on)
        self.tick()

    def _errors(self, mode, on):
        other = self.fatal_cb if mode == "retry" else self.retry_cb
        if on and other.isChecked():
            other.blockSignals(True); other.setChecked(False); other.blockSignals(False)
        emu = self.emu()
        if emu:
            emu.set_error_mode(mode if on else None)

    def _speed(self, on):
        self.settings.setValue("drive/real_speed", on)
        emu = self.emu()
        if emu:
            emu.set_real_speed(on)

    def reset(self, console):
        background(self, lambda job: controller.reset_console(job.log, console),
                   on_fail=lambda e: self.log("[reset] failed: " + e.split("\n")[0]))

    # ------------------------------------------------------------------ display
    def tick(self):
        emu = self.emu()
        if not emu:
            return
        word, color = STATUS.get(emu.cover_status(), ("READY", OK))
        if emu.paused and word == "READY":
            word, color = "PAUSE", WARN
        self.status.setText(word)
        self.status.setStyleSheet("font-size: 26px; font-weight: 700; color: %s;" % color)
        bits = [emu.disc_name or os.path.basename(self.serving_path or "")]
        if emu.error_mode:
            bits.append("%s errors on" % emu.error_mode)
        if getattr(emu, "playing", False):
            bits.append("streaming audio")
        bits.append("{:,} read{}".format(emu.reads, "" if emu.reads == 1 else "s"))
        self.status_sub.setText(" · ".join(bits))
        self.eject_btn.setText("Load disc" if emu.cover_status() in ("open", "opening") else "Eject")

    def refresh(self):
        serving = self.job is not None
        self.load_btn.setText("Stop" if serving else "Load")
        self.load_btn.setEnabled(serving or (self.ready and bool(self.path())))
        self.eject_btn.setEnabled(serving)
        for b in (self.reset_btn, self.creset_btn):
            b.setEnabled(self.ready)
        if not serving:
            self.eject_btn.setText("Eject")
            self.status.setText("STOPPED")
            self.status.setStyleSheet("font-size: 26px; font-weight: 700; color: %s;" % MUTED)
            self.status_sub.setText("Open a disc, then click Load." if not self.path() else
                                    "%s · click Load to put it in the drive." % os.path.basename(self.path()))
        else:
            self.tick()

    def set_ndev(self, text, color=None, button="Connect", enabled=True):
        self.ndev_lbl.setText(text)
        self.ndev_lbl.setStyleSheet("color: %s;" % color if color else "")
        self.connect_btn.setText(button)
        self.connect_btn.setEnabled(enabled)

    def log(self, msg):
        for line in str(msg).splitlines() or [""]:
            self.logw.appendPlainText(time.strftime("%H:%M:%S  ") + line)
        sb = self.logw.verticalScrollBar(); sb.setValue(sb.maximum())

    def save_log(self):
        p, _ = QFileDialog.getSaveFileName(self, "Save log", "undev-log.txt", "Text files (*.txt);;All files (*)")
        if p:
            with open(p, "w", encoding="utf-8") as f:
                f.write(self.logw.toPlainText() + "\n")

    # ------------------------------------------------------------------ NDEV
    def start(self):
        if "--no-connect" in self.args:
            self.set_ndev("NDEV: not connected. Click Connect once it's on.")
            return
        QTimer.singleShot(300, self.connect_clicked)

    def connect_clicked(self):
        if self.phase in ("waiting", "booting") or self.job:
            return
        if self.ready:
            return self.refresh_status()
        self._t0 = time.monotonic()
        self.phase = "waiting"
        self.folder_btn.hide()
        self.set_ndev("NDEV: looking for it…", button="Looking…", enabled=False)
        self._poll()

    def _poll(self):
        background(self, lambda job: controller.present(), on_done=self._present, log=False,
                   on_fail=self._no_usb)

    def _no_usb(self, error):
        self.log("[error] " + error)
        self.phase = "none"
        self.set_ndev("NDEV: can't use USB: " + error.split("\n")[0], DANGER)

    def _present(self, res):
        n, hidden = res
        if n or hidden:
            return self._boot()
        waited = time.monotonic() - self._t0
        if waited < BOOT_RETRY_S:
            self.set_ndev("NDEV: waiting for it… (%d s). Turn it on with DI TO USB and Mr. EXI connected."
                          % waited, button="Waiting…", enabled=False)
            QTimer.singleShot(2000, self._poll)
            return
        self.phase = "none"
        hint = " On a new PC, run 'python undev.py setup' once." if os.name == "nt" else ""
        self.set_ndev("NDEV: not found. Turn it on, check the USB cables, then click Connect." + hint, WARN)

    def _boot(self):
        self.phase = "booting"
        self.set_ndev("NDEV: booting…", button="Booting…", enabled=False)
        fw = undev.FirmwareStore(self.search_dirs(), self.settings.value("ndev/di_fpga", "2009", type=str))
        patch = self.settings.value("ndev/exi_patch", True, type=bool)
        background(self, lambda job: controller.boot(fw, job.log, False, patch),
                   on_done=lambda ok: self.refresh_status(), on_fail=self._boot_failed)

    def _boot_failed(self, error):
        self.log("[error] boot: " + error)
        if "can't find the NDEV firmware" in error:
            self.phase = "none"
            self.folder_btn.show()
            self.set_ndev("NDEV: can't find Nintendo's NDEV folder (with the driver files). Choose it with "
                          "NDEV folder…", WARN)
            return
        self.refresh_status()

    def choose_ndev_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Folder that holds Nintendo's NDEV folder",
                                             self.settings.value("paths/ndev", "", type=str))
        if d:
            self.settings.setValue("paths/ndev", os.path.normpath(d))
            self.log("[ndev] NDEV folder: %s" % d)
            self.connect_clicked()

    def refresh_status(self):
        skip = self.job is not None
        background(self, lambda job: controller.read_status(skip_di=skip), on_done=self._status,
                   on_fail=lambda e: (self.log("[error] status: " + e), self._status({})))

    def _status(self, st):
        self.ready = controller.ready(st)
        self.phase = "ready" if self.ready else "none"
        if self.ready:
            serial = next((r.get("serial") for r in st.values() if r.get("serial")), None)
            rev = st["DI TO USB"].get("fpga_ver")
            self.set_ndev("NDEV ready · S/N %s · hardware rev %s" % (serial or "?", "?" if rev is None else rev),
                          OK, button="Re-check")
        elif st:
            self.set_ndev("NDEV: not ready (a chip isn't running or an FPGA isn't loaded). See the log.", WARN,
                          button="Boot again")
        elif not self.job:
            self.set_ndev("NDEV: not found. Turn it on, check the USB cables, then click Connect.", WARN)
        self.refresh()

    def closeEvent(self, e):
        if self.job and getattr(self.job, "emu", None):
            self.job.emu.running = False
            self.job.wait(3000)
        super().closeEvent(e)


def main(argv=None):
    argv = list(argv or sys.argv)
    from .app import _elevate_windows
    if QSettings(QSettings.IniFormat, QSettings.UserScope, "undev", "undev").value(
            "windows/elevate", True, type=bool) and _elevate_windows(argv, "simple"):
        return 0
    app = QApplication(argv)
    app.setApplicationName("undev")
    app.setStyleSheet(QSS)
    w = SimpleWindow(argv)
    w.show()
    w.start()
    from .jobs import shutdown
    return shutdown(app.exec())

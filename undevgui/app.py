"""Main window: sidebar + stacked pages (supern0va's layout A)."""
import os, subprocess, sys, time
from PySide6.QtCore import Qt, QTimer, QSettings
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QHBoxLayout, QVBoxLayout, QLabel,
                               QPushButton, QStackedWidget, QButtonGroup, QPlainTextEdit, QFrame,
                               QSizePolicy, QMessageBox)
import undev
from .theme import QSS
from .jobs import background
from . import controller

BOOT_RETRY_S = 30


def version_label():
    """undev's version plus the git commit of the checkout, if there is one (like supern0va)."""
    v = "v" + undev.UNDEV_VERSION
    try:
        out = subprocess.run(["git", "-C", undev.SCRIPT_DIR, "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=3)
        if out.returncode == 0:
            dirty = subprocess.run(["git", "-C", undev.SCRIPT_DIR, "status", "--porcelain", "--untracked-files=no"],
                                   capture_output=True, text=True, timeout=3).stdout.strip()
            v += " · " + out.stdout.strip() + ("*" if dirty else "")
    except Exception:
        pass
    return v


class State:
    def __init__(self):
        self.status = {}            # controller.read_status()
        self.ready = False
        self.phase = "idle"         # idle / waiting / booting / ready / failed / none
        self.serving = None         # Job while the disc drive is emulated
        self.console_active = False # the Debug output page has EXI TO USB open
        self.remote_drive = None    # undevlib.hub.HubDrive while a connected hub serves a disc
        self.library = []           # undevlib.library.scan() entries
        self.library_info = {}      # path -> details
        self.library_note = None
        self.library_scanning = False
        self.info = None            # undevlib.ndevinfo.scan()
        self.fw = None
        self.log_widget = None


def ask_rvm_password(parent, path, why="password"):
    """The password prompt for a password-protected .rvm/.gcm (makervm -e), used by both windows."""
    from PySide6.QtWidgets import QInputDialog, QLineEdit
    name = os.path.basename(path)
    text = ("That password didn't work. Try again:" if why == "wrong" else
            "%s is password-protected (it was made with makervm -e).\nPassword:" % name)
    pw, ok = QInputDialog.getText(parent, "Password for %s" % name, text, QLineEdit.Password)
    if ok:
        undev.remember_password(path, pw)
    return ok


class MainWindow(QMainWindow):
    def __init__(self, args=()):
        super().__init__()
        self.args = list(args)
        self.settings = QSettings(QSettings.IniFormat, QSettings.UserScope, "undev", "undev")
        self.setWindowTitle("undev %s" % version_label())
        self.resize(1320, 840)
        self.state = State()
        self.state.log_widget = QPlainTextEdit(); self.state.log_widget.setObjectName("Log")
        self.state.log_widget.setReadOnly(True)
        self.state.fw = self.make_firmware_store()
        undev.RVM_TABLE_DIRS[:] = self.search_dirs()      # where makervm.dll may be (password-protected .rvm)
        self.busy_job = False
        self._boot_t0 = None

        root = QWidget(); self.setCentralWidget(root)
        h = QHBoxLayout(root); h.setContentsMargins(0, 0, 0, 0); h.setSpacing(0)
        side = QWidget(); side.setObjectName("Sidebar"); side.setFixedWidth(240)
        sv = QVBoxLayout(side); sv.setContentsMargins(14, 20, 14, 14); sv.setSpacing(3)
        title = QLabel("◆  undev"); title.setObjectName("AppTitle")
        title.setStyleSheet("padding: 4px 8px 2px; color: #E6E9EE;")
        sv.addWidget(title)
        ver = QLabel(version_label()); ver.setObjectName("Version")
        ver.setToolTip("Program version · git commit (* = files changed locally since that commit).")
        ver.setTextInteractionFlags(Qt.TextSelectableByMouse)
        sv.addWidget(ver)
        sv.addSpacing(12)

        from .pages import PAGES, PROPOSED
        self.stack = QStackedWidget()
        content = QWidget(); content.setObjectName("Content")
        cv = QVBoxLayout(content); cv.setContentsMargins(0, 0, 0, 0); cv.addWidget(self.stack)
        self.nav = QButtonGroup(self); self.nav.setExclusive(True)
        self.pages, self.page_labels = [], []
        hide_mock = "--no-mockups" in self.args or self.settings.value("ui/hide_mockups", False, type=bool)
        groups = [(None, PAGES)] + ([] if hide_mock or not PROPOSED else [("PROPOSED · MOCKUPS", PROPOSED)])
        for head, pages in groups:
            if head:
                s = QLabel(head); s.setObjectName("NavSection"); sv.addWidget(s)
            for label, cls in pages:
                b = QPushButton(label); b.setObjectName("Nav"); b.setCheckable(True)
                b.setCursor(Qt.PointingHandCursor)
                self.nav.addButton(b, len(self.pages)); sv.addWidget(b)
                page = cls(self)
                self.pages.append(page); self.page_labels.append(label); self.stack.addWidget(page)
        self.nav.idClicked.connect(self.show_page)
        sv.addStretch(1)

        unit = QFrame(); unit.setObjectName("Card")
        unit.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        uv = QVBoxLayout(unit); uv.setContentsMargins(12, 12, 12, 12); uv.setSpacing(6)
        self.unit_name = QLabel("No NDEV connected"); self.unit_name.setStyleSheet("font-weight:600;")
        self.unit_name.setWordWrap(True)
        self.unit_info = QLabel("USB 057E:0301 / 057E:0302"); self.unit_info.setObjectName("Muted")
        self.unit_info.setWordWrap(True)
        uv.addWidget(self.unit_name); uv.addWidget(self.unit_info)
        self.connect_btn = QPushButton("Connect"); self.connect_btn.setObjectName("Primary")
        self.connect_btn.setCursor(Qt.PointingHandCursor); self.connect_btn.setMinimumHeight(52)
        self.connect_btn.setToolTip("Find the NDEV and boot it (loads the USB chip programs and FPGAs).\n"
                                    "If it's already running, this re-checks it.")
        self.connect_btn.clicked.connect(self.connect_clicked)
        uv.addWidget(self.connect_btn)
        sv.addWidget(unit)

        h.addWidget(side); h.addWidget(content, 1)
        self.nav.button(0).setChecked(True)
        perm = QLabel(version_label()); perm.setObjectName("Muted"); perm.setStyleSheet("padding-right: 8px;")
        self.statusBar().addPermanentWidget(perm)
        self.statusBar().showMessage("Not connected")
        self.log("undev %s started (Python %s, %s)." % (version_label(), sys.version.split()[0], sys.platform))

    # ---------------------------------------------------------------- settings
    def setting(self, key, default=None, type=str):
        return self.settings.value(key, default, type=type)

    def search_dirs(self):
        d = self.setting("paths/ndev", "")
        return [d] if d else undev.search_dirs()

    def make_firmware_store(self):
        return undev.FirmwareStore(self.search_dirs(), self.setting("ndev/di_fpga", "2009"))

    def games_folder(self):
        """The one folder the game library looks through: Settings, else UNDEV_GAMES, else undev's."""
        for d in (self.setting("paths/games", ""), os.environ.get("UNDEV_GAMES", "")):
            if d and os.path.isdir(d):
                return d
        return undev.SCRIPT_DIR

    # ---------------------------------------------------------------- game library
    def rescan_library(self):
        if self.state.library_scanning:
            return
        from undevlib import library
        folder = self.games_folder()
        self.state.library_scanning = True
        self.refresh_pages()
        background(self, lambda job: library.scan(folder), on_done=self._library_scanned, log=False,
                   on_fail=lambda e: self._library_scanned(([], "couldn't read %s: %s" % (folder, e.split("\n")[0]))))

    def _library_scanned(self, res):
        games, note = res
        self.state.library, self.state.library_note = games, note
        paths = {g["path"] for g in games}
        self.state.library_info = {p: i for p, i in self.state.library_info.items() if p in paths}
        for p in self.pages:
            if hasattr(p, "library_changed"):
                p.library_changed()
        self.refresh_pages()
        todo = [g for g in games if g["path"] not in self.state.library_info]

        def work(job):
            from undevlib import library
            for i, g in enumerate(todo):
                try:
                    info = library.details(g)
                except Exception as e:
                    info = {"error": str(e)}
                job.progress.emit(g["path"], info, "")
        background(self, work, log=False, progress=self._library_detail,
                   on_done=lambda r: self._library_done(), on_fail=lambda e: self._library_done(e))
        if not todo:
            self.state.library_scanning = False

    def _library_detail(self, path, info, _):
        self.state.library_info[path] = info
        for p in self.pages:
            if hasattr(p, "library_updated"):
                p.library_updated(path)

    def _library_done(self, error=None):
        self.state.library_scanning = False
        if error:
            self.log("[library] " + error)
        self.log("[library] %d disc(s) in %s" % (len(self.state.library), self.games_folder()))
        self.refresh_pages()

    def set_games_folder(self, folder):
        """'' = undev's own folder (the default)."""
        self.settings.setValue("paths/games", folder or "")
        self.log("[library] games folder: %s" % self.games_folder())
        settings = self.pages[self.page_labels.index("Settings")]
        settings.games.set(folder or "")
        self.rescan_library()

    def last_served(self):
        import json
        try:
            return json.loads(self.setting("library/last_served", "{}"))
        except ValueError:
            return {}

    def mark_served(self, path):
        import json
        d = self.last_served()
        d[os.path.normcase(os.path.abspath(path))] = time.time()
        self.settings.setValue("library/last_served", json.dumps(d))

    def retail_key_dirs(self, path=None):
        """Where to look for the Wii common key (see undevlib.retail.key_files)."""
        return list(dict.fromkeys(undev.retail_key_dirs(path, self.games_folder()) + self.search_dirs()))

    def ask_rvm_password(self, path, why="password"):
        """Ask for a password-protected master's password; remembered for this session.
        Returns True if one was entered."""
        return ask_rvm_password(self, path, why)

    def key_files(self, path=None):
        """Candidate key files (retail and dev common keys) for a disc at `path`."""
        from undevlib import retail
        return retail.key_files(self.retail_key_dirs(path),
                                [self.setting("dev/key_file", ""), self.setting("retail/key_file", "")])

    def convert_retail(self, path):
        """The retail disc prompt: rebuild `path` as a dev disc."""
        if getattr(self, "busy_job", False):
            return self.alert("Retail disc", "Another long operation is running.")
        from .convert import ConvertDialog
        ConvertDialog(self, path).exec()

    def serve_game(self, path):
        """Pick `path` on the Disc drive page and serve it if the NDEV is ready."""
        drive = self.pages[self.page_labels.index("Disc drive")]
        drive.select_path(path)
        self.goto("Disc drive")
        if self.state.ready and not self.state.serving:
            drive.serve()

    # ---------------------------------------------------------------- startup
    def start(self):
        background(self, lambda job: self._scan(), on_done=self._scanned)
        self.rescan_library()
        if "--no-connect" in self.args or not self.setting("ndev/auto_boot", True, type=bool):
            self.log("Not booting the NDEV on start (click Connect when it's on).")
            self.set_unit("No NDEV connected", "Click Connect once the NDEV is on.", "Connect")
            return
        QTimer.singleShot(300, self.auto_boot)

    def _scan(self):
        from undevlib import ndevinfo
        return ndevinfo.scan(self.search_dirs(), self.state.fw)

    def _scanned(self, info):
        self.state.info = info
        n = len(info["packages"])
        self.log("[ndev] read %d NDEV package folder(s) and %d SDK(s)" % (n, len(info["sdks"])))
        self.refresh_pages()

    # ---------------------------------------------------------------- NDEV
    def connect_clicked(self):
        if self.state.phase in ("waiting", "booting"):
            return
        if self.state.ready:
            self.refresh_status()
        else:
            self.auto_boot()

    def auto_boot(self, force_fpga=False):
        """Wait (up to BOOT_RETRY_S) for the NDEV to appear, then boot it."""
        if self.state.serving:
            self.log("[busy] stop serving the disc first")
            return
        self._boot_t0 = time.monotonic()
        self._force_fpga = force_fpga
        self.state.phase = "waiting"
        self.set_unit("Looking for the NDEV…", "USB 057E:0301 / 057E:0302", "Looking…", enabled=False)
        self._poll_present()

    def _poll_present(self):
        background(self, lambda job: controller.present(), on_done=self._present_result, log=False,
                   on_fail=self._present_failed)

    def _present_failed(self, error):
        """pyusb or libusb missing (undev exits with an install hint): say so and stop looking."""
        first = error.split("\n")[0]
        self.log("[error] " + error)
        self.state.phase = "none"
        self.set_unit("Can't use USB", first, "Connect")
        self.refresh_pages()

    def _present_result(self, res):
        n, hidden = res
        if n or hidden:
            self._boot()
            return
        waited = time.monotonic() - self._boot_t0
        if waited < BOOT_RETRY_S:
            self.set_unit("Waiting for the NDEV… (%d s)" % waited,
                          "Turn the NDEV on with DI TO USB and Mr. EXI connected.", "Waiting…", enabled=False)
            QTimer.singleShot(2000, self._poll_present)
            return
        self.state.phase = "none"
        self.log("[ndev] no NDEV found on USB after %d s" % BOOT_RETRY_S)
        hint = "Turn it on, check the USB cables, then click Connect."
        if os.name == "nt":
            hint += " On a new PC, run 'python undev.py setup' once."
        elif sys.platform.startswith("linux"):
            hint += " On Linux, install the udev rule: 'sudo python3 undev.py setup'."
        self.set_unit("No NDEV found", hint, "Connect")
        self.refresh_pages()

    def _boot(self):
        self.state.phase = "booting"
        self.set_unit("Booting the NDEV…", "Loading the USB chip programs and FPGAs.", "Booting…", enabled=False)
        self.log("[ndev] booting the NDEV")
        fw, force = self.state.fw, self._force_fpga
        patch = self.setting("ndev/exi_patch", True, type=bool)
        background(self, lambda job: controller.boot(fw, job.log, force, patch), on_done=self._booted,
                   on_fail=lambda e: self._booted(False, e))

    def _booted(self, ok, error=None):
        if error:
            self.log("[error] boot: " + error)
        self.refresh_status(after_boot=True, boot_ok=bool(ok))

    def refresh_status(self, after_boot=False, boot_ok=None):
        skip, skip1 = bool(self.state.serving), bool(self.state.console_active)
        background(self, lambda job: controller.read_status(skip_di=skip, skip_exi1=skip1),
                   on_done=lambda st: self._status(st, after_boot, boot_ok),
                   on_fail=lambda e: self._status({}, after_boot, boot_ok, e))

    def _status(self, st, after_boot=False, boot_ok=None, error=None):
        if error:
            self.log("[error] status: " + error)
        if self.state.serving and "DI TO USB" in self.state.status:
            st.setdefault("DI TO USB", self.state.status["DI TO USB"])
        if self.state.console_active and "EXI TO USB" in self.state.status:
            st.setdefault("EXI TO USB", self.state.status["EXI TO USB"])
        self.state.status = st
        self.state.ready = controller.ready(st)
        self.state.phase = "ready" if self.state.ready else ("failed" if st else "none")
        if self.state.ready:
            serial = next((r.get("serial") for r in st.values() if r.get("serial")), None)
            di = st["DI TO USB"].get("fpga_ver"); ex = st["Mr. EXI"].get("fpga_ver")
            info = "S/N %s · hardware rev %s · EXI FPGA v%s" % (serial or "?", di if di is not None else "?",
                                                                ex if ex is not None else "?")
            if not st.get("EXI TO USB", {}).get("running"):
                info += "\nEXI TO USB not running (debug output only)"
            else:
                info += "\nEXI TO USB running (debug output)"
            self.set_unit("NDEV ready", info, "Connected\nclick to re-check")
            self.statusBar().showMessage("NDEV ready")
            if after_boot:
                self.log("[ndev] ready: " + info.replace("\n", "; "))
        elif st:
            self.set_unit("NDEV not ready", "Some chips aren't running or an FPGA isn't loaded. See the NDEV page "
                          "and the Log.", "Boot again")
        else:
            self.set_unit("No NDEV found", "Turn it on, check the USB cables, then click Connect.", "Connect")
        self.refresh_pages()

    def reset_console(self):
        background(self, lambda job: controller.reset_console(job.log))

    def set_unit(self, name, info, button, enabled=True):
        self.unit_name.setText(name)
        self.unit_info.setText(info)
        self.connect_btn.setText(button)
        self.connect_btn.setEnabled(enabled)

    # ---------------------------------------------------------------- misc
    def refresh_pages(self):
        for p in self.pages:
            p.refresh()

    def show_page(self, i):
        self.stack.setCurrentIndex(i)
        self.pages[i].refresh()

    def goto(self, label):
        i = self.page_labels.index(label)
        self.nav.button(i).setChecked(True)
        self.show_page(i)

    def log(self, msg):
        for line in str(msg).splitlines() or [""]:
            self.state.log_widget.appendPlainText(time.strftime("%H:%M:%S  ") + line)
        self.statusBar().showMessage(str(msg).splitlines()[0] if msg else "", 6000)

    def alert(self, title, text):
        QMessageBox.warning(self, title, text)

    def closeEvent(self, e):
        job = self.state.serving
        if job is not None and getattr(job, "emu", None):
            job.emu.running = False
            job.wait(3000)
        super().closeEvent(e)


def _elevate_windows(argv, cmd="gui"):
    """Windows: rerun as administrator (one prompt), because putting WinUSB back on the NDEV's
    chips after they reconnect needs admin rights. Returns True if this process should exit."""
    if os.name != "nt" or "--no-elevate" in argv:
        return False
    import ctypes
    try:
        if ctypes.windll.shell32.IsUserAnAdmin():
            return False
    except Exception:
        return False
    exe = sys.executable
    w = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(w):
        exe = w
    rest = [a for a in argv[1:] if a != cmd]
    script = os.path.join(undev.SCRIPT_DIR, "undev.py")
    params = " ".join('"%s"' % a for a in [script, cmd] + rest + ["--no-elevate"])
    r = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
    return r > 32          # declined: carry on without admin rights


def main(argv=None):
    argv = list(argv or sys.argv)
    if QSettings(QSettings.IniFormat, QSettings.UserScope, "undev", "undev").value(
            "windows/elevate", True, type=bool) and _elevate_windows(argv):
        return 0
    app = QApplication(argv)
    app.setApplicationName("undev")
    app.setStyleSheet(QSS)
    w = MainWindow(argv)
    w.show()
    if "--screenshots" in argv:
        out = os.path.join(undev.SCRIPT_DIR, "screenshots"); os.makedirs(out, exist_ok=True)
        for i in range(len(w.pages)):
            w.nav.button(i).setChecked(True); w.show_page(i); app.processEvents()
            w.grab().save(os.path.join(out, "%02d_%s.png" % (i, w.page_labels[i].replace(" ", "_").replace("/", "-"))))
        return 0
    w.start()
    from .jobs import shutdown
    return shutdown(app.exec())

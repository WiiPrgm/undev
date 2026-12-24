"""Debug output: the console's OSReport text, from EXI TO USB, a serial port, or a network hub."""
import os, time
from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QComboBox, QPlainTextEdit, QFileDialog, QLabel
from .base import Page
from ..widgets import banner, button, set_banner
import undev

EXI = "EXI TO USB (no extra hardware)"
HUB = "Network hub: "


class Reader(QThread):
    got = Signal(str)
    failed = Signal(str)
    info = Signal(str)

    def __init__(self, source, encoding, client=None):
        super().__init__()
        self.source, self.encoding, self.stop = source, encoding, False
        self.client = client                # undevlib.hub.HubClient: the hub reads the console for us
        self.count = 0

    def _run_hub(self, text):
        pos, last = 0, ()
        while not self.stop:
            data, pos, err, src = self.client.console(pos)
            if (err, src) != last:
                last = (err, src)
                if err:
                    self.failed.emit("the hub: " + err)
                elif src:
                    self.info.emit("the hub reads %s" % src)
            if data:
                self.count += len(data)
                self.got.emit(text.feed(data))
            else:
                for _ in range(5):
                    if self.stop:
                        break
                    time.sleep(0.05)

    def run(self):
        dev = port = None
        try:
            text = undev.ConsoleText(self.encoding)
            if self.client is not None:
                self._run_hub(text)
                return
            if self.source == EXI:
                reader, dev = undev.open_exi_console()
                read = reader.poll
            else:
                port = undev.open_serial_console(self.source.split(" ")[0])
                read = lambda: port.read(4096)
            while not self.stop:
                data = read()
                if data:
                    self.count += len(data)
                    self.got.emit(text.feed(data))
                elif dev is not None:
                    time.sleep(0.004)
        except Exception as e:
            self.failed.emit(str(e).split("\n")[0])
        finally:
            try:
                if dev is not None:
                    dev.close()
                if port is not None:
                    port.close()
            except Exception:
                pass


class DebugPage(Page):
    title = "Debug output"

    def __init__(self, win):
        super().__init__(win)
        self.src = QComboBox(); self.src.setMinimumWidth(260)
        self.enc = QComboBox(); self.enc.addItems(["utf-8", "shift_jis", "latin-1"])
        self.go = button("Start", "Primary", self.start, "Show the console's OSReport output")
        self.halt = button("Stop", fn=self.stop)
        self.sym_btn = button("Symbols…", fn=self.choose_symbols,
                              tip="The game's .map or .elf: addresses in crash dumps (OSPanic, exceptions) get "
                                  "function names. undev looks next to the served disc and on it by itself.")
        for w in (self.src, self.enc, self.sym_btn, button("Check chips", fn=self.peek,
                                             tip="Show what each USB chip's UART has received; finds the chip "
                                                 "that hears the console"),
                  button("Clear", fn=lambda: self.out.clear()), button("Save…", fn=self.save), self.halt, self.go):
            self.header.addWidget(w)
        self.banner = banner("<b>New, not yet tried on hardware.</b> The console prints OSReport text as 115200-baud "
                             "serial (Nintendo's EUART library on EXI channel 0). undev patches EXI TO USB's program "
                             "so it connects and keeps what its UART receives; if the board wires the console's "
                             "serial line to it, the text shows up here. Otherwise use the NDEV's serial port with a "
                             "USB-serial adapter (115200 8N1) and pick its COM port above.")
        self.banner.setTextFormat(Qt.RichText)
        self.lay.addWidget(self.banner)
        self.out = QPlainTextEdit(); self.out.setObjectName("Log"); self.out.setReadOnly(True)
        self.out.setMaximumBlockCount(50000)
        self.lay.addWidget(self.out, 1)
        self.status = QLabel(""); self.status.setObjectName("Muted")
        self.lay.addWidget(self.status)
        self.reader = None
        self.syms = None             # undevlib.symbols.Symbols
        self.syms_where = None
        self.syms_manual = False
        self.syms_disc = None        # the disc the automatic symbols came from
        self.annot = None
        self._ports = None
        self.fill_sources()

    def _hub_page(self):
        try:
            return self.win.pages[self.win.page_labels.index("Network hub")]
        except (ValueError, AttributeError):
            return None

    def fill_sources(self):
        """EXI TO USB, the serial ports, and a connected hub (which reads the console for us)."""
        cur = self.src.currentText()
        hub = self._hub_page()
        label = hub.hub_label() if hub else None
        if self._ports is None:
            self._ports = undev.list_serial_ports()
        items = [EXI] + ["%s  %s" % p for p in self._ports] + ([HUB + label] if label else [])
        if items == [self.src.itemText(i) for i in range(self.src.count())]:
            return
        self.src.blockSignals(True)
        self.src.clear()
        self.src.addItems(items)
        i = self.src.findText(cur)
        if i < 0 and label and cur.startswith(HUB):
            i = len(items) - 1
        self.src.setCurrentIndex(max(i, 0))
        self.src.blockSignals(False)

    # ---------------------------------------------------------------- symbols
    def _served_path(self):
        drive = self.win.pages[self.win.page_labels.index("Disc drive")]
        return getattr(drive, "serving_path", None) if self.state.serving else None

    def _set_symbols(self, syms, where, manual):
        from undevlib.symbols import Annotator, annotate
        self.syms, self.syms_where, self.syms_manual = syms, where, manual
        self.annot = Annotator(syms) if syms else None
        if syms:
            self.win.log("[debug] crash addresses get names from %s (%d symbols)" % (where, len(syms)))
            old = self.out.toPlainText()
            if old and "<- " not in old:          # name what's already there; a line still arriving waits
                done, _, rest = old.rpartition("\n")
                if done:
                    self.out.setPlainText(annotate(done + "\n", syms) + rest)
                    self.out.moveCursor(QTextCursor.End)
                self.annot.partial = rest
        self._sym_status()

    def _sym_status(self):
        self.sym_btn.setToolTip(("Symbols: %s (%d)" % (self.syms_where, len(self.syms))) if self.syms else
                                "The game's .map or .elf: addresses in crash dumps (OSPanic, exceptions) get "
                                "function names. undev looks next to the served disc and on it by itself.")
        self.sym_btn.setText("Symbols ✓" if self.syms else "Symbols…")

    def auto_symbols(self):
        """Symbols for the disc being served (here, or through a hub), unless some were chosen
        by hand."""
        if self.syms_manual:
            return
        p = self._served_path()
        if not p:
            hub = self._hub_page()
            served = hub.served_disc() if hub else None
            if served and served[0] == "local":
                p = served[1]
            elif served:
                key = ("hub", hub.hub_label(), served[1])
                if key != self.syms_disc:
                    self.syms_disc = key
                    self._hub_symbols(hub.client, served[1])
                return
        if not p or p == self.syms_disc:
            return
        self.syms_disc = p
        syms, where = undev.symbols_for_disc(p)
        if syms:
            self._set_symbols(syms, where, False)

    def _hub_symbols(self, client, disc):
        """Fetch the game's .map/.elf from the hub's folder, in the background."""
        from ..jobs import background
        from undevlib import symbols as S

        def work(job):
            data, name = client.symbols()
            return (S.load(data, name=name), name) if data else None

        def done(r):
            if r and not self.syms_manual:
                self._set_symbols(r[0], "%s on the hub" % r[1], False)
        background(self.win, work, on_done=done, log=False,
                   on_fail=lambda e: self.win.log("[debug] symbols from the hub: %s" % e.split("\n")[0]))

    def choose_symbols(self):
        from undevlib import symbols as S
        start = os.path.dirname(self._served_path() or "") or os.getcwd()
        p, _ = QFileDialog.getOpenFileName(self, "The game's symbols", start,
                                           "Symbols (*.map *.elf *.plf);;All files (*)")
        if not p:
            return
        try:
            self._set_symbols(S.load(p), os.path.basename(p), True)
        except (OSError, S.SymbolError) as e:
            self.win.alert("Symbols", str(e))

    def start(self):
        if self.reader:
            return
        self.auto_symbols()
        source = self.src.currentText()
        client = None
        if source.startswith(HUB):
            hub = self._hub_page()
            client = hub.client if hub else None
            if client is None or client.closed:
                self.win.alert("Debug output", "The hub isn't connected any more: connect on the Network hub page.")
                self.fill_sources()
                return
        self.reader = Reader(source, self.enc.currentText(), client)
        self.reader.got.connect(self._got)
        self.reader.failed.connect(self._failed)
        self.reader.info.connect(lambda t: self.status.setText("Reading %s · %s" % (source, t)))
        self.reader.finished.connect(self._finished)
        self.state.console_active = source == EXI
        from ..jobs import track
        track(self.reader).start()
        self.status.setText("Reading %s…" % self.src.currentText())
        self.refresh()

    def stop(self):
        if self.reader:
            self.reader.stop = True

    def _got(self, text):
        bar = self.out.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() - 4
        self.out.moveCursor(QTextCursor.End)
        self.out.insertPlainText(self.annot.feed(text, separate=True) if self.annot else text)
        if at_end:
            bar.setValue(bar.maximum())
        self.status.setText("Reading %s · %s bytes" % (self.reader.source, "{:,}".format(self.reader.count)))

    def _failed(self, e):
        set_banner(self.banner, "Couldn't read: " + e, warn=True)
        self.win.log("[debug] " + e)

    def _finished(self):
        n = self.reader.count if self.reader else 0
        self.reader = None
        self.state.console_active = False
        self.status.setText("Stopped · %s bytes received" % "{:,}".format(n))
        self.refresh()

    def peek(self):
        if self.reader and self.state.console_active:
            self.win.alert("Debug output", "Stop reading EXI TO USB first.")
            return
        from ..jobs import background
        work = lambda job: undev.peek_uart_buffers()          # noqa: E731
        if self.src.currentText().startswith(HUB):            # the chips on the hub
            hub = self._hub_page()
            client = hub.client if hub else None
            if client is None or client.closed:
                self.win.alert("Debug output", "The hub isn't connected any more.")
                return
            work = lambda job: client.peek()                  # noqa: E731

        def done(bufs):
            lines = ["", "── UART buffers (printable text means that chip hears the console) ──"]
            for name, data in bufs or []:
                lines.append("%-28s %s" % (name, "".join(chr(b) if 32 <= b < 127 else ("|" if b == 13 else ".")
                                                         for b in data)))
            if not bufs:
                lines.append("no chip is running its program: boot the NDEV first")
            self.out.appendPlainText("\n".join(lines) + "\n")
        background(self.win, work, on_done=done, on_fail=lambda e: self._failed(e.split("\n")[0]))

    def save(self):
        p, _ = QFileDialog.getSaveFileName(self, "Save the output", os.path.join(os.getcwd(), "osreport.txt"),
                                           "Text (*.txt);;All files (*)")
        if p:
            with open(p, "w", encoding="utf-8") as f:
                f.write(self.out.toPlainText())
            self.win.log("[debug] saved %s" % p)

    def refresh(self):
        try:
            self.auto_symbols()
        except Exception as e:
            self.win.log("[debug] symbols: %s" % e)
        running = self.reader is not None
        if not running:
            self.fill_sources()
        self.go.setEnabled(not running)
        self.halt.setEnabled(running)
        self.src.setEnabled(not running)
        self.enc.setEnabled(not running)

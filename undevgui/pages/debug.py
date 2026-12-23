"""Debug output: the console's OSReport text, from EXI TO USB or a serial port."""
import os, time
from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QComboBox, QPlainTextEdit, QFileDialog, QLabel
from .base import Page
from ..widgets import banner, button, set_banner
import undev

EXI = "EXI TO USB (no extra hardware)"


class Reader(QThread):
    got = Signal(str)
    failed = Signal(str)

    def __init__(self, source, encoding):
        super().__init__()
        self.source, self.encoding, self.stop = source, encoding, False
        self.count = 0

    def run(self):
        dev = port = None
        try:
            text = undev.ConsoleText(self.encoding)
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
        for w in (self.src, self.enc, button("Check chips", fn=self.peek,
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
        self.fill_sources()

    def fill_sources(self):
        cur = self.src.currentText()
        self.src.clear()
        self.src.addItem(EXI)
        for dev, desc in undev.list_serial_ports():
            self.src.addItem("%s  %s" % (dev, desc))
        i = self.src.findText(cur)
        self.src.setCurrentIndex(max(i, 0))

    def start(self):
        if self.reader:
            return
        self.reader = Reader(self.src.currentText(), self.enc.currentText())
        self.reader.got.connect(self._got)
        self.reader.failed.connect(self._failed)
        self.reader.finished.connect(self._finished)
        self.state.console_active = self.src.currentText() == EXI
        self.reader.start()
        self.status.setText("Reading %s…" % self.src.currentText())
        self.refresh()

    def stop(self):
        if self.reader:
            self.reader.stop = True

    def _got(self, text):
        bar = self.out.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() - 4
        self.out.moveCursor(QTextCursor.End)
        self.out.insertPlainText(text)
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

        def done(bufs):
            lines = ["", "── UART buffers (printable text means that chip hears the console) ──"]
            for name, data in bufs or []:
                lines.append("%-28s %s" % (name, "".join(chr(b) if 32 <= b < 127 else ("|" if b == 13 else ".")
                                                         for b in data)))
            if not bufs:
                lines.append("no chip is running its program: boot the NDEV first")
            self.out.appendPlainText("\n".join(lines) + "\n")
        background(self.win, lambda job: undev.peek_uart_buffers(), on_done=done,
                   on_fail=lambda e: self._failed(e.split("\n")[0]))

    def save(self):
        p, _ = QFileDialog.getSaveFileName(self, "Save the output", os.path.join(os.getcwd(), "osreport.txt"),
                                           "Text (*.txt);;All files (*)")
        if p:
            with open(p, "w", encoding="utf-8") as f:
                f.write(self.out.toPlainText())
            self.win.log("[debug] saved %s" % p)

    def refresh(self):
        running = self.reader is not None
        self.go.setEnabled(not running)
        self.halt.setEnabled(running)
        self.src.setEnabled(not running)
        self.enc.setEnabled(not running)

"""Proposed features, drawn with sample data so they can be approved or rejected."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QPainter, QColor
from PySide6.QtWidgets import QHBoxLayout, QGridLayout, QWidget, QPlainTextEdit, QLineEdit, QFormLayout, QLabel
from .base import Page
from ..widgets import Card, StatTile, button, section, table, fill, mock_banner, kv_grid


def _disabled(*btns):
    for b in btns:
        b.setEnabled(False)
    return btns


class LibraryMock(Page):
    title = "Game library"

    def __init__(self, win):
        super().__init__(win)
        self.lay.addWidget(mock_banner("Every disc image and unpacked game in your games folders in one list, with "
                                       "the facts undev can read from each, and one-click serving."))
        for b in _disabled(button("Rescan"), button("Serve", "Primary")):
            self.header.addWidget(b)
        row = QHBoxLayout(); row.setSpacing(16)
        t = table(["Game ID", "Title", "Type", "Signed", "IOS", "Files", "Size", "Last served"], stretch=1, mono=False)
        fill(t, [("RABAZZ", "Sample Game Name", ".rpf", "dev", "53", "455", "85.7 MB", "today 22:14"),
                 ("RTSTZZ", "Channel test", ".rpf", "dev", "13", "26", "13.7 MB", "–"),
                 ("RTST01", "Test build", ".dlf (folder)", "dev", "53", "26", "3.1 MB", "–"),
                 ("RMCE01", "Example retail ISO", ".iso", "retail: re-sign first", "36", "?", "4.4 GB", "–")],
             [None, None, None, "bad"])
        row.addWidget(t, 3)
        d = Card(pad=18, spacing=8)
        d.lay.addWidget(section("RABAZZ · Sample Game Name"))
        art = QLabel("Banner / box art\n(from opening.bnr)"); art.setAlignment(Qt.AlignCenter)
        art.setFixedHeight(150); art.setStyleSheet("background:#1E252E; border-radius:8px; color:#AEB6C2;")
        d.lay.addWidget(art)
        w, setp = kv_grid([("File", "game.rpf"), ("Built", "with SDK 3.2"), ("Apploader", "2008/10/02"),
                           ("Notes", "Your own notes per game")])
        d.lay.addWidget(w)
        g = QGridLayout()
        for i, b in enumerate(_disabled(button("Serve", "Primary"), button("Inspect"), button("Unpack…"), button("Show file"))):
            g.addWidget(b, i // 2, i % 2)
        d.lay.addLayout(g); d.lay.addStretch(1)
        d.setFixedWidth(300)
        row.addWidget(d)
        self.lay.addLayout(row, 1)


class _Heat(QWidget):
    """A disc map: where on the disc the game read (sample data)."""
    def __init__(self):
        super().__init__(); self.setMinimumHeight(54)

    def paintEvent(self, e):
        p = QPainter(self); r = self.rect().adjusted(0, 0, -1, -1)
        p.setPen(QColor("#252C36")); p.setBrush(QColor("#151A21")); p.drawRoundedRect(r, 8, 8)
        import random
        rnd = random.Random(4)
        w = r.width() - 16
        for i in range(140):
            x = 8 + int(w * (0.86 + 0.14 * rnd.random() ** 2)) if i % 5 else 8 + int(w * rnd.random() * 0.03)
            c = QColor("#5B9DFF"); c.setAlpha(60 + rnd.randrange(150))
            p.fillRect(x, 10, 2, r.height() - 20, c)
        p.setPen(QColor("#AEB6C2")); p.drawText(r.adjusted(10, 0, -10, -4), Qt.AlignLeft | Qt.AlignBottom, "inner edge")
        p.drawText(r.adjusted(10, 0, -10, -4), Qt.AlignRight | Qt.AlignBottom, "outer edge")
        p.end()


class MonitorMock(Page):
    title = "Disc access monitor"

    def __init__(self, win):
        super().__init__(win)
        self.lay.addWidget(mock_banner("Which files the game reads, when, and how fast, while undev serves the disc: "
                                       "useful for load-time work and for checking a rebuilt disc."))
        for b in _disabled(button("Pause"), button("Clear"), button("Export CSV…")):
            self.header.addWidget(b)
        g = QGridLayout(); g.setSpacing(12)
        for i, (k, v, d) in enumerate((("Reads", "1,284", "0xA8 commands"), ("Data", "61.2 MB", "since load"),
                                       ("Throughput", "2.9 MB/s", "last 5 s"), ("Busiest file", "music.wav", "18% of reads"))):
            t = StatTile(k); t.set(v, d); g.addWidget(t, 0, i)
        self.lay.addLayout(g)
        hc = Card(pad=16); hc.lay.addWidget(section("Where on the disc")); hc.lay.addWidget(_Heat())
        self.lay.addWidget(hc)
        t = table(["Time", "Offset", "Length", "File", "Offset in file"], stretch=3)
        fill(t, [("22:14:03.120", "0x000840000", "0x440", "system area: boot.bin", "0x0"),
                 ("22:14:03.162", "0x000842440", "0x20", "system area: apploader", "0x0"),
                 ("22:14:03.391", "0x00087e400", "0x1a8b80", "system area: main.dol", "0x0"),
                 ("22:14:04.008", "0x0fb428000", "0x687e", "resources/title.wav", "0x0"),
                 ("22:14:04.214", "0x0fe7a8000", "0x40000", "resources/music.wav", "0x0"),
                 ("22:14:04.230", "0x0fe7e8000", "0x40000", "resources/music.wav", "0x40000")])
        self.lay.addWidget(t, 1)


class DebugMock(Page):
    title = "Debug output"

    def __init__(self, win):
        super().__init__(win)
        self.lay.addWidget(mock_banner("The game's OSReport/printf output over the EXI TO USB port, like the SDK's "
                                       "terminal. Needs EXI TO USB's program to run first (still an open problem)."))
        for b in _disabled(button("Clear"), button("Save…"), button("Connect", "Primary")):
            self.header.addWidget(b)
        out = QPlainTextEdit(); out.setObjectName("Log"); out.setReadOnly(True)
        out.setPlainText("Revolution OS\nKernel built : Jul 30 2008 11:12:53\nConsole Type : NDEV 2.1\n"
                         "Memory 88 MB\nArena : 0x8045a0e0 - 0x817fe8c0\n"
                         "MEM2 Arena : 0x90000800 - 0x933e0000\nApp loader: done\n"
                         "[game] loading resources/stage1.arc (1.8 MB)\n[game] frame time 16.6 ms\n")
        self.lay.addWidget(out, 1)
        h = QHBoxLayout(); e = QLineEdit(); e.setPlaceholderText("Send a line to the game (host I/O)"); e.setEnabled(False)
        h.addWidget(e, 1); h.addWidget(_disabled(button("Send"))[0])
        self.lay.addLayout(h)


class NetworkMock(Page):
    title = "Network hub"

    def __init__(self, win):
        super().__init__(win)
        self.lay.addWidget(mock_banner("Share this NDEV on the network: another PC running undev sends it disc "
                                       "images and boots it, or a small always-on computer (a Pi) runs the NDEV "
                                       "and serves games from its own folder."))
        row = QHBoxLayout(); row.setSpacing(16)
        a = Card(pad=18, spacing=10); a.lay.addWidget(section("Share this NDEV"))
        f = QFormLayout(); f.setSpacing(10)
        for k, v in (("Address", "192.168.1.40:2626"), ("Password", "••••••••"), ("Clients", "none connected")):
            l = QLineEdit(v); l.setEnabled(False); f.addRow(k, l)
        a.lay.addLayout(f)
        a.lay.addWidget(_disabled(button("Start sharing", "Primary"))[0]); a.lay.addStretch(1)
        row.addWidget(a, 1)
        b = Card(pad=18, spacing=10); b.lay.addWidget(section("NDEVs on the network"))
        t = table(["Name", "Address", "State", "Disc"], stretch=0, mono=False)
        fill(t, [("Office NDEV", "192.168.1.52", "ready", "–"), ("Pi hub", "192.168.1.77", "serving", "RABAZZ")])
        b.lay.addWidget(t)
        h = QHBoxLayout()
        for x in _disabled(button("Connect", "Primary"), button("Send image…"), button("Reset console")):
            h.addWidget(x)
        b.lay.addLayout(h)
        row.addWidget(b, 2)
        self.lay.addLayout(row, 1)

"""Proposed features, drawn with sample data so they can be approved or rejected."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QPainter, QColor
from PySide6.QtWidgets import QHBoxLayout, QGridLayout, QWidget, QLineEdit, QFormLayout
from .base import Page
from ..widgets import Card, StatTile, button, section, table, fill, mock_banner


def _disabled(*btns):
    for b in btns:
        b.setEnabled(False)
    return btns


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

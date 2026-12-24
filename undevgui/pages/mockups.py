"""Proposed features, drawn with sample data so they can be approved or rejected."""
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QFormLayout
from .base import Page
from ..widgets import Card, button, section, table, fill, mock_banner


def _disabled(*btns):
    for b in btns:
        b.setEnabled(False)
    return btns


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

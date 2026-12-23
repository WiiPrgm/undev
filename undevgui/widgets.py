"""Small reusable widgets: cards, stat tiles, path rows, tables, banners."""
import os
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QFrame, QLabel, QVBoxLayout, QHBoxLayout, QPushButton, QLineEdit,
                               QFileDialog, QTableWidget, QTableWidgetItem, QHeaderView,
                               QAbstractItemView, QGridLayout, QWidget, QScrollArea)
from .theme import OK, WARN, DANGER, MUTED


class Card(QFrame):
    def __init__(self, parent=None, pad=16, spacing=10):
        super().__init__(parent)
        self.setObjectName("Card")
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(pad, pad, pad, pad)
        self.lay.setSpacing(spacing)


class StatTile(Card):
    """Caption, big value, small detail line; set(value, detail, tone)."""
    TONES = {"ok": OK, "warn": WARN, "bad": DANGER, None: None, "muted": MUTED}

    def __init__(self, label, value="–", detail=""):
        super().__init__(pad=14, spacing=4)
        cap = QLabel(label); cap.setObjectName("Muted")
        self.value = QLabel(value); self.value.setObjectName("TileValue")
        self.detail = QLabel(detail); self.detail.setObjectName("Muted"); self.detail.setWordWrap(True)
        self.lay.addWidget(cap); self.lay.addWidget(self.value); self.lay.addWidget(self.detail)

    def set(self, value, detail=None, tone=None):
        self.value.setText(value)
        c = self.TONES.get(tone)
        self.value.setStyleSheet("color:%s;" % c if c else "")
        if detail is not None:
            self.detail.setText(detail)


def muted(text):
    l = QLabel(text); l.setObjectName("Muted"); l.setWordWrap(True)
    return l


def section(text):
    t = QLabel(text); t.setObjectName("SectionTitle")
    return t


def banner(text="", warn=False):
    b = QLabel(text); b.setObjectName("BannerWarn" if warn else "Banner"); b.setWordWrap(True)
    b.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return b


def mock_banner(what):
    b = QLabel("<b>Mockup</b> &nbsp;·&nbsp; %s Nothing on this page works yet: it's here so you can approve "
               "or reject the idea." % what)
    b.setObjectName("MockBanner"); b.setWordWrap(True)
    return b


def button(text, kind=None, fn=None, tip=None):
    b = QPushButton(text)
    if kind:
        b.setObjectName(kind)
    b.setCursor(Qt.PointingHandCursor)
    if fn:
        b.clicked.connect(fn)
    if tip:
        b.setToolTip(tip)
    return b


class PathRow(QWidget):
    """Line edit + Browse… button. mode: 'open', 'save', 'dir'."""

    def __init__(self, placeholder, mode="open", filt="All files (*)", on_change=None):
        super().__init__()
        h = QHBoxLayout(self); h.setContentsMargins(0, 0, 0, 0); h.setSpacing(8)
        self.edit = QLineEdit(); self.edit.setPlaceholderText(placeholder)
        self.mode, self.filt, self.on_change = mode, filt, on_change
        h.addWidget(self.edit, 1)
        h.addWidget(button("Browse…", fn=self.browse))
        if on_change:
            self.edit.editingFinished.connect(lambda: on_change(self.text()))

    def text(self):
        return self.edit.text().strip()

    def set(self, t):
        self.edit.setText(t or "")

    def browse(self):
        start = self.text() or os.getcwd()
        if self.mode == "dir":
            p = QFileDialog.getExistingDirectory(self, "Choose a folder", start)
        elif self.mode == "save":
            p, _ = QFileDialog.getSaveFileName(self, "Save as", start, self.filt)
        else:
            p, _ = QFileDialog.getOpenFileName(self, "Open", os.path.dirname(start) if os.path.isfile(start) else start, self.filt)
        if p:
            self.edit.setText(os.path.normpath(p))
            if self.on_change:
                self.on_change(self.text())


def table(cols, stretch=None, mono=True, wrap=False):
    t = QTableWidget(0, len(cols))
    t.setHorizontalHeaderLabels(cols)
    t.verticalHeader().setVisible(False)
    t.setShowGrid(False)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.setWordWrap(wrap)
    t.setTextElideMode(Qt.ElideMiddle)
    h = t.horizontalHeader()
    h.setSectionResizeMode(QHeaderView.ResizeToContents)
    if stretch is not None:
        h.setSectionResizeMode(stretch, QHeaderView.Stretch)
    if not mono:
        t.setStyleSheet("QTableWidget { font-family: Inter, 'Segoe UI', sans-serif; }")
    return t


def fill(t, rows, tones=None, tone_cols=None):
    """tones[r] colours row r ('ok', 'warn', 'bad'); tone_cols limits it to those columns."""
    t.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, v in enumerate(row):
            it = QTableWidgetItem("" if v is None else str(v))
            it.setToolTip(it.text() if len(it.text()) > 30 else "")
            if tones and tones[r] and (tone_cols is None or c in tone_cols):
                from PySide6.QtGui import QColor
                it.setForeground(QColor(StatTile.TONES[tones[r]]))
            t.setItem(r, c, it)
    t.resizeRowsToContents()


def kv_grid(pairs=()):
    """A two-column grid of selectable label/value rows; returns (widget, setter)."""
    w = QWidget(); g = QGridLayout(w); g.setContentsMargins(0, 0, 0, 0)
    g.setHorizontalSpacing(18); g.setVerticalSpacing(7)
    g.setColumnStretch(1, 1)

    def setp(rows):
        while g.count():
            wdg = g.takeAt(0).widget()
            if wdg:
                wdg.setParent(None)              # gone now, not at the next event loop
                wdg.deleteLater()
        for i, (k, v) in enumerate(rows):
            a = QLabel(k); a.setObjectName("Muted")
            b = QLabel("–" if v in (None, "") else str(v)); b.setWordWrap(True)
            b.setTextInteractionFlags(Qt.TextSelectableByMouse)
            g.addWidget(a, i, 0, Qt.AlignTop); g.addWidget(b, i, 1)
    setp(pairs)
    return w, setp


def scroll(widget):
    s = QScrollArea(); s.setWidgetResizable(True); s.setWidget(widget); s.setFrameShape(QFrame.NoFrame)
    return s


def set_banner(b, text, warn=False):
    """Change a banner's text and colour (re-polishes the style)."""
    b.setText(text)
    b.setVisible(bool(text))
    name = "BannerWarn" if warn else "Banner"
    if b.objectName() != name:
        b.setObjectName(name)
        b.style().unpolish(b); b.style().polish(b)


def human(n):
    if n is None:
        return "–"
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "bytes" else ("%.1f %s" % (n, unit))
        n /= 1024.0

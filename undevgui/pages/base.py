from PySide6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QLabel
from ..widgets import scroll


class Page(QWidget):
    title = ""
    scrollable = False

    def __init__(self, win):
        super().__init__()
        self.win, self.state = win, win.state
        outer = QVBoxLayout(self); outer.setContentsMargins(0, 0, 0, 0)
        body = QWidget()
        self.lay = QVBoxLayout(body)
        self.lay.setContentsMargins(28, 24, 28, 24)
        self.lay.setSpacing(16)
        outer.addWidget(scroll(body) if self.scrollable else body)
        self.header = QHBoxLayout()
        t = QLabel(self.title); t.setObjectName("PageTitle")
        self.header.addWidget(t, 1)
        self.lay.addLayout(self.header)

    def refresh(self):
        """Called when the page is shown or the NDEV's state changes."""

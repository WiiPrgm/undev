from .base import Page
from ..widgets import button


class LogPage(Page):
    title = "Log"

    def __init__(self, win):
        super().__init__(win)
        self.header.addWidget(button("Clear", fn=lambda: self.state.log_widget.clear()))
        self.lay.addWidget(self.state.log_widget, 1)

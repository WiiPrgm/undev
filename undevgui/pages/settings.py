import os
from PySide6.QtWidgets import QFormLayout, QCheckBox, QComboBox, QHBoxLayout
from .base import Page
from ..widgets import Card, PathRow, muted, section, button
import undev


class SettingsPage(Page):
    title = "Settings"
    scrollable = True

    def __init__(self, win):
        super().__init__(win)
        s = win.settings
        self.lay.addWidget(muted("Saved in %s" % os.path.normpath(s.fileName())))

        c = Card(pad=20, spacing=12)
        c.lay.addWidget(section("Folders"))
        f = QFormLayout(); f.setSpacing(12); f.setHorizontalSpacing(18)
        self.ndev = PathRow("Automatic: undev's folder, then the folder above it", mode="dir",
                            on_change=lambda v: (self._set("paths/ndev", v, rescan=True),
                                                 undev.RVM_TABLE_DIRS.__setitem__(slice(None), self.win.search_dirs())))
        self.ndev.set(win.setting("paths/ndev", ""))
        self.games = PathRow("undev's folder (default): %s" % undev.SCRIPT_DIR, mode="dir",
                             on_change=lambda v: self.win.set_games_folder(v))
        self.games.set(win.setting("paths/games", ""))
        f.addRow("NDEV folder", self.ndev)
        f.addRow("", muted("The folder that holds Nintendo's NDEV-20100303 (and optionally the Revolution SDK)."))
        gh = QHBoxLayout(); gh.addWidget(self.games, 1)
        gh.addWidget(button("Use undev's folder", fn=lambda: self.win.set_games_folder("")))
        f.addRow("Games folder", gh)
        f.addRow("", muted("The game library looks through this folder and its subfolders for .rpf, .rvm, .dlf, "
                           ".iso and .wbfs discs (unpacked games keep their .dlf next to sys/ and files/)."))
        self.key = PathRow("Automatic: next to the disc, the games folder, undev's folder", mode="open",
                           filt="Key files (keys.bin otp.bin *key*.bin);;All files (*)",
                           on_change=lambda v: self._set("retail/key_file", v))
        self.key.set(win.setting("retail/key_file", ""))
        f.addRow("Wii common key", self.key)
        f.addRow("", muted("Only needed to convert retail discs, and never included with undev: keys.bin from a "
                           "BootMii NAND backup, otp.bin, or a 16-byte common-key.bin."))
        self.devkey = PathRow("Automatic: debug_common_key.bin (or keys.bin) in the same places",
                              mode="open", filt="Key files (*keys.bin *otp.bin *key*.bin);;All files (*)",
                              on_change=lambda v: self._set("dev/key_file", v))
        self.devkey.set(win.setting("dev/key_file", ""))
        f.addRow("Dev common key", self.devkey)
        f.addRow("", muted("Only needed to see the file names of dev discs whose game partition is encrypted (an "
                           ".rvm, say) in the Disc access monitor; serving doesn't need it. debug_common_key.bin: "
                           "the 16-byte key, or keys.bin from a BootMii backup of your NDEV's NAND, renamed. Never "
                           "included with undev."))
        c.lay.addLayout(f)
        self.lay.addWidget(c)

        n = Card(pad=20, spacing=12)
        n.lay.addWidget(section("NDEV"))
        self.auto = self._check("Boot the NDEV when undev starts (keeps looking for 30 s)", "ndev/auto_boot", True)
        n.lay.addWidget(self.auto)
        h = QHBoxLayout()
        self.fpga = QComboBox(); self.fpga.addItems(["2009 (64-bit driver, default)", "2007 (32-bit driver)"])
        self.fpga.setCurrentIndex(0 if win.setting("ndev/di_fpga", "2009") == "2009" else 1)
        self.fpga.currentIndexChanged.connect(lambda i: self._set("ndev/di_fpga", "2009" if i == 0 else "2007", rescan=True))
        h.addWidget(muted("DI FPGA bitstream")); h.addWidget(self.fpga); h.addStretch(1)
        n.lay.addLayout(h)
        n.lay.addWidget(muted("Nintendo shipped two DI FPGA designs. Both boot games; 2009 is what the newest driver loads."))
        n.lay.addWidget(self._check("Patch EXI TO USB's program for debug output", "ndev/exi_patch", True,
                                    "Makes EXI TO USB connect at startup and keep what its UART receives "
                                    "(the console's OSReport text) for the Debug output page. In RAM only; "
                                    "a power cycle undoes it. Takes effect the next time the NDEV boots."))
        self.lay.addWidget(n)

        d = Card(pad=20, spacing=12)
        d.lay.addWidget(section("Disc drive"))
        d.lay.addWidget(self._check("Reset the console after loading a disc", "drive/reset_after", True))
        d.lay.addWidget(self._check("Log every drive command (slower)", "drive/verbose", False))
        self.lay.addWidget(d)

        w = Card(pad=20, spacing=12)
        w.lay.addWidget(section("Window"))
        w.lay.addWidget(self._check("Windows: ask for administrator rights when undev starts", "windows/elevate", True,
                                    "Needed to put WinUSB back on the NDEV's chips after they reconnect. "
                                    "Without it, Windows asks each time."))
        w.lay.addWidget(self._check("Hide the proposed (mockup) pages", "ui/hide_mockups", False,
                                    "Takes effect the next time undev starts."))
        self.lay.addWidget(w)
        self.lay.addStretch(1)

    def _check(self, text, key, default, tip=None):
        cb = QCheckBox(text)
        cb.setChecked(self.win.setting(key, default, type=bool))
        cb.toggled.connect(lambda v: self._set(key, v))
        if tip:
            cb.setToolTip(tip)
        return cb

    def _set(self, key, value, rescan=False):
        self.win.settings.setValue(key, value)
        self.win.settings.sync()
        self.win.log("[settings] %s = %s" % (key, value))
        if rescan:
            self.win.state.fw = self.win.make_firmware_store()
            self.win.pages[self.win.page_labels.index("NDEV software")].rescan()

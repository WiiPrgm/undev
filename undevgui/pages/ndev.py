from PySide6.QtWidgets import QGridLayout, QHBoxLayout
from .base import Page
from ..widgets import Card, StatTile, banner, button, muted, section, table, fill, set_banner
from ..controller import KINDS

ROLE = {"DI TO USB": "disc drive", "Mr. EXI": "EXI FPGA, reset", "EXI TO USB": "debug output (optional)"}


class NdevPage(Page):
    title = "NDEV"

    def __init__(self, win):
        super().__init__(win)
        self.boot_btn = button("Boot NDEV", "Primary", lambda: win.auto_boot(),
                               "Load the USB chip programs and FPGAs (skips what's already loaded)")
        self.header.addWidget(button("Re-check", fn=lambda: win.refresh_status()))
        self.header.addWidget(button("Reload FPGAs", fn=lambda: win.auto_boot(force_fpga=True),
                                     tip="Load both FPGAs again even if they report 'configured'"))
        self.header.addWidget(button("Reset console", fn=win.reset_console,
                                     tip="Hard-reset the console through Mr. EXI (like ODEM's Reset)"))
        self.header.addWidget(self.boot_btn)
        self.banner = banner("")
        self.lay.addWidget(self.banner)

        g = QGridLayout(); g.setSpacing(12)
        self.tiles = {k: StatTile(k) for k in KINDS}
        self.t_di = StatTile("DI FPGA"); self.t_exi = StatTile("EXI FPGA")
        for i, t in enumerate([self.tiles[k] for k in KINDS] + [self.t_di, self.t_exi]):
            g.addWidget(t, 0, i)
        self.lay.addLayout(g)

        row = QHBoxLayout(); row.setSpacing(16)
        chips = Card(pad=18)
        chips.lay.addWidget(section("USB chips"))
        self.table = table(["Chip", "Role", "Program", "FPGA", "Serial"], stretch=1, mono=False)
        chips.lay.addWidget(self.table, 1)
        chips.lay.addWidget(muted("Each chip boots with Nintendo's USB ID and reconnects about 1.5 s after "
                                  "undev loads its program. undev reads the programs and FPGA bitstreams "
                                  "from your NDEV folder and checks them against known checksums."))
        row.addWidget(chips, 3)
        how = Card(pad=18)
        how.lay.addWidget(section("Booting"))
        how.lay.addWidget(muted("undev boots the NDEV when it starts. If the NDEV was off, it keeps looking "
                                "for 30 seconds; after that use Connect in the sidebar or Boot NDEV here.\n\n"
                                "The console boots with two ports connected: DI TO USB and Mr. EXI. "
                                "EXI TO USB only carries debug output.\n\n"
                                "Windows: the chips get Windows' built-in WinUSB driver. Windows drops it "
                                "whenever a chip reconnects, so undev puts it back (that's why it asks for "
                                "administrator rights)."))
        how.lay.addStretch(1)
        row.addWidget(how, 2)
        self.lay.addLayout(row, 1)
        self.refresh()

    def refresh(self):
        st, phase = self.state.status, self.state.phase
        busy = phase in ("waiting", "booting")
        self.boot_btn.setEnabled(not busy and not self.state.serving)
        self.boot_btn.setText({"waiting": "Looking…", "booting": "Booting…"}.get(phase, "Boot NDEV"))
        msg = {"idle": "Not connected yet.", "waiting": "Looking for the NDEV on USB…",
               "booting": "Booting: loading the USB chip programs and FPGAs. Progress is in the Log.",
               "ready": "The NDEV is ready. Load a game on the Disc drive page.",
               "failed": "The NDEV isn't fully booted. Check the table below and the Log, then Boot NDEV again.",
               "none": "No NDEV found. Turn it on with DI TO USB and Mr. EXI connected, then click Boot NDEV."}
        set_banner(self.banner, msg.get(phase, ""), warn=phase not in ("ready", "waiting", "booting", "idle"))
        rows, tones = [], []
        for k in KINDS:
            r = st.get(k)
            t = self.tiles[k]
            if not r:
                t.set("Not connected", ROLE[k], "muted" if k == "EXI TO USB" else ("bad" if st else "muted"))
                rows.append((k, ROLE[k], "not connected", "–", "–")); tones.append(None)
                continue
            prog = "running" if r.get("running") else "not loaded"
            ver = ("HW rev %s" if k == "DI TO USB" else "v%s") % r.get("fpga_ver")
            fpga = "–" if k == "EXI TO USB" else (ver if r.get("fpga") else
                                                  ("not loaded" if r.get("running") else "–"))
            ok = r.get("running") and (k == "EXI TO USB" or r.get("fpga"))
            t.set("Ready" if ok else ("Program running" if r.get("running") else "No program"),
                  "%s · rev %04X" % (r.get("where", ""), r.get("bcd", 0)),
                  "ok" if ok else ("muted" if k == "EXI TO USB" else "warn"))
            rows.append((k, ROLE[k], prog, fpga, r.get("serial") or "–"))
            tones.append("ok" if ok else ("warn" if k != "EXI TO USB" else None))
        fill(self.table, rows, tones, tone_cols=(2, 3))
        for tile, k in ((self.t_di, "DI TO USB"), (self.t_exi, "Mr. EXI")):
            r = st.get(k, {})
            if r.get("fpga") and k == "DI TO USB":
                tile.set("HW rev %s" % r.get("fpga_ver"), "hardware revision · loaded", "ok")
            elif r.get("fpga"):
                tile.set("v%s" % r.get("fpga_ver"), "configured (DONE)", "ok")
            elif r.get("running"):
                tile.set("Not loaded", "via %s" % k, "warn")
            else:
                tile.set("–", "via %s" % k, "muted")

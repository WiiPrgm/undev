"""Network hub: find the undev hubs on the network (a Raspberry Pi next to an NDEV) and use one."""
import os
import threading
import time
from PySide6.QtCore import QObject, QTimer, Signal, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (QHBoxLayout, QVBoxLayout, QInputDialog, QLineEdit, QPlainTextEdit, QFileDialog,
                               QPushButton, QSplitter, QWidget)
from .base import Page
from ..widgets import Card, banner, button, section, muted, table, fill, set_banner, human
from ..jobs import background, run_job


class _Relay(QObject):
    got = Signal(object, object)          # (kind, value) from worker threads


class NetworkPage(Page):
    title = "Network hub"

    def __init__(self, win):
        super().__init__(win)
        self.client = None
        self.hubs = []
        self.passwords = {}
        self.games = []
        self.log_next = 0
        self.polling = False
        self.local_img = None
        self.local_path = None              # a disc served from this PC through the hub
        self.feed = None                    # undevlib.hub.HubDrive for the disc access monitor
        self.address = None                 # (host, port) of the connected hub
        self.status = None
        self.relay = _Relay()
        self.relay.got.connect(self._got)
        self.header.addWidget(button("Find hubs", fn=self.find, tip="Ask the local network which hubs are there"))
        self.header.addWidget(button("Add address…", fn=self.add_address,
                                     tip="A hub's name or address, e.g. raspberrypi.local or 192.168.1.77:2626"))
        self.result = banner(""); self.result.hide()
        self.lay.addWidget(self.result)
        self.lay.addWidget(muted("A computer next to the NDEV (a Raspberry Pi works) runs  python3 undev.py hub  "
                                 "and shares the NDEV: serve the games in its folder, or a disc that stays on this PC "
                                 "(the hub reads it over the network as the console asks for it), and use the drive "
                                 "controls from here."))

        found = Card(pad=18, spacing=10)
        found.lay.addWidget(section("Hubs"))
        self.hub_table = table(["Name", "Address", "NDEV", "Serving", "Password", "Found by"], stretch=0, mono=False)
        self.hub_table.setMaximumHeight(170)
        self.hub_table.doubleClicked.connect(lambda *_: self.connect_selected())
        found.lay.addWidget(self.hub_table)
        h = QHBoxLayout()
        self.b_connect = button("Connect", "Primary", self.connect_selected)
        self.b_disconnect = button("Disconnect", fn=self.disconnect)
        h.addWidget(self.b_connect); h.addWidget(self.b_disconnect); h.addStretch(1)
        found.lay.addLayout(h)
        self.lay.addWidget(found)

        self.panel = QWidget()
        pv = QVBoxLayout(self.panel); pv.setContentsMargins(0, 0, 0, 0); pv.setSpacing(14)
        st = Card(pad=18, spacing=8)
        self.hub_title = section("Not connected")
        st.lay.addWidget(self.hub_title)
        self.hub_state = muted("")
        st.lay.addWidget(self.hub_state)
        row = QHBoxLayout(); row.setSpacing(8)
        self.drive_btns = {}
        for key, label, tip in (("eject_load", "Eject / Load", "Open or close the drive cover"),
                                ("retry", "Retry errors", "Every read fails with 'unrecovered read error'"),
                                ("fatal", "Fatal errors", "Reads and seeks fail with 'motor stopped'"),
                                ("pause", "Pause", "The console waits for disc data"),
                                ("real_speed", "Real speed", "Reads take as long as on a real drive")):
            b = QPushButton(label); b.setToolTip(tip); b.setCursor(Qt.PointingHandCursor)
            b.setCheckable(key != "eject_load")
            b.clicked.connect(lambda _c=False, k=key: self.drive(k))
            self.drive_btns[key] = b
            row.addWidget(b)
        row.addStretch(1)
        self.b_stop = button("Stop", fn=self.stop_serving, tip="Stop serving (the drive is empty)")
        row.addWidget(self.b_stop)
        st.lay.addLayout(row)
        row2 = QHBoxLayout(); row2.setSpacing(8)
        self.b_reset = button("Reset", fn=lambda: self.call("reset", console=False), tip="ODEM's Reset")
        self.b_creset = button("Console reset", fn=lambda: self.call("reset", console=True),
                               tip="ODEM's Console reset (like the console's own Reset button)")
        self.b_boot = button("Boot NDEV", fn=self.boot, tip="Load the NDEV's USB chip programs and FPGAs on the hub")
        for b in (self.b_reset, self.b_creset, self.b_boot):
            row2.addWidget(b)
        row2.addStretch(1)
        st.lay.addLayout(row2)
        pv.addWidget(st)

        split = QSplitter(Qt.Horizontal)
        gc = Card(pad=18, spacing=10)
        gc.lay.addWidget(section("Games on the hub"))
        self.game_table = table(["Game", "ID", "Type"], stretch=0, mono=False)
        self.game_table.doubleClicked.connect(lambda *_: self.serve_selected())
        gc.lay.addWidget(self.game_table, 1)
        gh = QHBoxLayout(); gh.setSpacing(8)
        gh.addWidget(button("Serve", "Primary", self.serve_selected))
        gh.addWidget(button("Change to this disc", fn=self.swap_selected,
                            tip="Eject, put this disc in and close the cover (two-disc games)"))
        gh.addStretch(1)
        gc.lay.addLayout(gh)
        gh2 = QHBoxLayout(); gh2.setSpacing(8)
        gh2.addWidget(button("Serve from this PC…", fn=self.serve_local,
                             tip="The disc stays here; the hub reads it over the network as the console asks"))
        gh2.addWidget(button("Send to hub…", fn=self.send, tip="Copy a disc image into the hub's games folder"))
        gh2.addWidget(button("Refresh", fn=self.refresh_games))
        gh2.addStretch(1)
        gc.lay.addLayout(gh2)
        split.addWidget(gc)
        lc = Card(pad=18, spacing=10)
        lc.lay.addWidget(section("Hub log"))
        self.log_view = QPlainTextEdit(); self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(3000)
        lc.lay.addWidget(self.log_view, 1)
        split.addWidget(lc)
        split.setSizes([520, 480])
        pv.addWidget(split, 1)
        self.lay.addWidget(self.panel, 1)

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.poll)
        self.searched = False
        self._update()

    # ---------------------------------------------------------------- finding
    def refresh(self):
        if not self.searched:
            self.searched = True
            self.find()

    def _saved(self):
        v = self.win.setting("hub/addresses", "")
        return [a for a in (v or "").split("|") if a]

    def find(self):
        set_banner(self.result, "Looking for hubs…")
        saved = self._saved()

        def work(job):
            from undevlib import hub
            found = hub.discover(timeout=1.2)
            have = {(h["host"], h["port"]) for h in found}
            for a in saved:
                try:
                    host, port = hub.parse_address(a)
                except Exception:
                    continue
                if any(h.get("typed") == a for h in found):
                    continue
                rec = {"name": a, "host": host, "port": port, "via": "address", "typed": a}
                try:
                    rec.update(hub.probe(host, port, timeout=2))
                except (hub.HubError, OSError, ValueError) as e:
                    rec["error"] = str(e)
                if (rec["host"], rec["port"]) not in have:
                    found.append(rec)
            return found
        background(self.win, work, self._found, on_fail=lambda e: set_banner(self.result, e, warn=True), log=False)

    def _found(self, hubs):
        self.hubs = hubs
        rows = []
        for h in hubs:
            rows.append((h.get("name"), "%s:%d" % (h["host"], h["port"]),
                         "unreachable" if h.get("error") else "ready" if h.get("booted") else
                         ("not booted" if "booted" in h else "?"),
                         h.get("serving") or "–", "yes" if h.get("auth") else "no", h.get("via")))
        fill(self.hub_table, rows)
        if hubs:
            self.hub_table.selectRow(0)
        set_banner(self.result, "" if hubs else
                   "No hubs answered. Start one next to the NDEV with  python3 undev.py hub , or add its address "
                   "(a hub on another network doesn't answer broadcasts).")

    def add_address(self):
        a, ok = QInputDialog.getText(self, "Add a hub", "Name or address (host or host:port):")
        if not ok or not a.strip():
            return
        saved = self._saved()
        if a.strip() not in saved:
            saved.append(a.strip())
            self.win.settings.setValue("hub/addresses", "|".join(saved))
        self.find()

    # ---------------------------------------------------------------- connection
    def connect_selected(self):
        r = self.hub_table.currentRow()
        if not (0 <= r < len(self.hubs)):
            self.win.alert("Network hub", "Choose a hub first (Find hubs, or Add address…).")
            return
        h = self.hubs[r]
        key = (h["host"], h["port"])
        pw = self.passwords.get(key)
        if h.get("auth") and pw is None:
            pw, ok = QInputDialog.getText(self, "Hub password", "Password for %s:" % h.get("name"),
                                          QLineEdit.Password)
            if not ok:
                return
        self.disconnect()

        def work(job):
            from undevlib import hub
            return hub.HubClient(h["host"], h["port"], password=pw or None, timeout=5)

        def done(c):
            self.client = c
            self.address = key
            self.passwords[key] = pw
            self.log_next = 0
            self.log_view.clear()
            self.win.log("[hub] connected to %s (%s:%d)" % (c.name, h["host"], h["port"]))
            self.refresh_games()
            self.poll()
            self.timer.start()
            self._update()

        def failed(e):
            self.passwords.pop(key, None)
            set_banner(self.result, "Couldn't connect to %s: %s" % (h.get("name"), e.split("\n")[0]), warn=True)
        background(self.win, work, done, on_fail=failed, log=False)

    def disconnect(self):
        self.timer.stop()
        c, self.client = self.client, None
        self.local_img = self.local_path = None
        self.feed = self.status = None
        self.state.remote_drive = None
        if c:
            try:
                c.close()
            except Exception:
                pass
            self.win.log("[hub] disconnected from %s" % c.name)
        self._update()

    # ---------------------------------------------------------------- polling
    def poll(self):
        c = self.client
        if not c or self.polling:
            return
        if c.closed:
            set_banner(self.result, "The connection to %s closed." % c.name, warn=True)
            self.disconnect()
            return
        self.polling = True
        since = self.log_next
        feed = self.feed

        def run():
            try:
                st = c.call("status", timeout=5)
                lg = c.call("log", timeout=5, since=since)
                ev = None
                if st.get("serving"):                 # the disc access monitor's reads
                    try:
                        ev = c.events(since=feed.next if feed else 0, session=feed.session if feed else None)
                    except Exception:
                        ev = None                     # an older hub without "events"
                self.relay.got.emit("status", (c, st, lg, ev))
            except Exception as e:
                self.relay.got.emit("poll_failed", (c, str(e)))
        threading.Thread(target=run, daemon=True).start()

    def _got(self, kind, value):
        if kind == "status":
            c, st, lg, ev = value
            self.polling = False
            if c is not self.client:
                return
            self.status = st
            self._feed(c, st, ev)
            for _n, t, line in lg["lines"]:
                self.log_view.appendPlainText(time.strftime("%H:%M:%S  ", time.localtime(t)) + line)
            if lg["lines"]:
                self.log_view.moveCursor(QTextCursor.End)
            self.log_next = lg["next"]
            self._show_status(st)
        elif kind == "poll_failed":
            self.polling = False

    def _feed(self, c, st, ev):
        """Keep the disc access monitor's view of the hub's disc (state.remote_drive) current."""
        from undevlib.hub import HubDrive
        if not st.get("serving") or not ev or not ev.get("serving"):
            self.feed = None
            self.state.remote_drive = None
            return
        if self.feed is None or self.feed.session != ev["session"] or self.feed.client is not c:
            mine = (st["serving"] or {}).get("mine")
            self.feed = HubDrive(c, ev["session"], self.local_img if mine else None)
        self.feed.feed(ev)
        self.state.remote_drive = self.feed
        if len(ev.get("events") or ()) >= 5000:        # behind: catch up sooner than the next second
            QTimer.singleShot(150, self.poll)

    def hub_label(self):
        """'name (host:port)' of the connected hub, or None."""
        c = self.client
        if not c or c.closed:
            return None
        return "%s (%s:%d)" % (c.name, self.address[0], self.address[1]) if self.address else c.name

    def served_disc(self):
        """What the debug page needs for symbols: ('local', path) for a disc served from this PC,
        ('hub', name) for a game in the hub's folder, or None."""
        s = (self.status or {}).get("serving") if self.client else None
        if not s:
            return None
        if s.get("mine") and self.local_path:
            return ("local", self.local_path)
        if not s.get("remote"):
            return ("hub", s.get("disc") or s["name"])
        return None

    def _show_status(self, st):
        s = st.get("serving")
        nd = "booting" if st.get("booting") else "ready" if st.get("booted") else "not booted"
        self.hub_title.setText("%s · undev %s" % (st["name"], st["version"]))
        if s:
            sp = s.get("speed")
            txt = "Serving %s (%s · %s)%s. Cover %s · %d reads · %s%s%s%s%s" % (
                s["name"], s["game_id"], s["title"], " from this PC" if s.get("mine") else
                (" from %s" % s["remote"] if s["remote"] else ""), s["cover"], s["reads"], human(s["bytes"]),
                " · %.1f MB/s" % (sp / 1e6) if sp else "", " · streaming audio" if s.get("streaming") else "",
                " · paused" if s["paused"] else "", " · disc errors: %s" % s["errors"] if s["errors"] else "")
        else:
            txt = "Nothing served. "
        txt += "\nNDEV %s · games in %s · %d client(s)" % (nd, st["games_folder"], len(st.get("clients", [])))
        if self.address:
            txt += "\nFrom a phone or any browser: http://%s:%d/" % self.address
        self.hub_state.setText(txt)
        b = self.drive_btns
        for k, on in (("retry", s and s["errors"] == "retry"), ("fatal", s and s["errors"] == "fatal"),
                      ("pause", s and s["paused"]), ("real_speed", s and s["real_speed"])):
            b[k].setChecked(bool(on))
        for x in b.values():
            x.setEnabled(bool(s))
        self.b_stop.setEnabled(bool(s))
        self.b_boot.setEnabled(not st.get("booted") and not st.get("booting"))
        r = self.hub_table.currentRow()
        if 0 <= r < self.hub_table.rowCount() and self.hub_table.item(r, 2):
            self.hub_table.item(r, 0).setText(st["name"])
            self.hub_table.item(r, 2).setText(nd)
            self.hub_table.item(r, 3).setText(s["name"] if s else "–")

    def _update(self):
        on = self.client is not None
        self.panel.setEnabled(on)
        self.b_disconnect.setEnabled(on)
        if not on:
            self.hub_title.setText("Not connected")
            self.hub_state.setText("Connect to a hub to use its NDEV.")

    # ---------------------------------------------------------------- actions
    def call(self, op, done=None, **args):
        c = self.client
        if not c:
            return

        def work(job):
            return c.call(op, **args)

        def ok(r):
            if done:
                done(r)
            self.poll()
        background(self.win, work, ok, on_fail=lambda e: self.win.alert("Network hub", e.split("\n")[0]), log=False)

    def drive(self, key):
        s = (getattr(self, "status", None) or {}).get("serving") or {}
        if key == "eject_load":
            self.call("drive", action="eject_load")
        elif key in ("retry", "fatal"):
            self.call("drive", action="errors", mode=None if s.get("errors") == key else key)
        elif key == "pause":
            self.call("drive", action="pause", on=not s.get("paused"))
        elif key == "real_speed":
            self.call("drive", action="real_speed", on=not s.get("real_speed"))

    def stop_serving(self):
        self.call("stop")

    def boot(self):
        self.call("boot")

    def refresh_games(self):
        c = self.client
        if not c:
            return

        def work(job):
            return c.games()

        def done(g):
            self.games = g["games"]
            fill(self.game_table, [(x["name"], x.get("game_id") or "", (x.get("type") or x["kind"]) +
                                    (" · convert it first" if x.get("retail") else "")) for x in self.games])
            if g.get("note"):
                set_banner(self.result, g["note"], warn=True)
        background(self.win, work, done, on_fail=lambda e: self.win.alert("Network hub", e.split("\n")[0]), log=False)

    def _selected_game(self):
        r = self.game_table.currentRow()
        if not (0 <= r < len(self.games)):
            self.win.alert("Network hub", "Choose a game on the hub first.")
            return None
        return self.games[r]["name"]

    def serve_selected(self):
        n = self._selected_game()
        if n:
            self.call("serve", name=n, real_speed=self.win.setting("drive/real_speed", False, type=bool),
                      reset=self.win.setting("drive/reset_after", True, type=bool))

    def swap_selected(self):
        n = self._selected_game()
        if n:
            self.call("drive", action="swap", name=n)

    def serve_local(self):
        c = self.client
        if not c:
            return
        p, _ = QFileDialog.getOpenFileName(self, "Serve from this PC", self.win.games_folder(),
                                           "Discs (*.rpf *.dlf *.rvm *.gcm *.iso *.wbfs);;All files (*)")
        if not p:
            return
        import undev
        make = self.win.pages[self.win.page_labels.index("Make DLF / RPF / RVM")]
        if not make.master._can_open(p):
            return
        try:
            img = undev.open_image(p)
        except Exception as e:
            self.win.alert("Serve from this PC", str(e))
            return
        info = None
        try:
            from undevlib.discbuild import image_info
            info = image_info(p)
        except Exception:
            pass
        if info and info.get("retail"):
            self.win.alert("Serve from this PC", "That's a retail disc: convert it first (Game library → Convert…).")
            return
        self.local_img = img
        self.local_path = p
        lock = threading.Lock()

        def read(off, n):
            with lock:
                return img.read(off, n)[0]
        name = os.path.basename(p)
        c.reader = read
        self.call("serve", name=name, remote=True, size=img.size,
                  real_speed=self.win.setting("drive/real_speed", False, type=bool),
                  reset=self.win.setting("drive/reset_after", True, type=bool))
        self.win.log("[hub] serving %s from this PC through %s" % (name, c.name))

    def send(self):
        c = self.client
        if not c:
            return
        p, _ = QFileDialog.getOpenFileName(self, "Send to hub", self.win.games_folder(),
                                           "Disc images (*.rpf *.rvm *.gcm *.iso *.wbfs)")
        if not p:
            return
        name = os.path.basename(p)
        overwrite = any(g["name"] == name for g in self.games)

        def work(job):
            return c.upload(p, progress=lambda d, t: job.progress.emit(d, t, "Sending"),
                            cancel=lambda: job.cancel, overwrite=overwrite)

        def done(n):
            set_banner(self.result, "The hub has %s now." % n)
            self.refresh_games()
        run_job(self.win, "Sending %s to %s" % (name, c.name), work, done)

"""The network hub (undevlib/hub.py, undev.py hub / find / remote).

python3 test_hub.py

A hub runs on this computer (a free port, localhost) in front of a simulated NDEV (the same
DI bridge model as test_undev_mock.py), and clients connect to it over TCP: discovery,
passwords, the game list, serving a game from the hub's folder and a disc that stays on the
client (the console's reads travel over the network), the drive controls, resets, sending
a disc image, names that point outside the games folder, a client that disconnects while
the hub serves its disc, the log, and the undev.py remote command. Also what the console does
with the disc (the monitor's events, the disc map, symbols, debug output), the web page on the
same port, and hub --install against a scratch folder. Needs no NDEV and no Nintendo files.
"""
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import test_undev_mock as tm       # noqa: E402
tm.install_usb_stub()
import undev                       # noqa: E402
import test_discbuild as td        # noqa: E402
import test_symbols as tsym        # noqa: E402
from undevlib import discbuild as db, hub, hubinstall   # noqa: E402

PASSED = []


def check(cond, what):
    if not cond:
        print("FAIL " + what)
        sys.exit(1)
    PASSED.append(what)
    print("  ok  " + what)


def wait(cond, sec=5.0):
    end = time.monotonic() + sec
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


class LockedFake(tm.FakeDIBridge):
    """The DI bridge model, safe to drive from this thread while the hub's drive loop runs in
    another (its registers are read-modify-write, unlike the real bridge's)."""

    def __init__(self):
        super().__init__()
        self.mu = threading.RLock()

    def write(self, *a, **k):
        with self.mu:
            return super().write(*a, **k)

    def read(self, *a, **k):
        with self.mu:
            return super().read(*a, **k)

    def ctrl_transfer(self, *a, **k):
        with self.mu:
            return super().ctrl_transfer(*a, **k)

    def console_command(self, cmd12):
        with self.mu:
            super().console_command(cmd12)

    def console_reset(self):
        with self.mu:
            super().console_reset()

    def take(self, n):
        with self.mu:
            return super().take(n)

    def clear_fifo(self):
        with self.mu:
            self.fifo.clear()


class FakeNdev:
    def __init__(self, fake):
        self.fake, self.resets, self.boots = fake, [], 0
        self.ready = False

    def boot(self, log):
        self.boots += 1
        self.ready = True
        log("[boot] simulated NDEV ready")
        return True

    def status(self, serving):
        return {"found": True, "ready": self.ready or serving, "chips": {"DI TO USB": {"running": True}}}

    def open_di(self):
        di = undev.DIBridge(self.fake)
        di.open()
        return di

    def reset(self, console, log):
        self.resets.append(console)
        log("[reset] simulated")

    # debug output: the console prints a line now and then
    def open_console(self):
        self.console_opens = getattr(self, "console_opens", 0) + 1
        out = [b"OSReport: hello from the console\r", b"second line \xe2\x9c\x93\r"]
        return undev._ConsoleSource(lambda: out.pop(0) if out else b"", lambda: None, "EXI TO USB (simulated)")

    def peek(self):
        return [("EXI TO USB ring (index 3)", b"abc")]


def web(port, method, path, body=None, cookie=None, xundev=True):
    """(status, headers, body) of one HTTP request to the hub's port."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {}
    if body is not None:
        h["Content-Type"] = "application/json"
        if xundev:
            h["X-Undev"] = "1"
    if cookie:
        h["Cookie"] = cookie
    conn.request(method, path, json.dumps(body) if body is not None else None, h)
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, data


def console_read(fake, off, n, disc_id=False):
    """The console reads n bytes at off (or the disc ID); returns what the drive sends."""
    fake.clear_fifo()
    fake.console_command(tm.cmd(0xA8, off, n, sub=0x40 if disc_id else 0))
    if not wait(lambda: len(fake.fifo) >= n, 10):
        return None
    return fake.take(n)


def main():
    tmp = tempfile.mkdtemp(prefix="undev_hub_")
    games = os.path.join(tmp, "games")
    os.makedirs(games)
    lines = []
    h = None
    try:
        root = os.path.join(tmp, "src", "game")
        td.make_folder(root)
        lay = db.make_layout(db.load_game_folder(root), db.BuildSettings(keep_boot_id=True, outer=False))
        rpf = os.path.join(games, "Game.rpf")
        db.write_rpf(lay, rpf)
        with open(os.path.join(games, "Game.map"), "w") as f:
            f.write(tsym.CW_MAP)
        rpf_img = undev.open_image(rpf)
        local, disc = tm.big_disc(size=0x400000)

        fake = LockedFake()
        nd = FakeNdev(fake)
        h = hub.Hub(games, nd, name="Test hub", password="pw-123", port=0, host="127.0.0.1",
                    version=undev.UNDEV_VERSION, out=lines.append)
        h.start(boot=True)
        check(wait(lambda: h.booted) and nd.boots == 1, "the hub starts, boots the NDEV and listens")
        found = hub.discover(timeout=0.5, targets=["127.0.0.1"], port=h.port)
        mine = [f for f in found if f["port"] == h.port]
        check(len(mine) == 1 and mine[0]["name"] == "Test hub" and mine[0]["auth"] and mine[0]["booted"],
              "discovery: the hub answers with its name, port and that it needs a password")
        for pw, why in ((None, "needs a password"), ("nope", "refused")):
            try:
                hub.HubClient("127.0.0.1", h.port, password=pw)
                ok = False
            except hub.HubError as e:
                ok = why in str(e)
            check(ok, "a client without the right password is turned away (%s)" % why)

        c = hub.HubClient("127.0.0.1", h.port, password="pw-123")
        st = c.status()
        check(st["name"] == "Test hub" and st["booted"] and st["serving"] is None and len(st["clients"]) == 1,
              "status: the hub's name, a booted NDEV, nothing served, one client")
        g = c.games()["games"]
        check([(x["name"], x["game_id"]) for x in g] == [("Game.rpf", "RTSTZZ")], "the hub lists its games")

        c.serve("Game.rpf")
        check(wait(lambda: (c.status().get("serving") or {}).get("name") == "Game.rpf") and nd.resets == [False],
              "serving a game from the hub's folder resets the console")
        got = console_read(fake, 0, 0x20, disc_id=True)
        check(got == rpf_img.read(0, 0x20)[0], "the console reads the disc ID through the hub")
        got = console_read(fake, 0x840000, 0x8000)
        check(got == rpf_img.read(0x840000, 0x8000)[0], "and the game's data")

        # what the console does with the disc, for the client's monitor and debug output
        ev = c.events()
        reads = [e for e in ev["events"] if e[2] == "read"]
        check(ev["serving"] and [(e[3], e[4]) for e in reads][:2] == [(0, 0x20), (0x840000, 0x8000)]
              and ev["disc"]["name"] == "Game.rpf" and not ev["disc"]["mine"],
              "events: the reads the console made, in order, with the served disc")
        ev2 = c.events(since=ev["next"], session=ev["session"])
        console_read(fake, 0x841000, 0x800)
        ev3 = c.events(since=ev["next"], session=ev["session"])
        check(ev2["events"] == [] and [(e[3], e[4]) for e in ev3["events"] if e[2] == "read"] == [(0x841000, 0x800)],
              "events: only the new ones after 'next'")
        old = c.events(since=ev3["next"], session=-5)
        check(len([e for e in old["events"] if e[2] == "read"]) == 3, "events: another session gets them from the start")
        feed = hub.HubDrive(c, ev["session"])
        check(feed.feed(c.events(session=ev["session"])) and len(feed.access) >= 3 and feed.img.size == rpf_img.size
              and abs(feed.access[0][0] - time.time()) < 60, "HubDrive turns them into a monitor's access list")
        m = feed.disc_map()
        local_map = db.disc_map(rpf_img)
        check(m.lookup(0x840000) == local_map.lookup(0x840000) == ("boot.bin", "system", 0) and m.files == local_map.files
              and m.lookup(rpf_img.fst_files()[0][0][0] + 0x840000)[1] == "file",
              "disc_map: the hub's map of the disc names the same files as one made here")
        data, name = c.symbols()
        check(name == "Game.map" and data == tsym.CW_MAP.encode(), "symbols: the game's .map from the hub's folder")
        text, pos = b"", 0
        end = time.monotonic() + 5
        while time.monotonic() < end and b"second line" not in text:
            d, pos, err, src = c.console(pos)
            text += d
            time.sleep(0.05)
        check(text.startswith(b"OSReport: hello") and b"\xe2\x9c\x93" in text and src == "EXI TO USB (simulated)"
              and err is None, "console: the debug output the hub reads, byte for byte")
        d, pos2, err, src = c.console(0)
        check(d == text and pos2 == len(text), "console: asking from 0 again gives it all")
        check(c.peek() == [("EXI TO USB ring (index 3)", b"abc")], "peek: what the chips' UARTs received")

        # the web page on the same port
        st_, hd, body = web(h.port, "GET", "/")
        check(st_ == 200 and b"undev hub" in body and "default-src 'none'" in hd.get("content-security-policy", "")
              and hd.get("x-frame-options") == "DENY", "web: the page, with a strict content policy")
        st_, hd, body = web(h.port, "GET", "/api/hello")
        hello = json.loads(body)["data"]
        check(hello["auth"] and not hello["signed_in"] and hello["name"] == "Test hub", "web: hello says to sign in")
        st_, hd, body = web(h.port, "GET", "/api/status")
        check(st_ == 401, "web: nothing without signing in")
        st_, hd, body = web(h.port, "POST", "/api/login", {"password": "wrong"})
        check(st_ == 401 and "set-cookie" not in hd, "web: a wrong password is refused")
        st_, hd, body = web(h.port, "POST", "/api/login", {"password": "pw-123"})
        cookie = hd.get("set-cookie", "").split(";")[0]
        check(st_ == 200 and cookie.startswith("undev_hub=") and "HttpOnly" in hd["set-cookie"]
              and "SameSite=Strict" in hd["set-cookie"], "web: signing in sets a session cookie")
        st_, hd, body = web(h.port, "GET", "/api/status", cookie=cookie)
        wst = json.loads(body)["data"]
        check(st_ == 200 and wst["serving"]["name"] == "Game.rpf" and not wst["serving"]["mine"],
              "web: status once signed in")
        st_, hd, body = web(h.port, "POST", "/api/drive", {"action": "pause", "on": True}, cookie=cookie, xundev=False)
        check(st_ == 403 and not c.status()["serving"]["paused"], "web: a POST without X-Undev is refused")
        st_, hd, body = web(h.port, "POST", "/api/drive", {"action": "pause", "on": True}, cookie=cookie)
        check(st_ == 200 and c.status()["serving"]["paused"], "web: drive controls")
        web(h.port, "POST", "/api/drive", {"action": "pause", "on": False}, cookie=cookie)
        st_, hd, body = web(h.port, "POST", "/api/reset", {"console": True}, cookie=cookie)
        check(st_ == 200 and nd.resets[-1] is True, "web: Console reset")
        st_, hd, body = web(h.port, "POST", "/api/serve", {"name": "../outside.rpf"}, cookie=cookie)
        check(st_ == 400 and "outside" in json.loads(body)["error"], "web: names outside the games folder are refused")
        st_, hd, body = web(h.port, "GET", "/api/games", cookie=cookie)
        check(st_ == 200 and [g["name"] for g in json.loads(body)["data"]["games"]] == ["Game.rpf"], "web: the games")
        st_, hd, body = web(h.port, "GET", "/api/console?since=0", cookie=cookie)
        check(st_ == 200 and json.loads(body)["data"]["text"].startswith("OSReport: hello from the console\nsecond line"), "web: debug output as text, one line per line")
        st_, hd, body = web(h.port, "GET", "/api/log?since=0", cookie=cookie)
        check(st_ == 200 and any("[web]" in l for _n, _t, l in json.loads(body)["data"]["lines"]),
              "web: the hub's log, which records what the page did")
        c2 = hub.HubClient("127.0.0.1", h.port, password="pw-123")
        check(c2.status()["name"] == "Test hub", "an undev client still connects on the same port")
        c2.close()
        st_, hd, body = web(h.port, "POST", "/api/logout", {}, cookie=cookie)
        st_, hd, body = web(h.port, "GET", "/api/status", cookie=cookie)
        check(st_ == 401, "web: signing out ends the session")
        c.drive("errors", mode="retry")
        c.drive("pause", on=True)
        c.drive("real_speed", on=True)
        s = c.status()["serving"]
        check(s["errors"] == "retry" and s["paused"] and s["real_speed"] and s["reads"] >= 2,
              "drive controls: disc errors, pause and real speed, shown in the status")
        c.drive("errors", mode=None)
        c.drive("pause", on=False)
        c.drive("real_speed", on=False)
        c.drive("eject_load")
        check(wait(lambda: c.status()["serving"]["cover"] != "closed", 2), "eject: the cover opens")
        c.drive("eject_load")
        check(wait(lambda: c.status()["serving"]["cover"] == "closed", 6), "load: and closes again")
        c.reset(console=True)
        check(nd.resets[-1] is True, "Console reset reaches the NDEV")
        for bad in ("../outside.rpf", "/etc/passwd", "..\\x.rpf"):
            try:
                c.serve(bad)
                ok = False
            except hub.HubError as e:
                ok = "outside" in str(e) or "isn't in" in str(e)
            assert ok, bad
        check(True, "names outside the hub's games folder are refused")
        check(c.stop() and c.status()["serving"] is None, "stop")

        c.serve_local(lambda off, n: disc[off:off + n], len(disc), "local.iso")
        check(wait(lambda: (c.status().get("serving") or {}).get("mine")), "serving a disc that stays on the client")
        got = console_read(fake, 0, 0x20, disc_id=True)
        got2 = console_read(fake, 0x123400, 0x8000)
        check(got == disc[0:0x20] and got2 == disc[0x123400:0x12B400] and c.reads_served >= 2,
              "the console's reads travel over the network to the client and back")
        ev = c.events()
        lf = hub.HubDrive(c, ev["session"], local_img=undev.open_image(local))
        lf.feed(ev)
        check(ev["disc"]["mine"] and lf.img.local is not None and ev["session"] != feed.session,
              "events for the client's own disc: a new session, and its map is made from the local image")
        c.close()
        check(wait(lambda: h.serving is None, 5), "the client disconnects: the hub stops serving its disc")

        c = hub.HubClient("127.0.0.1", h.port, password="pw-123")
        name = c.upload(local, name="Sent Disc.iso")
        got = open(os.path.join(games, "Sent Disc.iso"), "rb").read()
        check(name == "Sent Disc.iso" and hashlib.sha256(got).digest() == hashlib.sha256(disc).digest(),
              "sending a disc image: it arrives in the hub's games folder intact")
        for nm, why in (("Sent Disc.iso", "already"), ("tool.exe", "only")):
            try:
                c.upload(local, name=nm)
                ok = False
            except hub.HubError as e:
                ok = why in str(e)
            check(ok, "sending refuses %s" % ("a name the hub already has" if why == "already" else "other kinds of file"))
        check(not any(n.endswith(".part") for n in os.listdir(games)), "no partial files are left behind")
        log = c.log()["lines"]
        check(any("serving Game.rpf" in l for _n, _t, l in log) and any("saved Sent Disc.iso" in l for _n, _t, l in log),
              "the hub's log")
        c.close()

        nd.ready = False                      # the NDEV was switched off and on
        check(wait(lambda: nd.boots == 2 and h.booted, 8), "an NDEV that was power-cycled is booted again")

        env = dict(os.environ, PYTHONPATH=HERE)
        r = subprocess.run([sys.executable, os.path.join(HERE, "undev.py"), "remote", "127.0.0.1:%d" % h.port,
                            "games", "--password", "pw-123"], capture_output=True, text=True, env=env, cwd=tmp,
                           timeout=60)
        check(r.returncode == 0 and "Game.rpf" in r.stdout and "Sent Disc.iso" in r.stdout,
              "undev.py remote ADDRESS games")
        r = subprocess.run([sys.executable, os.path.join(HERE, "undev.py"), "remote", "127.0.0.1:%d" % h.port,
                            "status"], capture_output=True, text=True, env=env, cwd=tmp, timeout=60)
        check(r.returncode != 0 and "password" in (r.stderr + r.stdout), "undev.py remote without the password")
        os.remove(local)
        install_checks(tmp)
    finally:
        if h:
            h.stop()
        shutil.rmtree(tmp, ignore_errors=True)
    print("all hub checks passed (%d)" % len(PASSED))


def install_checks(tmp):
    """hub --install / --uninstall against a scratch root folder, with the system commands recorded."""
    import pwd
    root = os.path.join(tmp, "root")
    os.makedirs(root)
    user = pwd.getpwuid(os.getuid()).pw_name
    cmds, said = [], []
    state = {"active": "active"}

    def run(cmd):
        cmds.append(" ".join(cmd))
        if cmd[:2] == ["systemctl", "is-active"]:
            return (0 if state["active"] == "active" else 3), state["active"]
        return 0, ""

    def make(**kw):
        a = dict(root=root, run=run, out=said.append, euid=0, systemd=True, usb_check=lambda: [],
                 firmware_check=lambda: None, wait=0)
        a.update(kw)
        return hubinstall.Installer(os.path.join(HERE, "undev.py"), undev.UDEV_RULE, **a)
    games = os.path.join(tmp, "Pi games")
    here = make().install(games, user=user, password='p"w$1', name="pihub", port=2626)
    unit = open(os.path.join(root, hubinstall.UNIT)).read()
    env_path = os.path.join(root, hubinstall.ENV)
    check("User=%s" % user in unit and '"%s"' % games in unit and " hub --games " in unit and "--name pihub" in unit
          and "EnvironmentFile=-/etc/undev-hub.env" in unit and "WantedBy=multi-user.target" in unit,
          "install: the service runs the hub as the user, with the games folder (quoted) and name")
    check(open(env_path).read() == 'UNDEV_HUB_PASSWORD="p\\"w\\$1"\n' and (os.stat(env_path).st_mode & 0o777) == 0o600,
          "install: the password goes in a root-only environment file, escaped for systemd")
    check(open(os.path.join(root, hubinstall.RULE)).read() == undev.UDEV_RULE and os.path.isdir(games),
          "install: the USB rule, and the games folder is made")
    check(cmds[:5] == ["udevadm control --reload-rules", "udevadm trigger --subsystem-match=usb", "systemctl daemon-reload",
                       "systemctl enable undev-hub", "systemctl restart undev-hub"] and cmds[5] == "systemctl is-active undev-hub",
          "install: reloads udev, enables and starts the service, checks it's running")
    check(here[0] == "pihub.local:2626" and any("http://pihub.local:2626/" in l for l in said),
          "install: prints the hub's address and its web page")
    del cmds[:]
    make().install(games, user=user, name="pihub")
    check(open(env_path).read().startswith("UNDEV_HUB_PASSWORD=") and any("keeping" in l for l in said),
          "install again without a password keeps the saved one")
    for kw, why in ((dict(euid=1000), "sudo"), (dict(usb_check=lambda: ["pyusb isn't installed", "    sudo apt install python3-usb"]),
                                                "apt install python3-usb"),
                    (dict(firmware_check=lambda: "the NDEV firmware wasn't found"), "firmware"),
                    (dict(systemd=False), "systemd")):
        try:
            make(**kw).install(games, user=user)
            ok = False
        except hubinstall.InstallError as e:
            ok = why in str(e)
        check(ok, "install refuses with a reason: %s" % why)
    state["active"] = "failed"
    try:
        make().install(games, user=user)
        ok = False
    except hubinstall.InstallError as e:
        ok = "journalctl -u undev-hub" in str(e)
    check(ok, "install: a service that doesn't stay running points at its log")
    del cmds[:]
    make().uninstall()
    check(not os.path.exists(os.path.join(root, hubinstall.UNIT)) and not os.path.exists(env_path)
          and "systemctl disable --now undev-hub" in cmds and os.path.exists(os.path.join(root, hubinstall.RULE)),
          "uninstall: stops and removes the service and the password, keeps the USB rule")


if __name__ == "__main__":
    main()

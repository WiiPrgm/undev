"""The network hub (undevlib/hub.py, undev.py hub / find / remote).

python3 test_hub.py

A hub runs on this computer (a free port, localhost) in front of a simulated NDEV (the same
DI bridge model as test_undev_mock.py), and clients connect to it over TCP: discovery,
passwords, the game list, serving a game from the hub's folder and a disc that stays on the
client (the console's reads travel over the network), the drive controls, resets, sending
a disc image, names that point outside the games folder, a client that disconnects while
the hub serves its disc, the log, and the undev.py remote command. Needs no NDEV and no
Nintendo files.
"""
import hashlib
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
from undevlib import discbuild as db, hub   # noqa: E402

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
    finally:
        if h:
            h.stop()
        shutil.rmtree(tmp, ignore_errors=True)
    print("all hub checks passed (%d)" % len(PASSED))


if __name__ == "__main__":
    main()

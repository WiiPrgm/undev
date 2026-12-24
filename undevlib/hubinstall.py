"""One-command hub setup on a Raspberry Pi (or any Linux with systemd):

    sudo python3 undev.py hub --install [--games ~/games] [--password PW]

It checks that Python can reach USB (pyusb and libusb) and that the NDEV package is there,
installs the USB permission rule, writes and starts a systemd service that runs the hub as the
user who ran sudo, and prints the addresses to use. `hub --uninstall` stops and removes the
service (the USB rule stays; `undev.py setup --remove` removes it).

Everything that touches the system goes through `Installer`'s root folder and `run`, so the
tests can run it against a scratch folder.
"""
import os
import shlex
import subprocess
import time

SERVICE = "undev-hub"
UNIT = "etc/systemd/system/undev-hub.service"
ENV = "etc/undev-hub.env"
RULE = "etc/udev/rules.d/99-undev-ndev.rules"


class InstallError(Exception):
    pass


def check_usb():
    """[] if Python can use USB, else what's missing, as lines to print."""
    try:
        import usb.core
        usb.core  # pyusb itself
        import usb.backend.libusb1 as lb
    except ImportError:
        return ["pyusb isn't installed for %s:" % _python_name(),
                "    sudo apt install python3-usb"]
    backend = lb.get_backend()
    if backend is None:
        try:
            import libusb_package
            backend = lb.get_backend(find_library=libusb_package.find_library)
        except ImportError:
            pass
    if backend is None:
        return ["pyusb can't find the libusb library:", "    sudo apt install libusb-1.0-0"]
    return []


def _python_name():
    import sys
    return sys.executable or "python3"


def _q(arg):
    """One ExecStart argument, quoted the way systemd reads it."""
    if arg and all(c.isalnum() or c in "/._-+=:@~," for c in arg):
        return arg
    return '"%s"' % arg.replace("\\", "\\\\").replace('"', '\\"')


def unit_text(python, script, games, user, name=None, port=2626, console_port=None):
    args = [python, script, "hub", "--games", games]
    if name:
        args += ["--name", name]
    if port and port != 2626:
        args += ["--port", str(port)]
    if console_port:
        args += ["--console-port", console_port]
    return ("[Unit]\n"
            "Description=undev network hub (shares the NDEV on the network)\n"
            "After=network-online.target\n"
            "Wants=network-online.target\n"
            "\n"
            "[Service]\n"
            "User=%s\n"
            "WorkingDirectory=%s\n"
            "EnvironmentFile=-/%s\n"
            "ExecStart=%s\n"
            "Restart=on-failure\n"
            "RestartSec=5\n"
            "\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n" % (user, os.path.dirname(script), ENV, " ".join(_q(a) for a in args)))


def env_text(password):
    if "\n" in password or "\r" in password:
        raise InstallError("the password can't contain a line break")
    return 'UNDEV_HUB_PASSWORD="%s"\n' % password.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")


def addresses(name, port):
    """Ways to reach the hub from another computer, best first."""
    from .hub import _local_ip
    out = ["%s.local:%d" % (name.split(".")[0], port)]
    ip = _local_ip()
    if ip and not ip.startswith("127."):
        out.append("%s:%d" % (ip, port))
    return out


class Installer:
    def __init__(self, script, rule_text, root="/", run=None, out=print, euid=None, systemd=None,
                 usb_check=check_usb, firmware_check=None, wait=3.0):
        self.script = os.path.abspath(script)
        self.rule_text = rule_text
        self.root = root
        self.run = run or self._run
        self.out = out
        self.euid = os.geteuid() if euid is None else euid
        self.systemd = os.path.isdir("/run/systemd/system") if systemd is None else systemd
        self.usb_check, self.firmware_check, self.wait = usb_check, firmware_check, wait

    def path(self, rel):
        return os.path.join(self.root, rel)

    @staticmethod
    def _run(cmd):
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        return r.returncode, r.stdout.strip()

    def _must(self, cmd):
        code, text = self.run(cmd)
        if code:
            raise InstallError("%s failed: %s" % (" ".join(cmd), text or "exit %d" % code))
        return text

    def _write(self, rel, text, mode=0o644):
        p = self.path(rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".new"
        with open(tmp, "w") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, p)

    def _preflight(self):
        import sys
        if not sys.platform.startswith("linux"):
            raise InstallError("--install sets the hub up on Linux (a Raspberry Pi). On this computer, run the "
                               "hub with:  python undev.py hub")
        if self.euid != 0:
            raise InstallError("--install needs root to install the USB rule and the service: run it with sudo, "
                               "e.g.  sudo python3 undev.py hub --install")
        if not self.systemd:
            raise InstallError("this system doesn't run systemd, so --install can't set up the service. Start the "
                               "hub by hand instead (see the README's Network hub section)")

    def install(self, games, user=None, password=None, name=None, port=2626, console_port=None, python=None):
        """Set the hub up and start it. Returns the lines it printed (also sent to `out`)."""
        import pwd
        import socket
        self._preflight()
        user = user or os.environ.get("SUDO_USER") or "root"
        try:
            pw = pwd.getpwnam(user)
        except KeyError:
            raise InstallError("there's no user called %s" % user)
        say = self.out
        say("Setting up the undev hub to run as %s." % user)
        missing = self.usb_check()
        if missing:
            raise InstallError("\n".join(missing + ["then run this again."]))
        say("  USB: pyusb and libusb are installed")
        if self.firmware_check:
            problem = self.firmware_check()
            if problem:
                raise InstallError(problem)
            say("  NDEV package: found")
        games = os.path.abspath(os.path.expanduser(games))
        if not os.path.isdir(games):
            os.makedirs(games)
            try:
                os.chown(games, pw.pw_uid, pw.pw_gid)
            except OSError:
                pass
            say("  games folder: made %s" % games)
        else:
            say("  games folder: %s" % games)
        if not os.access(self.script, os.R_OK):
            raise InstallError("can't read %s" % self.script)
        self._write(RULE, self.rule_text)
        self._must(["udevadm", "control", "--reload-rules"])
        self._must(["udevadm", "trigger", "--subsystem-match=usb"])
        say("  USB rule: /%s (no root needed for the NDEV)" % RULE)
        if password:
            self._write(ENV, env_text(password), 0o600)
            say("  password: saved in /%s (readable by root only)" % ENV)
        elif os.path.exists(self.path(ENV)):
            say("  password: keeping the one in /%s from before" % ENV)
        else:
            say("  password: none, so anyone on your network can use the NDEV and add files "
                "(run again with --password to set one)")
        self._write(UNIT, unit_text(python or _python_name(), self.script, games, user, name, port, console_port))
        self._must(["systemctl", "daemon-reload"])
        self._must(["systemctl", "enable", SERVICE])
        self._must(["systemctl", "restart", SERVICE])
        say("  service: /%s, enabled (starts when the Pi boots) and started" % UNIT)
        if self.wait:
            time.sleep(self.wait)
        code, state = self.run(["systemctl", "is-active", SERVICE])
        if state.strip() != "active":
            raise InstallError("the service didn't stay running (%s). Its log says why:  journalctl -u %s -n 30"
                               % (state.strip() or "exit %d" % code, SERVICE))
        here = addresses(name or socket.gethostname(), port)
        lines = ["",
                 "The hub is running. On your PC, open undev's Network hub page and click Find hubs, or use",
                 "Add address\u2026 with " + " or ".join(here) + ".",
                 "From a phone or any browser on your network:  " + "  or  ".join("http://%s/" % a for a in here),
                 "Its log:  journalctl -u %s -f      Restart:  sudo systemctl restart %s" % (SERVICE, SERVICE),
                 "Undo:  sudo python3 %s hub --uninstall" % shlex.quote(self.script)]
        for ln in lines:
            say(ln)
        return here

    def uninstall(self):
        self._preflight()
        if os.path.exists(self.path(UNIT)):
            self.run(["systemctl", "disable", "--now", SERVICE])
            os.remove(self.path(UNIT))
            self._must(["systemctl", "daemon-reload"])
            self.out("Stopped the hub and removed its service (/%s)." % UNIT)
        else:
            self.out("The hub's service isn't installed.")
        if os.path.exists(self.path(ENV)):
            os.remove(self.path(ENV))
            self.out("Removed the saved password (/%s)." % ENV)
        self.out("The USB rule stays (undev needs it without root); remove it with:  "
                 "sudo python3 %s setup --remove" % shlex.quote(self.script))

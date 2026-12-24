"""undev's network hub: an NDEV shared over the network.

A small always-on computer next to the NDEV (a Raspberry Pi, or any PC) runs

    python3 undev.py hub

It boots the NDEV, then waits for undev on other computers. They find it (UDP broadcast
on the local network, mDNS if the `zeroconf` package is installed, or a typed address such
as raspberrypi.local), and can then: list the games in the hub's folder and serve one,
serve a disc that stays on their own PC (the hub reads it over the network as the console
asks for it), send a disc image to the hub's folder, use the drive controls, reset the
console, and read the hub's log.

Protocol (TCP, port 2626 by default): every message is a 4-byte big-endian length, a JSON
object, and, if the object has "bin": n, n raw bytes. The hub opens with
{"t": "hello", "name", "version", "proto", "nonce", "auth"}; the client answers
{"t": "auth", "mac": HMAC-SHA256(password, nonce)} (mac empty without a password). Then the
client sends {"t": "req", "id", "op", "args"} and gets {"t": "res", "id", "ok", "data" |
"error"}. While it serves a client's own disc, the hub sends {"t": "read", "id", "off",
"len"} and the client answers {"t": "data", "id", "bin": n} (or "error").
A response may carry raw bytes the same way ("bin": n), e.g. a game's symbol file.
Discovery: a UDP datagram "UNDEV-DISCOVER 1" to port 2626; each hub answers with a JSON
object (name, port, version, auth, serving).

Besides serving, a client can follow what the console does with a disc the hub serves:
"events" returns the disc access monitor's reads since a sequence number, "disc_map" the
served disc's file map, "symbols" the game's .map or .elf from the hub's folder, "console"
the console's debug output (OSReport) that the hub reads from EXI TO USB or a serial port,
and "peek" what each USB chip's UART received.

The same port also answers web browsers (a connection that starts with an HTTP request
instead of waiting for "hello"): a page to serve games, use the drive controls and reset the
console from a phone, with the hub's password as its sign-in. See WebRequest below.
"""
import base64
import collections
import hashlib
import hmac
import json
import os
import queue
import select
import socket
import struct
import threading
import time

PORT = 2626
PROTO = 1
DISCOVER = b"UNDEV-DISCOVER 1"
SERVICE = "_undev._tcp.local."
UPLOAD_EXTS = (".rpf", ".rvm", ".gcm", ".iso", ".wbfs")
MAX_JSON = 1 << 20
MAX_BIN = 16 << 20
CHUNK = 1 << 20
REMOTE_CHUNK = 256 << 10
REMOTE_CACHE = 64                     # chunks kept (16 MiB)
EVENTS_KEEP = 20000                   # disc accesses the hub keeps for clients' monitors
EVENTS_MAX = 5000                     # ... and sends per request
CONSOLE_KEEP = 1 << 20                # debug output kept
CONSOLE_MAX = 256 << 10               # ... and sent per request
CONSOLE_IDLE = 60.0                   # the hub stops reading debug output when nobody asked for this long
HTTP_SNIFF = 0.3                      # how long a new connection may take to show it's a web browser
UNDEV_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Binary:
    """A request's answer that carries raw bytes as well (sent as the message's "bin")."""

    def __init__(self, data, payload):
        self.data, self.payload = data, bytes(payload)


class HubError(Exception):
    pass


# ----------------------------------------------------------------------------- framing
def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        b = sock.recv(min(n - len(buf), 1 << 20))
        if not b:
            raise ConnectionError("the connection closed")
        buf += b
    return bytes(buf)


def send_msg(sock, obj, payload=b"", lock=None):
    if payload:
        obj = dict(obj, bin=len(payload))
    body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    data = struct.pack(">I", len(body)) + body + bytes(payload)
    if lock:
        with lock:
            sock.sendall(data)
    else:
        sock.sendall(data)


def recv_msg(sock):
    n = struct.unpack(">I", _recv_exact(sock, 4))[0]
    if n > MAX_JSON:
        raise ConnectionError("message too large")
    obj = json.loads(_recv_exact(sock, n).decode("utf-8"))
    if not isinstance(obj, dict):
        raise ConnectionError("bad message")
    payload = b""
    nb = obj.get("bin") or 0
    if nb:
        if not isinstance(nb, int) or nb < 0 or nb > MAX_BIN:
            raise ConnectionError("bad payload size")
        payload = _recv_exact(sock, nb)
    return obj, payload


def _mac(password, nonce):
    if not password:
        return ""
    return hmac.new(password.encode("utf-8"), nonce.encode("ascii"), hashlib.sha256).hexdigest()


def parse_address(text):
    """'host', 'host:port' or '[v6]:port' -> (host, port)."""
    t = (text or "").strip()
    if not t:
        raise HubError("no address")
    if t.startswith("["):
        host, _, rest = t[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") else PORT
    if t.count(":") == 1:
        host, port = t.split(":")
        return host, int(port)
    return t, PORT


def safe_name(games, name):
    """The path of `name` inside the games folder, or HubError if it points outside it."""
    if not isinstance(name, str) or not name or "\0" in name:
        raise HubError("bad name")
    root = os.path.realpath(games)
    p = os.path.realpath(os.path.join(root, name.replace("\\", "/")))
    if os.path.commonpath([root, p]) != root or p == root:
        raise HubError("that name is outside the hub's games folder")
    return p


# ----------------------------------------------------------------------------- on the hub
class RemoteImage:
    """A disc that stays on the client's PC: read as the console asks for it, 256 KiB at a
    time, keeping the last 16 MiB."""

    def __init__(self, conn, size, name):
        self.conn, self.size, self.name = conn, size, name
        self.cache = collections.OrderedDict()
        self.lock = threading.Lock()

    def _chunk(self, k):
        with self.lock:
            c = self.cache.get(k)
            if c is not None:
                self.cache.move_to_end(k)
                return c
        off = k * REMOTE_CHUNK
        n = min(REMOTE_CHUNK, max(0, self.size - off))
        c = self.conn.request_read(off, n) if n else b""
        with self.lock:
            self.cache[k] = c
            while len(self.cache) > REMOTE_CACHE:
                self.cache.popitem(last=False)
        return c

    def read(self, offset, length):
        out = bytearray()
        pos, end = offset, offset + length
        while pos < end and pos < self.size:
            k = pos // REMOTE_CHUNK
            c = self._chunk(k)
            a = pos - k * REMOTE_CHUNK
            take = c[a:a + min(end - pos, REMOTE_CHUNK - a)]
            if not take:
                break
            out += take
            pos += len(take)
        ok = offset + length <= self.size
        if len(out) < length:
            out += b"\0" * (length - len(out))
        return bytes(out), ok

    def describe(self):
        return ["a disc on %s, read over the network: %s, %d bytes" % (self.conn.peer, self.name, self.size)]


class _Conn:
    """One client on the hub."""

    def __init__(self, hub, sock, peer):
        self.hub, self.sock, self.peer = hub, sock, "%s:%d" % peer[:2]
        self.lock = threading.Lock()
        self.reads = {}
        self.next_read = 1
        self.cond = threading.Condition()
        self.closed = False
        self.upload = None
        self.jobs = queue.Queue()

    def _worker(self):
        """Requests run here, one at a time, so the receiving loop stays free to take the
        disc data a request may be waiting for."""
        hub = self.hub
        while True:
            item = self.jobs.get()
            if item is None:
                return
            msg, payload = item
            rid = msg.get("id")
            out = b""
            try:
                data = hub.handle(self, str(msg.get("op")), msg.get("args") or {}, payload)
                if isinstance(data, Binary):
                    data, out = data.data, data.payload
                res = {"t": "res", "id": rid, "ok": True, "data": data}
            except HubError as e:
                res = {"t": "res", "id": rid, "ok": False, "error": str(e)}
            except Exception as e:      # report it rather than drop the client
                hub.log("[hub] %s: %s failed: %s" % (self.peer, msg.get("op"), e))
                res = {"t": "res", "id": rid, "ok": False, "error": "%s: %s" % (e.__class__.__name__, e)}
            if not res["ok"]:
                out = b""
            try:
                send_msg(self.sock, res, out, lock=self.lock)
            except OSError:
                pass

    def request_read(self, off, n, timeout=15.0):
        with self.cond:
            if self.closed:
                raise ConnectionError("%s disconnected" % self.peer)
            rid = self.next_read
            self.next_read += 1
            self.reads[rid] = None
        send_msg(self.sock, {"t": "read", "id": rid, "off": off, "len": n}, lock=self.lock)
        end = time.monotonic() + timeout
        with self.cond:
            while self.reads.get(rid) is None and not self.closed:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)
            got = self.reads.pop(rid, None)
        if got is None:
            raise ConnectionError("%s didn't send the disc data in time" % self.peer
                                  if not self.closed else "%s disconnected" % self.peer)
        if isinstance(got, Exception):
            raise got
        return got

    def run(self):
        hub = self.hub
        try:
            nonce = os.urandom(16).hex()
            send_msg(self.sock, {"t": "hello", "name": hub.name, "version": hub.version, "proto": PROTO,
                                 "nonce": nonce, "auth": bool(hub.password)}, lock=self.lock)
            self.sock.settimeout(30)
            msg, _ = recv_msg(self.sock)
            if msg.get("t") != "auth" or not hmac.compare_digest(str(msg.get("mac", "")),
                                                                  _mac(hub.password, nonce)):
                send_msg(self.sock, {"t": "denied", "error": "wrong password"}, lock=self.lock)
                hub.log("[hub] %s: wrong password" % self.peer)
                return
            send_msg(self.sock, {"t": "welcome"}, lock=self.lock)
            self.sock.settimeout(None)
            hub.log("[hub] %s connected" % self.peer)
            worker = threading.Thread(target=self._worker, daemon=True)
            worker.start()
            while True:
                msg, payload = recv_msg(self.sock)
                t = msg.get("t")
                if t == "data":
                    with self.cond:
                        if msg.get("id") in self.reads:
                            err = msg.get("error")
                            self.reads[msg["id"]] = ConnectionError(err) if err else payload
                            self.cond.notify_all()
                elif t == "req":
                    self.jobs.put((msg, payload))
        except (ConnectionError, OSError, ValueError):
            pass
        finally:
            self.jobs.put(None)
            with self.cond:
                self.closed = True
                self.cond.notify_all()
            if self.upload:
                self.upload["file"].close()
                try:
                    os.remove(self.upload["tmp"])
                except OSError:
                    pass
            try:
                self.sock.close()
            except OSError:
                pass
            hub.client_gone(self)


class Hub:
    """The hub. ndev: an object with boot(log), status(serving) -> dict, open_di() and
    reset(console, log) (undev.UsbNdev for the real NDEV)."""

    def __init__(self, games, ndev, name=None, password=None, port=PORT, host="", version="?",
                 out=print, discovery=True):
        self.games = os.path.abspath(games)
        self.ndev, self.password, self.port, self.host = ndev, password or None, port, host
        self.name = name or socket.gethostname()
        self.version, self.out, self.discovery = version, out, discovery
        self.lines = collections.deque(maxlen=2000)
        self.line_no = 0
        self.llock = threading.Lock()
        self.clients = []
        self.serving = None
        self.slock = threading.RLock()
        self.booting = False
        self.booted = False
        self.running = False
        self.tcp = self.udp = self.zc = None
        self.threads = []
        self._nd = (0.0, None, None)          # (when, serving, NDEV status): USB is asked every 5 s at most
        # disc access events for clients' monitors: (seq, gen, time, kind, offset, length, seconds,
        # bytes from the cache, error); gen changes with the disc (a disc change, a new serve)
        self.ev = collections.deque(maxlen=EVENTS_KEEP)
        self.ev_seq = 0
        self.ev_lock = threading.Lock()
        self.session = 0
        self.gen = 0
        self._ev_img = None
        self._map = None                      # (gen, disc map as sent)
        # debug output (OSReport) read for clients
        self.con_buf = bytearray()
        self.con_base = 0                     # stream offset of con_buf[0]
        self.con_lock = threading.Lock()      # the buffer
        self.con_dev_lock = threading.Lock()  # the source (EXI TO USB or a serial port)
        self.con_src = None
        self.con_thread = None
        self.con_asked = 0.0
        self.con_error = None
        self.con_desc = None
        self.web_sessions = {}                # web page sign-ins: token -> expiry

    # log ------------------------------------------------------------------
    def log(self, line):
        line = str(line)
        with self.llock:
            self.line_no += 1
            self.lines.append((self.line_no, time.time(), line))
        if self.out:
            try:
                self.out(line)
            except Exception:
                pass

    # lifecycle --------------------------------------------------------------
    def start(self, boot=True):
        self.running = True
        self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp.bind((self.host, self.port))
        self.port = self.tcp.getsockname()[1]
        self.tcp.listen(8)
        self._thread(self._accept)
        if self.discovery:
            try:
                self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.udp.bind((self.host, self.port))
                self._thread(self._discovery)
            except OSError as e:
                self.log("[hub] can't answer discovery on UDP port %d: %s (a typed address still works)"
                         % (self.port, e))
                self.udp = None
            self._zeroconf_register()
        self.log("[hub] %s: listening on port %d%s; games in %s" % (
            self.name, self.port, ", password needed" if self.password else
            " with no password (anyone on the network can use it)", self.games))
        self.log("[hub] web page: http://%s:%d/ (or http://%s.local:%d/)" % (_local_ip(), self.port,
                                                                        self.name.split(".")[0], self.port))
        if boot:
            self._thread(self._boot_loop)

    def stop(self):
        self.running = False
        self.stop_serving()
        for s in (self.tcp, self.udp):
            try:
                if s:
                    s.close()
            except OSError:
                pass
        for c in list(self.clients):
            try:
                c.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self.zc:
            try:
                self.zc[0].unregister_service(self.zc[1])
                self.zc[0].close()
            except Exception:
                pass
            self.zc = None

    def _thread(self, fn, *a):
        t = threading.Thread(target=fn, args=a, daemon=True)
        t.start()
        self.threads.append(t)
        return t

    def _accept(self):
        while self.running:
            try:
                s, peer = self.tcp.accept()
            except OSError:
                return
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._thread(self._new_connection, s, peer)

    def _new_connection(self, s, peer):
        """An undev client waits for "hello"; a web browser speaks first with an HTTP request."""
        try:
            ready, _, _ = select.select([s], [], [], HTTP_SNIFF)
            if ready:
                head = s.recv(8, socket.MSG_PEEK)
                if not head:
                    s.close()
                    return
                if head.split(b" ")[0] in (b"GET", b"POST", b"HEAD", b"OPTIONS", b"PUT", b"DELETE"):
                    WebRequest(self, s, peer).handle()
                    return
        except OSError:
            try:
                s.close()
            except OSError:
                pass
            return
        c = _Conn(self, s, peer)
        self.clients.append(c)
        c.run()

    def client_gone(self, c):
        if c in self.clients:
            self.clients.remove(c)
        self.log("[hub] %s disconnected" % c.peer)
        s = self.serving
        if s and s.get("conn") is c:
            self.log("[hub] the disc was on %s, so serving stops" % c.peer)
            self.stop_serving()

    def _discovery(self):
        while self.running:
            try:
                data, addr = self.udp.recvfrom(512)
            except OSError:
                return
            if data.strip() == DISCOVER:
                try:
                    self.udp.sendto(json.dumps(self.announce()).encode("utf-8"), addr)
                except OSError:
                    pass

    def announce(self):
        s = self.serving
        return {"undev": PROTO, "name": self.name, "port": self.port, "version": self.version,
                "auth": bool(self.password), "booted": self.booted,
                "serving": s["name"] if s else None}

    def _zeroconf_register(self):
        try:
            from zeroconf import Zeroconf, ServiceInfo
        except ImportError:
            return
        try:
            ip = _local_ip()
            info = ServiceInfo(SERVICE, "%s.%s" % (self.name, SERVICE), addresses=[socket.inet_aton(ip)],
                               port=self.port, properties={"version": self.version,
                                                           "auth": "1" if self.password else "0"})
            zc = Zeroconf()
            zc.register_service(info)
            self.zc = (zc, info)
            self.log("[hub] announced on mDNS as %s" % info.name)
        except Exception as e:
            self.log("[hub] mDNS announcement failed: %s" % e)

    def _boot_loop(self):
        """Boot the NDEV, keep trying while it's off, and boot it again if it was power-cycled
        (checked every 5 seconds while nothing is served)."""
        warned = False
        while self.running:
            if not self.serving and not self.booting:
                try:
                    st = self.ndev.status(False)
                except Exception:
                    st = {}
                self._nd = (time.monotonic(), False, st)
                if st.get("ready"):
                    if not self.booted:
                        self.log("[hub] the NDEV is ready")
                    self.booted, warned = True, False
                elif st.get("found"):
                    if self.booted:
                        self.log("[hub] the NDEV needs booting again (was it switched off?)")
                    self.booted = False
                    try:
                        self.boot()
                    except HubError:
                        pass
                else:
                    if self.booted or not warned:
                        self.log("[hub] waiting for the NDEV (power it on and connect DI TO USB and Mr. EXI)")
                    self.booted, warned = False, True
            for _ in range(50):
                if not self.running:
                    return
                time.sleep(0.1)

    def boot(self):
        if self.booting:
            raise HubError("the NDEV is already booting")
        if self.serving:
            raise HubError("stop serving first")
        self.booting = True
        try:
            ok = self.ndev.boot(self.log)
            self.booted = bool(ok)
            self.log("[hub] the NDEV is ready" if ok else "[hub] the NDEV didn't come up (see above)")
            return self.booted
        finally:
            self.booting = False

    # serving --------------------------------------------------------------
    def serve(self, img, name, real_speed=False, reset_after=True, conn=None):
        import undev
        self.stop_serving()
        with self.slock:
            di = self.ndev.open_di()
            emu = undev.DriveEmulator(di, img, loaded=True, out=self.log)
            emu.disc_name = name
            emu.real_speed = bool(real_speed)
            rec = {"name": name, "emu": emu, "di": di, "img": img, "conn": conn, "since": time.time(),
                   "error": None, "head": img.read(0, 0x40)[0]}
            with self.ev_lock:
                self.session += 1
                self.ev.clear()
                self._ev_img = None
            self.serving = rec
            for line in img.describe():
                self.log("[serve] " + line)
            try:
                emu.start()
            except Exception:
                self.serving = None
                di.close()
                raise
            rec["thread"] = self._thread(self._run_emu, rec)
        if reset_after:
            try:
                self.ndev.reset(False, self.log)
            except Exception as e:
                self.log("[reset] couldn't reset the console: %s (press RESET on the NDEV)" % e)
        self.log("[hub] serving %s%s" % (name, " from %s" % conn.peer if conn else ""))

    def _run_emu(self, rec):
        try:
            rec["emu"].run()
        except Exception as e:
            rec["error"] = str(e)
            self.log("[hub] serving stopped: %s" % e)
        finally:
            try:
                rec["di"].close()
            except Exception:
                pass
            with self.slock:
                if self.serving is rec:
                    self.serving = None

    def stop_serving(self):
        with self.slock:
            rec = self.serving
            if not rec:
                return False
            rec["emu"].running = False
        t = rec.get("thread")
        if t and t is not threading.current_thread():
            t.join(5)
        with self.slock:
            if self.serving is rec:
                self.serving = None
        self.log("[hub] stopped serving %s" % rec["name"])
        return True

    def _emu(self):
        s = self.serving
        if not s:
            raise HubError("nothing is being served")
        return s["emu"]

    # requests -------------------------------------------------------------
    def handle(self, conn, op, args, payload):
        fn = getattr(self, "op_" + op.replace("-", "_"), None)
        if fn is None:
            raise HubError("unknown request %r" % op)
        return fn(conn, args, payload)

    def _ndev_status(self, serving):
        t, was, nd = self._nd
        if nd is None or was != serving or time.monotonic() - t > 5:
            try:
                nd = self.ndev.status(serving)
            except Exception as e:
                nd = {"error": str(e)}
            self._nd = (time.monotonic(), serving, nd)
        return nd

    def op_status(self, conn, args, payload):
        s = self.serving
        nd = self._ndev_status(bool(s))
        out = {"name": self.name, "version": self.version, "games_folder": self.games, "booted": self.booted,
               "booting": self.booting, "ndev": nd, "clients": [c.peer for c in self.clients], "serving": None,
               "log_next": self.line_no + 1}
        if s:
            e = s["emu"]
            h = s["head"]
            out["serving"] = {
                "name": s["name"], "game_id": h[0:6].decode("latin-1", "replace").strip("\0"),
                "title": h[0x20:0x40].split(b"\0")[0].decode("latin-1", "replace"),
                "remote": s["conn"].peer if s["conn"] else None, "mine": conn is not None and s["conn"] is conn,
                "cover": e.cover_status(), "paused": e.paused, "errors": e.error_mode,
                "real_speed": e.real_speed, "reads": e.reads, "bytes": e.bytes_read,
                "speed": e.read_speed, "streaming": e.playing, "since": s["since"],
                "disc": getattr(e, "disc_name", None)}
        return out

    def op_games(self, conn, args, payload):
        from . import library
        ents, note = library.scan(self.games)
        out = []
        for g in ents:
            if g["kind"] == "folder":
                continue
            info = library.details(g)
            out.append({"name": g["rel"].replace(os.sep, "/"), "kind": g["kind"], "bytes": g["bytes"],
                        "game_id": info.get("game_id"), "title": info.get("title"), "type": info.get("type"),
                        "retail": bool(info.get("retail")), "locked": info.get("locked")})
        return {"games": out, "note": note}

    def _open_game(self, name, password=None):
        import undev
        p = safe_name(self.games, name)
        if not os.path.isfile(p):
            raise HubError("%s isn't in the hub's games folder" % name)
        try:
            from .rvmcrypt import RvmLocked
            return undev.open_image(p, password=password)
        except RvmLocked as e:
            raise HubError(str(e))
        except Exception as e:
            raise HubError("can't open %s: %s" % (name, e))

    def op_serve(self, conn, args, payload):
        if not self.booted:
            raise HubError("the NDEV isn't booted yet")
        name = args.get("name")
        if args.get("remote"):
            size = int(args.get("size") or 0)
            if size <= 0:
                raise HubError("a remote disc needs its size")
            img = RemoteImage(conn, size, str(name or "disc"))
            self.serve(img, img.name, args.get("real_speed"), args.get("reset", True), conn=conn)
        else:
            img = self._open_game(name, args.get("password"))
            self.serve(img, name, args.get("real_speed"), args.get("reset", True))
        return True

    def op_stop(self, conn, args, payload):
        return self.stop_serving()

    def op_drive(self, conn, args, payload):
        e = self._emu()
        a = args.get("action")
        if a == "eject_load":
            e.eject_load()
        elif a == "errors":
            e.set_error_mode(args.get("mode") or None)
        elif a == "pause":
            e.set_paused(bool(args.get("on")))
        elif a == "real_speed":
            e.set_real_speed(bool(args.get("on")))
        elif a == "swap":
            img = self._open_game(args.get("name"), args.get("password"))
            e.swap(img, args.get("name"))
        else:
            raise HubError("unknown drive action %r" % a)
        return True

    def op_reset(self, conn, args, payload):
        self.ndev.reset(bool(args.get("console")), self.log)
        return True

    def op_boot(self, conn, args, payload):
        return self.boot()

    def op_log(self, conn, args, payload):
        since = int(args.get("since") or 0)
        with self.llock:
            lines = [(n, t, l) for n, t, l in self.lines if n >= since]
        return {"lines": lines[-500:], "next": self.line_no + 1}

    # what the console does with the disc: for clients' monitors and debug output --------
    def _drain(self, rec):
        """Move the emulator's new disc accesses into the hub's numbered list."""
        e = rec["emu"]
        with self.ev_lock:
            if e.img is not self._ev_img:
                self._ev_img = e.img
                self.gen += 1
            q = e.access
            while q:
                t, kind, off, n, secs, cached, err = q.popleft()
                self.ev_seq += 1
                self.ev.append((self.ev_seq, self.gen, t, kind, off, n, round(secs, 6), cached, err))

    def op_events(self, conn, args, payload):
        """Disc accesses since `since` (a sequence number this answer's "next" gave) in this
        serving session; a client in another session gets the list from its start."""
        rec = self.serving
        now = time.time()
        if not rec:
            return {"serving": False, "session": self.session, "now": now}
        self._drain(rec)
        since = int(args.get("since") or 0)
        with self.ev_lock:
            if args.get("session") != self.session:
                since = 0
            evs = [e for e in self.ev if e[0] >= since][:EVENTS_MAX]
            nxt = evs[-1][0] + 1 if evs else max(since, self.ev_seq + 1)
            gen, img = self.gen, rec["emu"].img
        e = rec["emu"]
        return {"serving": True, "session": self.session, "now": now, "next": nxt,
                "events": [list(x[1:]) for x in evs],
                "disc": {"name": getattr(e, "disc_name", None) or rec["name"], "size": img.size, "gen": gen,
                         "mine": conn is not None and rec["conn"] is conn,
                         "remote": rec["conn"].peer if rec["conn"] else None}}

    def op_disc_map(self, conn, args, payload):
        """The served disc's file map (discbuild.DiscMap, as plain data)."""
        rec = self.serving
        if not rec:
            raise HubError("nothing is being served")
        self._drain(rec)
        with self.ev_lock:
            gen, img = self.gen, rec["emu"].img
        m = self._map
        if m and m[0] == gen:
            return m[1]
        from .discbuild import disc_map
        from . import retail
        path = getattr(img, "path", None)
        dirs = ([os.path.dirname(os.path.abspath(path))] if path else []) + [self.games, UNDEV_DIR]
        dm = disc_map(img, retail.key_files(dirs))
        out = {"gen": gen, "outer": dm.outer, "inner": dm.inner, "part": dm.part, "hashed": dm.hashed,
               "size": dm.size, "note": dm.note, "files": dm.files,
               "key_file": os.path.basename(dm.key_file) if dm.key_file else None}
        self._map = (gen, out)
        return out

    def op_symbols(self, conn, args, payload):
        """The served game's .map or .elf, found next to it or on it in the hub's folder (None
        if there's none)."""
        rec = self.serving
        if not rec:
            raise HubError("nothing is being served")
        path = getattr(rec["emu"].img, "path", None)
        if rec["conn"] is not None or not path:
            raise HubError("the disc isn't in the hub's folder")
        import undev
        data, label = undev.symbol_file_for_disc(path)
        if data is None:
            return None
        if len(data) > MAX_BIN:
            raise HubError("%s is too big to send (%d MB): copy it to this PC and choose it with Symbols…"
                           % (label, len(data) >> 20))
        return Binary({"name": label, "disc": rec["name"], "bytes": len(data)}, data)

    def op_console(self, conn, args, payload):
        """The console's debug output from stream offset `since`: {"data" (base64), "start",
        "next", "error", "source"}. Asking keeps the hub reading it (for CONSOLE_IDLE seconds)."""
        if not hasattr(self.ndev, "open_console"):
            raise HubError("this hub can't read the console's debug output")
        self.con_asked = time.monotonic()
        if not (self.con_thread and self.con_thread.is_alive()) and self.running:
            self.con_thread = self._thread(self._console_loop)
        since = int(args.get("since") or 0)
        with self.con_lock:
            start = max(since, self.con_base)
            k = start - self.con_base
            data = bytes(self.con_buf[k:k + CONSOLE_MAX])
        return {"data": base64.b64encode(data).decode("ascii"), "start": start, "next": start + len(data),
                "error": self.con_error, "source": self.con_desc}

    def _console_close(self):
        src, self.con_src = self.con_src, None
        if src is not None:
            try:
                src.close()
            except Exception:
                pass

    def _console_loop(self):
        while self.running and time.monotonic() - self.con_asked < CONSOLE_IDLE:
            data = b""
            with self.con_dev_lock:
                if self.booting:
                    self._console_close()
                else:
                    if self.con_src is None:
                        try:
                            self.con_src = self.ndev.open_console()
                            self.con_desc = getattr(self.con_src, "description", None)
                            if self.con_error:
                                self.log("[hub] reading debug output from %s" % (self.con_desc or "the NDEV"))
                            self.con_error = None
                        except Exception as e:
                            if str(e) != self.con_error:
                                self.log("[hub] debug output: %s" % e)
                            self.con_error = str(e)
                    if self.con_src is not None:
                        try:
                            data = self.con_src.poll()
                        except Exception as e:
                            self.con_error = "reading debug output failed: %s" % e
                            self.log("[hub] " + self.con_error)
                            self._console_close()
            if data:
                with self.con_lock:
                    self.con_buf += data
                    extra = len(self.con_buf) - CONSOLE_KEEP
                    if extra > 0:
                        del self.con_buf[:extra]
                        self.con_base += extra
            elif self.con_src is None:
                time.sleep(1.0)
            else:
                time.sleep(0.02)
        with self.con_dev_lock:
            self._console_close()

    def op_peek(self, conn, args, payload):
        """What each USB chip's UART received (undev.peek_uart_buffers), as [name, base64]."""
        if not hasattr(self.ndev, "peek"):
            raise HubError("this hub can't look at the USB chips' UARTs")
        with self.con_dev_lock:
            self._console_close()          # the console reader opens it again on its next pass
            bufs = self.ndev.peek()
        return [[name, base64.b64encode(bytes(data)).decode("ascii")] for name, data in bufs]

    def op_upload_begin(self, conn, args, payload):
        name = os.path.basename(str(args.get("name") or "").replace("\\", "/"))
        if os.path.splitext(name)[1].lower() not in UPLOAD_EXTS:
            raise HubError("only %s files can be sent" % " ".join(UPLOAD_EXTS))
        size = int(args.get("size") or 0)
        dest = safe_name(self.games, name)
        if os.path.exists(dest) and not args.get("overwrite"):
            raise HubError("%s is already in the hub's games folder" % name)
        if self.serving and os.path.realpath(getattr(self.serving["img"], "path", "") or "") == dest:
            raise HubError("%s is being served" % name)
        try:
            st = os.statvfs(self.games)
            if size > st.f_bavail * st.f_frsize:
                raise HubError("the hub doesn't have room for it")
        except (AttributeError, OSError):
            pass
        if conn.upload:
            conn.upload["file"].close()
        tmp = dest + ".part"
        conn.upload = {"dest": dest, "tmp": tmp, "file": open(tmp, "wb"), "size": size, "done": 0,
                       "sha": hashlib.sha256(), "name": name}
        self.log("[hub] receiving %s (%d bytes) from %s" % (name, size, conn.peer))
        return True

    def op_upload_chunk(self, conn, args, payload):
        u = conn.upload
        if not u:
            raise HubError("no upload in progress")
        if u["done"] + len(payload) > u["size"]:
            raise HubError("more data than announced")
        u["file"].write(payload)
        u["sha"].update(payload)
        u["done"] += len(payload)
        return u["done"]

    def op_upload_end(self, conn, args, payload):
        u, conn.upload = conn.upload, None
        if not u:
            raise HubError("no upload in progress")
        u["file"].close()
        if u["done"] != u["size"] or u["sha"].hexdigest() != args.get("sha256"):
            os.remove(u["tmp"])
            raise HubError("the file didn't arrive intact; nothing was saved")
        os.replace(u["tmp"], u["dest"])
        self.log("[hub] saved %s" % u["name"])
        return u["name"]

    def op_upload_abort(self, conn, args, payload):
        u, conn.upload = conn.upload, None
        if u:
            u["file"].close()
            try:
                os.remove(u["tmp"])
            except OSError:
                pass
        return True


def _local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ----------------------------------------------------------------------------- web page
WEB_SESSION_DAYS = 30
WEB_GET = ("status", "games", "log", "console")
WEB_POST = ("serve", "stop", "drive", "reset", "boot")
_REASONS = {200: "OK", 204: "No Content", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
            404: "Not Found", 405: "Method Not Allowed", 413: "Payload Too Large", 500: "Internal Server Error"}


class WebRequest:
    """One request from a web browser on the hub's port: the page (GET /) and its JSON API
    (GET /api/hello, status, games, log?since=, console?since=; POST /api/login, logout, serve,
    stop, drive, reset, boot). With a hub password, the page signs in with it and gets a cookie
    (HttpOnly, SameSite=Strict). POSTs must carry the header X-Undev: 1, which another site's
    page can't send, so a page elsewhere can't press the hub's buttons."""

    def __init__(self, hub, sock, peer):
        self.hub, self.sock, self.peer = hub, sock, "%s:%d" % tuple(peer[:2])

    def handle(self):
        try:
            self.sock.settimeout(10)
            req = self._read()
            if req:
                self._route(*req)
        except (OSError, ValueError, ConnectionError):
            pass
        finally:
            try:
                self.sock.close()
            except OSError:
                pass

    def _read(self):
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                return None
            buf += chunk
            if len(buf) > 16384:
                self._json(413, {"error": "request too large"})
                return None
        head, _, rest = buf.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            raise ValueError("bad request line")
        headers = {}
        for ln in lines[1:]:
            k, _, v = ln.partition(":")
            headers[k.strip().lower()] = v.strip()
        n = int(headers.get("content-length") or 0)
        if not 0 <= n <= 65536:
            self._json(413, {"error": "request too large"})
            return None
        while len(rest) < n:
            chunk = self.sock.recv(min(65536, n - len(rest)))
            if not chunk:
                break
            rest += chunk
        return parts[0].upper(), parts[1], headers, rest[:n]

    def _send(self, code, body, ctype, extra=()):
        h = ["HTTP/1.1 %d %s" % (code, _REASONS.get(code, "OK")), "Content-Type: " + ctype,
             "Content-Length: %d" % len(body), "Cache-Control: no-store", "Connection: close",
             "X-Content-Type-Options: nosniff", "Referrer-Policy: no-referrer", "X-Frame-Options: DENY"]
        if ctype.startswith("text/html"):
            h.append("Content-Security-Policy: default-src 'none'; script-src 'unsafe-inline'; "
                     "style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; "
                     "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        h += list(extra)
        self.sock.sendall(("\r\n".join(h) + "\r\n\r\n").encode("latin-1") + body)

    def _json(self, code, obj, extra=()):
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8", extra)

    def _cookie(self, headers):
        for part in headers.get("cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "undev_hub":
                return v
        return None

    def _signed_in(self, headers):
        if not self.hub.password:
            return True
        exp = self.hub.web_sessions.get(self._cookie(headers) or "")
        return bool(exp and exp > time.time())

    def _route(self, method, target, headers, body):
        from urllib.parse import urlsplit, parse_qs
        hub = self.hub
        u = urlsplit(target)
        route = u.path
        if route in ("/", "/index.html"):
            if method not in ("GET", "HEAD"):
                return self._json(405, {"error": "use GET"})
            return self._send(200, b"" if method == "HEAD" else WEB_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if route == "/favicon.ico":
            return self._send(204, b"", "text/plain")
        if not route.startswith("/api/"):
            return self._json(404, {"error": "not found"})
        name = route[5:]
        if method == "POST":
            if headers.get("x-undev") != "1":
                return self._json(403, {"error": "missing the X-Undev header"})
            try:
                args = json.loads(body.decode("utf-8") or "{}")
            except ValueError:
                return self._json(400, {"error": "bad JSON"})
            if not isinstance(args, dict):
                return self._json(400, {"error": "bad JSON"})
        elif method == "GET":
            args = {k: v[-1] for k, v in parse_qs(u.query).items()}
        else:
            return self._json(405, {"error": "use GET or POST"})
        if name == "hello" and method == "GET":
            return self._json(200, {"ok": True, "data": {"name": hub.name, "version": hub.version,
                                                         "auth": bool(hub.password),
                                                         "signed_in": self._signed_in(headers)}})
        if name == "login" and method == "POST":
            return self._login(args)
        if name == "logout" and method == "POST":
            hub.web_sessions.pop(self._cookie(headers) or "", None)
            return self._json(200, {"ok": True}, ["Set-Cookie: undev_hub=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict"])
        if not self._signed_in(headers):
            return self._json(401, {"error": "sign in with the hub's password"})
        try:
            if method == "GET" and name in WEB_GET:
                data = hub.handle(None, name, args, b"")
                if name == "console":           # the console ends its lines with \r
                    text = base64.b64decode(data.pop("data")).decode("utf-8", "replace")
                    data["text"] = text.replace("\r\n", "\n").replace("\r", "\n")
            elif method == "POST" and name in WEB_POST:
                if name == "serve":
                    args = {"name": args.get("name"), "real_speed": bool(args.get("real_speed")),
                            "reset": bool(args.get("reset", True))}
                data = hub.handle(None, name, args, b"")
                hub.log("[web] %s: %s%s" % (self.peer, name, " " + json.dumps(args) if args else ""))
            else:
                return self._json(404, {"error": "unknown request"})
        except HubError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:
            hub.log("[web] %s: %s failed: %s" % (self.peer, name, e))
            return self._json(500, {"error": "%s: %s" % (e.__class__.__name__, e)})
        return self._json(200, {"ok": True, "data": data})

    def _login(self, args):
        hub = self.hub
        if not hub.password:
            return self._json(200, {"ok": True})
        pw = str(args.get("password") or "").encode("utf-8")
        if not hmac.compare_digest(pw, hub.password.encode("utf-8")):
            time.sleep(1.0)
            hub.log("[web] %s: wrong password" % self.peer)
            return self._json(401, {"error": "wrong password"})
        now = time.time()
        hub.web_sessions = {k: v for k, v in hub.web_sessions.items() if v > now}
        tok = os.urandom(24).hex()
        age = WEB_SESSION_DAYS * 86400
        hub.web_sessions[tok] = now + age
        hub.log("[web] %s signed in" % self.peer)
        return self._json(200, {"ok": True},
                          ["Set-Cookie: undev_hub=%s; Max-Age=%d; Path=/; HttpOnly; SameSite=Strict" % (tok, age)])


WEB_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>undev hub</title>
<style>
:root { --bg:#f6f5f2; --card:#fff; --ink:#1d1d1b; --muted:#6b6a66; --line:#e3e1db; --accent:#2f6fde;
        --accent-ink:#fff; --on:#e8f0ff; --err:#b3261e; --ok:#1e7b34; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#151514; --card:#1f1f1d; --ink:#ecebe7; --muted:#a3a19b; --line:#33322f; --accent:#6c9cff;
          --accent-ink:#0d1b33; --on:#1d2b47; --err:#ff8a80; --ok:#7bd88f; } }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink);
       font: 15px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
header { padding: 18px 16px 6px; max-width: 760px; margin: 0 auto; }
h1 { font-size: 20px; margin: 0; }
h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); margin: 0 0 10px; }
main { max-width: 760px; margin: 0 auto; padding: 6px 12px 40px; }
section { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 14px; margin: 10px 0; }
.muted { color: var(--muted); }
.big { font-size: 17px; font-weight: 600; word-break: break-word; }
.facts { margin-top: 4px; }
.row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
button { font: inherit; border: 1px solid var(--line); background: var(--card); color: var(--ink);
         border-radius: 9px; padding: 9px 13px; min-height: 42px; cursor: pointer; }
button:disabled { opacity: .45; cursor: default; }
button.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-ink); font-weight: 600; }
button.tog.on { background: var(--on); border-color: var(--accent); font-weight: 600; }
button.small { min-height: 32px; padding: 4px 11px; font-size: 13px; }
.headrow { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
.headrow h2 { margin: 0; }
input[type=password], input[type=search] { font: inherit; width: 100%; padding: 10px 12px; border-radius: 9px;
         border: 1px solid var(--line); background: var(--bg); color: var(--ink); }
label { display: inline-flex; align-items: center; gap: 6px; margin: 10px 14px 0 0; }
ul { list-style: none; margin: 10px 0 0; padding: 0; }
li { display: flex; gap: 10px; align-items: center; justify-content: space-between; padding: 10px 0;
     border-top: 1px solid var(--line); }
li:first-child { border-top: 0; }
.ginfo { min-width: 0; }
.gname { font-weight: 600; word-break: break-word; }
.gbtns { display: flex; gap: 6px; flex-shrink: 0; }
pre { margin: 10px 0 0; max-height: 300px; overflow: auto; font: 12px/1.4 ui-monospace, Menlo, Consolas, monospace;
      white-space: pre-wrap; word-break: break-word; }
summary { cursor: pointer; font-weight: 600; }
#msg { min-height: 1.4em; margin: 6px 4px; }
.err { color: var(--err); } .ok { color: var(--ok); }
form { display: flex; gap: 8px; }
</style>
</head>
<body>
<header><h1 id="name">undev hub</h1><div id="sub" class="muted">connecting&#8230;</div></header>
<main>
<p id="msg"></p>
<section id="login" hidden>
  <h2>Sign in</h2>
  <form id="loginf"><input type="password" id="pw" autocomplete="current-password" placeholder="The hub's password">
  <button class="primary">Sign in</button></form>
  <p id="loginerr" class="err"></p>
</section>
<div id="app" hidden>
<section>
  <h2>Disc drive</h2>
  <div id="serving"><div class="muted">Nothing served.</div></div>
  <div class="row">
    <button id="b_eject" data-need="serving">Eject / Load</button>
    <button id="b_stop" data-need="serving">Stop</button>
  </div>
  <div class="row">
    <button class="tog" data-tog="retry" data-need="serving" title="Every read fails with 'unrecovered read error'">Retry errors</button>
    <button class="tog" data-tog="fatal" data-need="serving" title="Reads and seeks fail with 'motor stopped'">Fatal errors</button>
    <button class="tog" data-tog="pause" data-need="serving" title="The console waits for disc data">Pause</button>
    <button class="tog" data-tog="real_speed" data-need="serving" title="Reads take as long as on a real drive">Real speed</button>
  </div>
</section>
<section>
  <h2>Console</h2>
  <div class="row">
    <button id="b_reset" title="ODEM's Reset">Reset</button>
    <button id="b_creset" title="Like the console's own Reset button">Console reset</button>
    <button id="bootb" title="Load the NDEV's USB chip programs and FPGAs">Boot NDEV</button>
  </div>
</section>
<section>
  <div class="headrow"><h2>Games on the hub</h2><button id="b_games" class="small">Refresh</button></div>
  <input type="search" id="filter" placeholder="Filter by name or ID">
  <div><label><input type="checkbox" id="opt_reset" checked> Reset after loading</label>
  <label><input type="checkbox" id="opt_speed"> Real drive speed</label></div>
  <ul id="games"></ul>
</section>
<section><details id="logd"><summary>Hub log</summary><pre id="log"></pre></details></section>
<section><details id="cond"><summary>Debug output (OSReport)</summary><pre id="con"></pre>
  <p class="muted" id="conerr"></p></details></section>
<p class="muted" style="text-align:center"><button id="b_logout" hidden>Sign out</button></p>
</div>
</main>
<script>
"use strict";
const $ = s => document.querySelector(s);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls;
  if (text !== undefined && text !== null) e.textContent = text; return e; };
let st = null, games = [], logNext = 0, conNext = 0, timer = null, auth = false;

async function api(name, body) {
  const opt = body === undefined ? {} : { method: "POST",
    headers: { "Content-Type": "application/json", "X-Undev": "1" }, body: JSON.stringify(body) };
  const r = await fetch("/api/" + name, opt);
  let j = {};
  try { j = await r.json(); } catch (e) { }
  if (r.status === 401 && name !== "login") { showLogin(); throw new Error(j.error || "Sign in first"); }
  if (!r.ok) throw new Error(j.error || ("HTTP " + r.status));
  return j.data;
}
function say(t, ok) { const m = $("#msg"); m.textContent = t || ""; m.className = ok ? "ok" : "err"; }
async function act(name, body, done) {
  try { say(done ? done.replace(/$/, "\u2026") : "", true); await api(name, body || {});
        if (done) say(done, true); await refresh(); } catch (e) { say(e.message); }
}
function showLogin() { $("#login").hidden = false; $("#app").hidden = true;
  if (timer) { clearInterval(timer); timer = null; } $("#pw").focus(); }
function human(n) { const u = ["B", "KB", "MB", "GB"]; let i = 0;
  while (n >= 1000 && i < 3) { n /= 1000; i++; } return (i ? n.toFixed(1) : n) + " " + u[i]; }
function append(pre, text) {
  const atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 8;
  pre.textContent = (pre.textContent + text).slice(-80000);
  if (atEnd) pre.scrollTop = pre.scrollHeight;
}
function render() {
  const s = st.serving;
  $("#name").textContent = st.name;
  document.title = st.name + " \u00b7 undev hub";
  $("#sub").textContent = "undev " + st.version + " \u00b7 NDEV " + (st.booting ? "booting" : st.booted ? "ready" : "not booted")
    + " \u00b7 " + st.clients.length + " PC" + (st.clients.length === 1 ? "" : "s") + " connected";
  const sv = $("#serving"); sv.textContent = "";
  if (s) {
    sv.append(el("div", "big", s.name));
    sv.append(el("div", "muted", [s.game_id, s.title].filter(Boolean).join(" \u00b7 ") + (s.remote ? " \u00b7 from " + s.remote : "")));
    const f = ["cover " + s.cover, s.reads + " reads", human(s.bytes)];
    if (s.speed) f.push((s.speed / 1e6).toFixed(1) + " MB/s");
    if (s.streaming) f.push("streaming audio");
    if (s.paused) f.push("paused");
    if (s.errors) f.push(s.errors + " errors on");
    sv.append(el("div", "facts", f.join(" \u00b7 ")));
  } else sv.append(el("div", "muted", "Nothing served. Pick a game below."));
  document.querySelectorAll("[data-need=serving]").forEach(b => b.disabled = !s);
  const on = { retry: s && s.errors === "retry", fatal: s && s.errors === "fatal", pause: s && s.paused, real_speed: s && s.real_speed };
  document.querySelectorAll(".tog").forEach(b => b.classList.toggle("on", !!on[b.dataset.tog]));
  $("#bootb").disabled = st.booted || st.booting;
  document.querySelectorAll(".swap").forEach(b => b.hidden = !s);
}
function renderGames() {
  const ul = $("#games"); ul.textContent = "";
  const f = $("#filter").value.toLowerCase();
  const list = games.filter(g => !f || [g.name, g.game_id, g.title].join(" ").toLowerCase().includes(f));
  if (!list.length) ul.append(el("li", "muted", games.length ? "No game matches." : "No discs in the hub's games folder yet."));
  for (const g of list) {
    const li = el("li"), info = el("div", "ginfo"), btns = el("div", "gbtns");
    info.append(el("div", "gname", g.title || g.name));
    info.append(el("div", "muted", [g.name, g.game_id, g.type || g.kind].filter(Boolean).join(" \u00b7 ")
      + (g.retail ? " \u00b7 convert it on a PC first" : "")));
    const serve = el("button", "primary", "Serve");
    serve.onclick = () => act("serve", { name: g.name, reset: $("#opt_reset").checked, real_speed: $("#opt_speed").checked }, "Serving " + g.name);
    const swap = el("button", "swap", "Change to");
    swap.title = "Eject, put this disc in and close the cover";
    swap.onclick = () => act("drive", { action: "swap", name: g.name }, "Changing to " + g.name);
    swap.hidden = !(st && st.serving);
    serve.disabled = swap.disabled = !!g.retail;
    btns.append(serve, swap); li.append(info, btns); ul.append(li);
  }
}
async function loadGames() {
  try { const g = await api("games"); games = g.games; renderGames(); if (g.note) say(g.note); } catch (e) { say(e.message); }
}
async function refresh() {
  try {
    st = await api("status"); $("#login").hidden = true; $("#app").hidden = false; render();
    if ($("#logd").open) {
      const lg = await api("log?since=" + logNext);
      if (lg.lines.length) append($("#log"), lg.lines.map(x => new Date(x[1] * 1000).toLocaleTimeString() + "  " + x[2]).join("\n") + "\n");
      logNext = lg.next;
    }
    if ($("#cond").open) {
      const c = await api("console?since=" + conNext);
      if (c.text) append($("#con"), c.text);
      conNext = c.next;
      $("#conerr").textContent = c.error || (c.source ? "From " + c.source : "");
    }
  } catch (e) { if ($("#login").hidden) say(e.message); }
}
async function start() {
  try {
    const h = (await (await fetch("/api/hello")).json()).data;
    $("#name").textContent = h.name; auth = h.auth; $("#b_logout").hidden = !h.auth;
    if (h.auth && !h.signed_in) { showLogin(); $("#sub").textContent = "undev " + h.version; return; }
  } catch (e) { say("Can't reach the hub."); return; }
  await refresh(); loadGames();
  if (!timer) timer = setInterval(() => { if (!document.hidden) refresh(); }, 1500);
}
$("#loginf").onsubmit = async ev => {
  ev.preventDefault();
  try { await api("login", { password: $("#pw").value }); $("#pw").value = ""; $("#loginerr").textContent = ""; start(); }
  catch (e) { $("#loginerr").textContent = e.message; }
};
$("#b_eject").onclick = () => act("drive", { action: "eject_load" });
$("#b_stop").onclick = () => act("stop", {}, "Stopped");
document.querySelectorAll(".tog").forEach(b => b.onclick = () => {
  const s = st && st.serving; if (!s) return; const k = b.dataset.tog;
  if (k === "retry" || k === "fatal") act("drive", { action: "errors", mode: s.errors === k ? null : k });
  else if (k === "pause") act("drive", { action: "pause", on: !s.paused });
  else act("drive", { action: "real_speed", on: !s.real_speed });
});
$("#b_reset").onclick = () => act("reset", { console: false }, "Reset");
$("#b_creset").onclick = () => act("reset", { console: true }, "Console reset");
$("#bootb").onclick = () => act("boot", {}, "Booted");
$("#b_games").onclick = loadGames;
$("#filter").oninput = renderGames;
$("#logd").ontoggle = () => { if ($("#logd").open) refresh(); };
$("#cond").ontoggle = () => { if ($("#cond").open) refresh(); };
$("#b_logout").onclick = async () => { try { await api("logout", {}); } catch (e) { } showLogin(); };
document.addEventListener("visibilitychange", () => { if (!document.hidden && timer) refresh(); });
start();
</script>
</body>
</html>
"""


# ----------------------------------------------------------------------------- on the client
class HubClient:
    """A connection to a hub. Calls are thread-safe."""

    def __init__(self, host, port=PORT, password=None, timeout=5.0):
        self.host, self.port, self.password = host, port, password
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.lock = threading.Lock()
        self.waiting = {}
        self.cond = threading.Condition()
        self.next_id = 1
        self.closed = False
        self.reader = None                  # read(off, n) -> bytes, for a disc served from here
        self.reads_served = 0
        hello, _ = recv_msg(self.sock)
        if hello.get("t") != "hello":
            self.sock.close()
            raise HubError("%s:%d isn't an undev hub" % (host, port))
        self.name, self.version = hello.get("name"), hello.get("version")
        self.needs_password = bool(hello.get("auth"))
        if self.needs_password and not password:
            self.sock.close()
            raise HubError("the hub %s needs a password" % self.name)
        send_msg(self.sock, {"t": "auth", "mac": _mac(password, hello.get("nonce", ""))})
        ans, _ = recv_msg(self.sock)
        if ans.get("t") != "welcome":
            self.sock.close()
            raise HubError("the hub refused the connection: %s" % ans.get("error", "?"))
        self.sock.settimeout(None)
        self.thread = threading.Thread(target=self._recv_loop, daemon=True)
        self.thread.start()

    def _recv_loop(self):
        try:
            while True:
                msg, payload = recv_msg(self.sock)
                t = msg.get("t")
                if t == "res":
                    with self.cond:
                        self.waiting[msg.get("id")] = (msg, payload)
                        self.cond.notify_all()
                elif t == "read":
                    self._serve_read(msg)
        except (ConnectionError, OSError, ValueError):
            pass
        finally:
            with self.cond:
                self.closed = True
                self.cond.notify_all()

    def _serve_read(self, msg):
        rid, off, n = msg.get("id"), int(msg.get("off", 0)), int(msg.get("len", 0))
        try:
            if not self.reader:
                raise HubError("no disc is being served from here")
            data = self.reader(off, n)
            self.reads_served += 1
            send_msg(self.sock, {"t": "data", "id": rid}, data, lock=self.lock)
        except Exception as e:
            send_msg(self.sock, {"t": "data", "id": rid, "error": str(e)}, lock=self.lock)

    def call_bin(self, op, timeout=30.0, payload=b"", **args):
        """(data, raw bytes) for a request whose answer may carry bytes."""
        with self.cond:
            if self.closed:
                raise HubError("the connection to %s is closed" % self.name)
            rid = self.next_id
            self.next_id += 1
        send_msg(self.sock, {"t": "req", "id": rid, "op": op, "args": args}, payload, lock=self.lock)
        end = time.monotonic() + timeout
        with self.cond:
            while rid not in self.waiting:
                left = end - time.monotonic()
                if self.closed or left <= 0:
                    raise HubError("the hub didn't answer" if not self.closed else
                                   "the connection to %s closed" % self.name)
                self.cond.wait(left)
            res, data = self.waiting.pop(rid)
        if not res.get("ok"):
            raise HubError(res.get("error") or "failed")
        return res.get("data"), data

    def call(self, op, timeout=30.0, payload=b"", **args):
        return self.call_bin(op, timeout, payload, **args)[0]

    # conveniences
    def status(self):
        return self.call("status")

    def games(self):
        return self.call("games", timeout=120)

    def serve(self, name, real_speed=False, reset=True, password=None):
        return self.call("serve", name=name, real_speed=real_speed, reset=reset, password=password)

    def serve_local(self, read, size, name, real_speed=False, reset=True):
        """Serve a disc from this PC: read(off, n) -> bytes is called as the console reads."""
        self.reader = read
        return self.call("serve", remote=True, size=size, name=name, real_speed=real_speed, reset=reset)

    def stop(self):
        r = self.call("stop")
        return r

    def drive(self, action, **kw):
        return self.call("drive", action=action, **kw)

    def reset(self, console=False):
        return self.call("reset", console=console)

    def boot(self):
        return self.call("boot", timeout=120)

    def log(self, since=0):
        return self.call("log", since=since)

    def upload(self, path, name=None, progress=None, cancel=None, overwrite=False):
        name = name or os.path.basename(path)
        size = os.path.getsize(path)
        self.call("upload_begin", name=name, size=size, overwrite=overwrite)
        sha = hashlib.sha256()
        done = 0
        try:
            with open(path, "rb") as f:
                while True:
                    if cancel and cancel():
                        raise HubError("cancelled")
                    b = f.read(CHUNK)
                    if not b:
                        break
                    sha.update(b)
                    self.call("upload_chunk", payload=b, timeout=120)
                    done += len(b)
                    if progress:
                        progress(done, size)
            return self.call("upload_end", sha256=sha.hexdigest(), timeout=120)
        except BaseException:
            try:
                self.call("upload_abort")
            except Exception:
                pass
            raise

    def events(self, since=0, session=None):
        return self.call("events", since=since, session=session, timeout=10)

    def disc_map(self):
        return self.call("disc_map", timeout=120)

    def symbols(self):
        """(bytes, name) of the served game's symbol file on the hub, or (None, None)."""
        info, data = self.call_bin("symbols", timeout=120)
        return (data, info["name"]) if info else (None, None)

    def console(self, since=0):
        """(new bytes, next offset, error, source) of the console's debug output on the hub."""
        r = self.call("console", since=since, timeout=10)
        return base64.b64decode(r["data"]), r["next"], r.get("error"), r.get("source")

    def peek(self):
        return [(n, base64.b64decode(d)) for n, d in self.call("peek", timeout=30)]

    def close(self):
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class HubDisc:
    """The disc a hub serves, as the monitor sees it: its name and size (local: the image, when
    it's served from this PC)."""

    def __init__(self, name, size, gen, local=None):
        self.name, self.size, self.gen, self.local = name, size, gen, local
        self.path = getattr(local, "path", None)


class HubDrive:
    """What the GUI's disc access monitor needs from a disc a hub serves, with the same names a
    local undev.DriveEmulator has: `access` (time, kind, offset, length, seconds, bytes from the
    cache, error), filled by feed(); `img`, which changes with the disc; and disc_map()."""

    def __init__(self, client, session, local_img=None):
        self.client, self.session, self.local_img = client, session, local_img
        self.access = collections.deque(maxlen=50000)
        self.img = None
        self.next = 0
        self.skew = 0.0                   # this PC's clock minus the hub's

    def feed(self, res):
        """Take an "events" answer; False if it's for another serving session."""
        if not res.get("serving") or res.get("session") != self.session:
            return False
        self.skew = time.time() - float(res.get("now") or time.time())
        d = res["disc"]
        if self.img is None or d["gen"] != self.img.gen:
            local = self.local_img if d.get("mine") else None
            self.img = HubDisc(d["name"], d["size"], d["gen"], local)
        for gen, t, kind, off, n, secs, cached, err in res["events"]:
            self.access.append((t + self.skew, kind, off, n, secs, cached, err))
        self.next = res["next"]
        return True

    def disc_map(self, key_files=()):
        """A discbuild.DiscMap: made here from the image when the disc is on this PC (with this
        PC's key files), else the hub's."""
        from .discbuild import DiscMap, disc_map
        img = self.img
        if img is not None and img.local is not None:
            return disc_map(img.local, key_files)
        m = self.client.disc_map()
        return DiscMap([tuple(r) for r in m["outer"]], [tuple(r) for r in m["inner"]], m["part"], m["hashed"],
                       m["size"], m["note"], m.get("key_file"), m.get("files"))


def probe(host, port=PORT, timeout=2.0):
    """What a hub says before a client signs in: {'name', 'version', 'auth'}."""
    s = socket.create_connection((host, port), timeout=timeout)
    try:
        s.settimeout(timeout)
        hello, _ = recv_msg(s)
    finally:
        s.close()
    if hello.get("t") != "hello":
        raise HubError("%s:%d isn't an undev hub" % (host, port))
    return {"name": hello.get("name"), "version": hello.get("version"), "auth": bool(hello.get("auth"))}


def discover(timeout=1.0, targets=None, port=PORT):
    """Hubs that answer on the local network: [{'name', 'host', 'port', 'version', 'auth',
    'booted', 'serving', 'via'}]. targets: addresses to ask as well as broadcasting."""
    found = {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.1)
        dests = list(targets or []) + ["255.255.255.255"]
        for d in dests:
            try:
                s.sendto(DISCOVER, (d, port))
            except OSError:
                pass
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                data, addr = s.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                info = json.loads(data.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(info, dict) and info.get("undev"):
                key = (addr[0], int(info.get("port", port)))
                found[key] = dict(info, host=addr[0], port=key[1], via="broadcast")
    finally:
        s.close()
    for h in _zeroconf_browse(min(timeout, 1.5)):
        found.setdefault((h["host"], h["port"]), h)
    return sorted(found.values(), key=lambda h: (str(h.get("name")).lower(), h["host"]))


def _zeroconf_browse(timeout):
    try:
        from zeroconf import Zeroconf, ServiceBrowser
    except ImportError:
        return []
    out = []
    try:
        zc = Zeroconf()
    except Exception:
        return []
    names = []

    class L:
        def add_service(self, z, t, n):
            names.append(n)

        def update_service(self, z, t, n):
            pass

        def remove_service(self, z, t, n):
            pass
    try:
        ServiceBrowser(zc, SERVICE, L())
        time.sleep(timeout)
        for n in names:
            info = zc.get_service_info(SERVICE, n, 1000)
            if info and info.addresses:
                props = {k.decode(): (v or b"").decode() for k, v in (info.properties or {}).items()}
                out.append({"name": n.split("." + SERVICE)[0], "host": socket.inet_ntoa(info.addresses[0]),
                            "port": info.port, "version": props.get("version"), "auth": props.get("auth") == "1",
                            "via": "mDNS"})
    except Exception:
        pass
    finally:
        zc.close()
    return out

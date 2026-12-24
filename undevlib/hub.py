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
Discovery: a UDP datagram "UNDEV-DISCOVER 1" to port 2626; each hub answers with a JSON
object (name, port, version, auth, serving).
"""
import collections
import hashlib
import hmac
import json
import os
import queue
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
            try:
                data = hub.handle(self, str(msg.get("op")), msg.get("args") or {}, payload)
                res = {"t": "res", "id": rid, "ok": True, "data": data}
            except HubError as e:
                res = {"t": "res", "id": rid, "ok": False, "error": str(e)}
            except Exception as e:      # report it rather than drop the client
                hub.log("[hub] %s: %s failed: %s" % (self.peer, msg.get("op"), e))
                res = {"t": "res", "id": rid, "ok": False, "error": "%s: %s" % (e.__class__.__name__, e)}
            try:
                send_msg(self.sock, res, lock=self.lock)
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
            c = _Conn(self, s, peer)
            self.clients.append(c)
            self._thread(c.run)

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
                "remote": s["conn"].peer if s["conn"] else None, "mine": s["conn"] is conn,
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
                        self.waiting[msg.get("id")] = msg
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

    def call(self, op, timeout=30.0, payload=b"", **args):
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
            res = self.waiting.pop(rid)
        if not res.get("ok"):
            raise HubError(res.get("error") or "failed")
        return res.get("data")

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

    def close(self):
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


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

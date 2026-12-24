"""Check undev's disc reads against ODEM.exe's own code.

Runs ODEM.exe's read command, data pump and read-ahead (its machine code, in an x86
emulator) side by side with undev's DriveEmulator, on the same random sequences of reads,
idle time, disc errors, cover changes and Offset commands, and compares after every step:
the bytes sent to the console, the error, the drive state and the read-ahead cache (its
range, ring positions, read-ahead flag and contents).

    python test_odem_diff.py NDEV-FOLDER [--steps 20000] [--seeds 1,2,3]
    python test_odem_diff.py path/to/ODEM.exe ...

Needs:  pip install unicorn
ODEM.exe is read from your NDEV folder's installer (ND-Installer-*/data1.hdr) or an
installed copy; nothing of Nintendo's is part of undev, and the x86 code only ever runs
inside the emulator, with its file, USB and Windows calls answered by this script.
"""
import argparse, glob, os, random, struct, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import undev as nt                                   # noqa: E402
import test_undev_mock as tm                         # noqa: E402

try:
    from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE, UC_HOOK_MEM_UNMAPPED
    from unicorn.x86_const import (UC_X86_REG_EAX, UC_X86_REG_ECX, UC_X86_REG_EDI, UC_X86_REG_ESP,
                                   UC_X86_REG_EIP)
except ImportError:
    Uc = None

# ODEM.exe 1.1.0.0 (the NDEV-20100303 package): what this script calls and answers
F_READ_CMD, F_PUMP, F_PREFETCH = 0x4090A0, 0x4093F0, 0x409970
STUBS = {  # address: (name, bytes of arguments popped by the callee)
    0x403B80: ("disc_size", 4), 0x403B40: ("read_file", 16), 0x407310: ("write_di_fifo", 8),
    0x408C20: ("pause_wait", 0), 0x407970: ("timing_wait", 0), 0x4025D6: ("new", 0),
    0x4025C4: ("delete", 0), 0x40304E: ("cookie_check", 0), 0x40BB64: ("throw", 0),
    0x403C20: ("log", 8)}
IAT = {0x40D030: ("GetCurrentThread", 0), 0x40D034: ("GetThreadPriority", 4),
       0x40D038: ("SetThreadPriority", 8), 0x40D084: ("Sleep", 4),
       0x40D02C: ("QueryPerformanceCounter", 4), 0x40D73C: ("timeGetTime", 0),
       0x40D690: ("sprintf", 0)}
# emulator object fields
O_CFG, O_FIFO, O_STATE, O_ERR, O_LASTERR = 0x08, 0x168, 0x1A0, 0x1A4, 0x1A8
O_BASE, O_SUB, O_REMAIN, O_ADDR, O_HEAD, O_TIMED, O_RING = 0x1D0, 0x1D8, 0x1DC, 0x1E0, 0x1C8, 0x1F8, 0x1FC
O_END, O_START, O_WR, O_RD, O_LAST, O_PREFETCH, O_GATE = 0x200, 0x208, 0x210, 0x214, 0x218, 0x21C, 0x224
C_PAUSE, C_ERRMODE, C_TIMING, C_LOG = 0x14, 0x20, 0x24, 0x64

BASE = 0x400000
STACK, STACK_SIZE = 0x00100000, 0x00100000
OBJ, CFG, CMD = 0x00300000, 0x00301000, 0x00302000
RING, HEAP, STUB = 0x10000000, 0x20000000, 0x70000000
SENTINEL = 0x7FFF0000


def find_odem(path):
    """ODEM.exe's bytes from a file, an installed copy or the installer in an NDEV folder."""
    if os.path.isfile(path):
        return open(path, "rb").read()
    for p in glob.glob(os.path.join(path, "**", "ODEM.exe"), recursive=True):
        return open(p, "rb").read()
    from undevlib.ishield import Cabinet
    for hdr in sorted(glob.glob(os.path.join(path, "**", "ND-Installer-*", "data1.hdr"), recursive=True)):
        c = Cabinet(hdr)
        for f in c.files:
            if f["name"].lower() == "odem.exe":
                return c.read(f)
    return None


def load_pe(data, base=None):
    """[(virtual address, bytes)] for the headers and each section, and the image size."""
    base = BASE if base is None else base
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    nsec = struct.unpack_from("<H", data, pe + 6)[0]
    opt = struct.unpack_from("<H", data, pe + 20)[0]
    size_img = struct.unpack_from("<I", data, pe + 24 + 56)[0]
    hdr_size = struct.unpack_from("<I", data, pe + 24 + 60)[0]
    out = [(base, data[:hdr_size])]
    for i in range(nsec):
        s = pe + 24 + opt + 40 * i
        vsize, va, rsize, rptr = struct.unpack_from("<IIII", data, s + 8)
        out.append((base + va, data[rptr:rptr + min(rsize, vsize or rsize)]))
    return out, size_img


class OdemCore:
    """ODEM's read command, pump and read-ahead running in Unicorn."""

    def __init__(self, exe, disc):
        self.disc = disc
        self.uc = uc = Uc(UC_ARCH_X86, UC_MODE_32)
        secs, size_img = load_pe(exe)
        uc.mem_map(BASE, (size_img + 0xFFF) & ~0xFFF)
        for va, b in secs:
            uc.mem_write(va, b)
        self._patch_fs(exe, secs)
        uc.mem_map(STACK, STACK_SIZE)
        uc.mem_map(OBJ, 0x3000)
        uc.mem_map(RING, nt.CACHE_RING)
        uc.mem_map(HEAP, 0x01000000)
        uc.mem_map(STUB, 0x1000)
        uc.mem_map(SENTINEL, 0x1000)
        self.heap = HEAP
        self.fifo = bytearray()
        self.writes = []
        self.calls = {}
        for a, (name, pop) in STUBS.items():
            uc.hook_add(UC_HOOK_CODE, self._stub, (name, pop), begin=a, end=a)
        for k, (iat, (name, pop)) in enumerate(IAT.items()):
            a = STUB + 0x10 * k
            uc.mem_write(iat, struct.pack("<I", a))
            uc.hook_add(UC_HOOK_CODE, self._stub, (name, pop), begin=a, end=a)
        uc.hook_add(UC_HOOK_MEM_UNMAPPED, self._unmapped)
        self.w32(OBJ + O_CFG, CFG)
        self.w32(OBJ + O_RING, RING)
        self.w32(OBJ + O_ERR, 0xFFFFFFFF)
        self.w32(OBJ + O_FIFO, 0x40)                 # the DI FIFO always has room

    # memory helpers
    def r32(self, a):
        return struct.unpack("<I", self.uc.mem_read(a, 4))[0]

    def r64(self, a):
        return struct.unpack("<Q", self.uc.mem_read(a, 8))[0]

    def w32(self, a, v):
        self.uc.mem_write(a, struct.pack("<I", v & 0xFFFFFFFF))

    def w64(self, a, v):
        self.uc.mem_write(a, struct.pack("<Q", v & 0xFFFFFFFFFFFFFFFF))

    def _patch_fs(self, exe, secs):
        """The pump sets up a structured-exception frame through fs:[0]; give it plain
        moves instead (there's no Windows thread block here)."""
        code = bytes(self.uc.mem_read(F_READ_CMD, 0x409B00 - F_READ_CMD))
        for pat, new in ((b"\x64\xA1\x00\x00\x00\x00", b"\xB8\x00\x00\x00\x00\x90"),   # mov eax, fs:[0]
                         (b"\x64\x89\x25\x00\x00\x00\x00", b"\x90" * 7),                 # mov fs:[0], esp
                         (b"\x64\x89\x0D\x00\x00\x00\x00", b"\x90" * 7)):                # mov fs:[0], ecx
            k = code.find(pat)
            while k >= 0:
                self.uc.mem_write(F_READ_CMD + k, new)
                k = code.find(pat, k + 1)

    def _unmapped(self, uc, access, addr, size, value, _):
        raise RuntimeError("ODEM code touched unmapped memory at %#x (eip %#x)" % (addr, uc.reg_read(UC_X86_REG_EIP)))

    def _stub(self, uc, addr, size, info):
        name, pop = info
        esp = uc.reg_read(UC_X86_REG_ESP)
        ret = self.r32(esp)
        arg = lambda n: self.r32(esp + 4 + 4 * n)    # noqa: E731
        self.calls[name] = self.calls.get(name, 0) + 1
        eax = 0
        if name == "disc_size":
            self.w64(arg(0), len(self.disc))
            eax = 1
        elif name == "read_file":
            off, dst, n, got = self.r64(arg(0)), arg(1), arg(2), arg(3)
            data = self.disc[off:off + n] if off < len(self.disc) else b""
            uc.mem_write(dst, bytes(data))
            self.w32(got, len(data))
            eax = 1
        elif name == "write_di_fifo":
            n, ptr = arg(0), arg(1)
            self.fifo += uc.mem_read(ptr, n)
            self.writes.append(n)
            eax = 0
        elif name == "new":
            n = arg(0)
            eax, self.heap = self.heap, self.heap + ((n + 15) & ~15)
        elif name == "throw":
            raise RuntimeError("ODEM code threw an exception")
        elif name == "GetThreadPriority":
            eax = 0
        elif name in ("QueryPerformanceCounter",):
            self.w64(arg(0), 0)
            eax = 1
        elif name == "sprintf":
            raise RuntimeError("ODEM tried to log (logging should be off)")
        uc.reg_write(UC_X86_REG_EAX, eax)
        uc.reg_write(UC_X86_REG_ESP, esp + 4 + pop)
        uc.reg_write(UC_X86_REG_EIP, ret)

    def _call(self, fn, args=(), ecx=0):
        uc = self.uc
        esp = STACK + STACK_SIZE - 0x100
        for a in reversed(args):
            esp -= 4
            self.w32(esp, a)
        esp -= 4
        self.w32(esp, SENTINEL)
        uc.reg_write(UC_X86_REG_ESP, esp)
        uc.reg_write(UC_X86_REG_EDI, OBJ)
        uc.reg_write(UC_X86_REG_ECX, ecx)
        uc.emu_start(fn, SENTINEL, count=5_000_000)
        # ODEM's loop, after each step: remember a new error and clear it
        err = self.r32(OBJ + O_ERR)
        if err != 0xFFFFFFFF:
            self.w32(OBJ + O_LASTERR, err)
            self.w32(OBJ + O_ERR, 0xFFFFFFFF)
            return err
        return None

    # what the script drives
    def read_cmd(self, c):
        self.uc.mem_write(CMD, bytes(c))
        return self._call(F_READ_CMD, ecx=CMD)

    def pump(self):
        return self._call(F_PUMP, (OBJ,))

    def prefetch(self):
        return self._call(F_PREFETCH)

    def remaining(self):
        return self.r32(OBJ + O_REMAIN)

    def prefetching(self):
        return self.r32(OBJ + O_PREFETCH) != 0

    def set_mode(self, mode):
        self.w32(CFG + C_ERRMODE, {None: 0, "retry": 1, "fatal": 2}[mode])

    def set_state(self, st):
        self.w32(OBJ + O_STATE, st)

    def set_timing(self, on):
        self.w32(CFG + C_TIMING, int(on))

    def retry_clear(self):
        for o in (O_END, O_END + 4, O_START, O_START + 4, O_WR, O_RD):
            self.w32(OBJ + o, 0)

    def offset_clear(self):                          # what 0xD9 does to the cache
        self.retry_clear()
        self.w32(OBJ + O_PREFETCH, 0)

    def snapshot(self):
        return {"start": self.r64(OBJ + O_START), "end": self.r64(OBJ + O_END), "rd": self.r32(OBJ + O_RD),
                "wr": self.r32(OBJ + O_WR), "last": self.r32(OBJ + O_LAST),
                "prefetch": self.r32(OBJ + O_PREFETCH) != 0, "remaining": self.r32(OBJ + O_REMAIN),
                "addr": self.r64(OBJ + O_ADDR) if self.r32(OBJ + O_REMAIN) else None,
                "state": self.r32(OBJ + O_STATE), "gate": self.r32(OBJ + O_GATE) != 0,
                "lasterr": self.r32(OBJ + O_LASTERR),
                # (ODEM leaves this set after a read fails; the next read sets it again)
                "timed": self.r32(OBJ + O_TIMED) != 0 if self.r32(OBJ + O_REMAIN) else None,
                "head": self.r64(OBJ + O_HEAD)}

    def ring(self):
        return bytes(self.uc.mem_read(RING, nt.CACHE_RING))


class UndevCore:
    """The same steps on undev's DriveEmulator."""

    def __init__(self, disc, path):
        self.fake = tm.FakeDIBridge()
        di = nt.DIBridge(self.fake)
        di.open()
        self.emu = nt.DriveEmulator(di, nt.DiscImage(path), loaded=True, out=lambda *a: None)
        self.emu.state = nt.ST_READY
        self.emu.last_error = 0
        self.emu._wait_until = lambda deadline: None     # timing is compared, not waited for
        self.writes = []
        reply = self.emu.reply

        def rec(data):
            self.writes.append(len(data))
            reply(data)
        self.emu.reply = rec

    def _done(self):
        e = self.emu
        err = e.err
        if err is not None:
            e.last_error = err
            e.err = None
        return err

    def read_cmd(self, c):
        self.emu.dispatch(c)
        return self._done()

    def pump(self):
        self.emu.pump()
        return self._done()

    def prefetch(self):
        self.emu.prefetch()
        return self._done()

    def remaining(self):
        return self.emu.pending[1] if self.emu.pending else 0

    def prefetching(self):
        return self.emu.cache.prefetch

    def set_mode(self, mode):
        self.emu.error_mode = mode

    def set_state(self, st):
        self.emu.state = st

    def set_timing(self, on):
        self.emu.real_speed = on

    def retry_clear(self):
        self.emu.cache.clear_range()

    def offset_clear(self):
        self.emu.cache.clear()

    @property
    def fifo(self):
        return self.fake.fifo

    def snapshot(self):
        c, e = self.emu.cache, self.emu
        return {"start": c.start, "end": c.end, "rd": c.rd, "wr": c.wr, "last": c.last,
                "prefetch": c.prefetch, "remaining": self.remaining(),
                "addr": e.pending[0] if e.pending else None, "state": e.state, "gate": e.id_just_read,
                "lasterr": e.last_error, "timed": (e.deadline is not None) if e.pending else None,
                "head": e.head}

    def ring(self):
        return bytes(self.emu.cache.ring)


def run(exe, steps, seed, size, log_every=0):
    rnd = random.Random(seed)
    disc = bytearray(rnd.getrandbits(8 * size).to_bytes(size, "little"))
    disc[0:6] = b"RABAZZ"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".iso")
    tmp.write(disc)
    tmp.close()
    o, u = OdemCore(exe, bytes(disc)), UndevCore(disc, tmp.name)
    stats = {"reads": 0, "bytes": 0, "pumps": 0, "prefetches": 0, "errors": 0, "mode": 0, "state": 0,
             "offset": 0, "timing": 0}
    mode, state = None, nt.ST_READY

    def check(what, step):
        so, su = o.snapshot(), u.snapshot()
        so["lasterr"] &= 0xFFFFFFFF
        if so != su:
            diff = {k: (so[k], su[k]) for k in so if so[k] != su[k]}
            raise AssertionError("seed %d step %d (%s): ODEM and undev differ: %s" % (seed, step, what, diff))
        if o.writes != u.writes:
            raise AssertionError("seed %d step %d (%s): writes to the DI FIFO differ: ODEM %s, undev %s"
                                 % (seed, step, what, o.writes[:12], u.writes[:12]))
        stats["bytes"] += len(o.fifo)
        o.writes.clear()
        u.writes.clear()
        if o.fifo != u.fifo:
            n = next((i for i, (a, b) in enumerate(zip(o.fifo, u.fifo)) if a != b), min(len(o.fifo), len(u.fifo)))
            raise AssertionError("seed %d step %d (%s): data sent differs at byte %#x (ODEM %d bytes, undev %d)"
                                 % (seed, step, what, n, len(o.fifo), len(u.fifo)))
        o.fifo.clear()
        u.fifo.clear()

    def both(fn, *a):
        eo, eu = getattr(o, fn)(*a), getattr(u, fn)(*a)
        if eo != eu:
            raise AssertionError("seed %d: %s gave error %r in ODEM, %r in undev" % (seed, fn, eo, eu))
        if eo:
            stats["errors"] += 1
        return eo

    def loop_step():
        """One iteration of ODEM's loop with no new command: retry errors empty the
        cache; a pending read moves on, else the read-ahead runs."""
        if mode == "retry":
            o.retry_clear(); u.retry_clear()
        if o.remaining():
            stats["pumps"] += 1
            both("pump")
        elif o.prefetching():
            stats["prefetches"] += 1
            both("prefetch")

    t0 = time.time()
    for step in range(steps):
        # disc errors and an open cover don't last long, so most reads get through
        if mode and rnd.random() < 0.3:
            mode = None
            o.set_mode(mode); u.set_mode(mode)
        if state != nt.ST_READY and rnd.random() < 0.3:
            state = nt.ST_READY
            o.set_state(state); u.set_state(state)
        r = rnd.random()
        if r < 0.55:                                   # a read, run to its end
            if rnd.random() < 0.35 and o.snapshot()["end"]:
                s = o.snapshot()
                off = s["start"] + rnd.randrange(-0x20000, 0x120000)
            else:
                off = rnd.randrange(-0x1000, size + 0x8000) if rnd.random() < 0.1 else rnd.randrange(0, size)
            off = min(max(off, 0), (1 << 34) - 4) & ~3
            n = rnd.choice((0x20, 0x40, 0x7FE0, 0x8000, 0x8020, 0x10000, 0x48000, 0x120000,
                            rnd.randrange(1, 0x2000) * 0x20, rnd.randrange(0, 0x100)))
            sub = 0x40 if rnd.random() < 0.05 else 0
            c = bytes([0xA8, 0, 0, sub]) + struct.pack(">II", off >> 2, n)
            stats["reads"] += 1
            both("read_cmd", c)
            check("read %#x+%#x" % (off, n), step)
            k = 0
            while o.remaining() or u.remaining():
                if rnd.random() < 0.02:                # something changes mid-read
                    if rnd.random() < 0.5:
                        mode = rnd.choice((None, None, "retry", "fatal"))
                        o.set_mode(mode); u.set_mode(mode)
                    else:
                        state = rnd.choice((nt.ST_READY, nt.ST_READY, nt.ST_COVER_OPEN, nt.ST_MOTOR_STOPPED))
                        o.set_state(state); u.set_state(state)
                loop_step()
                check("pump %d of read %#x+%#x" % (k, off, n), step)
                k += 1
        elif r < 0.85:                                 # idle time: read-ahead
            for _ in range(rnd.choice((1, 3, 10, 40))):
                loop_step()
            check("idle", step)
        elif r < 0.90:
            mode = rnd.choice((None,) * 6 + ("retry", "fatal"))
            o.set_mode(mode); u.set_mode(mode)
            stats["mode"] += 1
        elif r < 0.94:
            state = rnd.choice((nt.ST_READY,) * 5 + (nt.ST_COVER_OPEN, nt.ST_MOTOR_STOPPED))
            o.set_state(state); u.set_state(state)
            stats["state"] += 1
        elif r < 0.97:
            on = rnd.random() < 0.5
            o.set_timing(on); u.set_timing(on)
            stats["timing"] += 1
        else:
            o.offset_clear(); u.offset_clear()
            stats["offset"] += 1
            check("offset", step)
        if step % 50 == 0 and o.ring() != u.ring():
            raise AssertionError("seed %d step %d: the cache rings' contents differ" % (seed, step))
        if log_every and step and step % log_every == 0:
            print("  seed %d: %d steps, %.0f s" % (seed, step, time.time() - t0))
    if o.ring() != u.ring():
        raise AssertionError("seed %d: the cache rings' contents differ at the end" % seed)
    os.unlink(tmp.name)
    stats["odem_calls"] = dict(o.calls)
    return stats


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("ndev", help="NDEV folder (with ND-Installer-*), an installed NDEV folder, or ODEM.exe")
    ap.add_argument("--steps", type=int, default=4000)
    ap.add_argument("--seeds", default="1,2,3")
    ap.add_argument("--size", type=lambda x: int(x, 0), default=0x1000000, help="disc size (default 16 MiB)")
    args = ap.parse_args()
    if Uc is None:
        print("skipped: needs the Unicorn emulator (pip install unicorn)")
        return 0
    exe = find_odem(args.ndev)
    if not exe:
        print("skipped: no ODEM.exe in %s (or its installer)" % args.ndev)
        return 0
    tm.install_usb_stub()
    total = 0
    for seed in (int(s) for s in args.seeds.split(",")):
        for size in (args.size, args.size - 0x2A0):    # and a disc that ends part-way through a block
            t = time.time()
            st = run(exe, args.steps, seed, size, log_every=max(1000, args.steps // 4))
            total += args.steps
            print("seed %d, disc %#x: %d steps match: %d reads (%.0f MB sent), %d pump steps, %d read-aheads, "
                  "%d errors, %d error-mode / %d drive-state / %d timing changes, %d Offsets (%.0f s)"
                  % (seed, size, args.steps, st["reads"], st["bytes"] / 1e6, st["pumps"], st["prefetches"],
                     st["errors"], st["mode"], st["state"], st["timing"], st["offset"], time.time() - t))
    print("ODEM and undev agree on all %d steps" % total)
    return 0


if __name__ == "__main__":
    sys.exit(main())

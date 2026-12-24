"""Check undev's whole drive emulator against ODEM.exe's own code: every drive command, the
cover (eject/load) state machine, a console's drive reset, error reporting and DVD audio
streaming, including ODEM's separate audio-writer thread.

test_odem_diff.py checks reads and the read-ahead cache in depth; this one runs ODEM's
main-loop pieces the way its loop calls them (cover tick, command dispatcher, drive reset,
data pump, stream refill, read-ahead, error report) next to undev's DriveEmulator.poll_once,
on random sequences of commands (all of ODEM's opcodes, with good and bad fields), idle
loops, eject/load presses at random moments, console resets, disc errors, a playing
console draining the audio FIFO, and the audio thread's turns. After every step it compares:
the bytes sent to the console, the error, every DI bridge call (control bits, FIFO clears
and enables, audio data written), the drive and cover state (with its timing), the stream
fields, ODEM's audio queue against undev's, and the decoded audio itself.

    python test_odem_drive.py NDEV-FOLDER [--steps 4000] [--seeds 1,2,3]

Needs:  pip install unicorn
ODEM.exe comes from your NDEV folder's installer; its code only runs inside the emulator
(emu_win32.py), with its USB, file and Windows calls answered here. Not compared, on
purpose: Pause (ODEM blocks its loop inside the stream read; undev holds the read and keeps
serving), commands ODEM hands to DiExtension.dll clients (undev answers them "invalid
command"), and a buffer size of 0 after an out-of-range 0xE4 (undev uses 10).
"""
import argparse
import os
import random
import struct
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_undev_mock as tm       # noqa: E402
tm.install_usb_stub()
import undev as nt                 # noqa: E402

try:
    from unicorn.x86_const import (UC_X86_REG_EAX, UC_X86_REG_ECX, UC_X86_REG_EDI, UC_X86_REG_ESI,
                                   UC_X86_REG_ESP, UC_X86_REG_EIP)
    import emu_win32               # noqa: E402
except ImportError:
    emu_win32 = None

# ODEM.exe 1.1.0.0 (NDEV-20100303): its loop's pieces
DISPATCH, COVER, DIRESET, REPORT = 0x40A2B0, 0x407E00, 0x408CD0, 0x407C20
PUMP, PREFETCH, REFILL = 0x4093F0, 0x409970, 0x40A200
AIQ_CTOR, AI_THREAD = 0x40B740, 0x40B530
# its emulator object (ODEM's names for undev's fields)
F = dict(cfg=0x08, di=0x0C, cmd=0x158, fifo=0x168, state=0x1A0, err=0x1A4, lasterr=0x1A8, phase=0x1AC, dir=0x1B0,
         t0=0x1B4, dur=0x1B8, head=0x1C8, base=0x1D0, remain=0x1DC, addr=0x1E0, timed=0x1F8, ring=0x1FC,
         end=0x200, start=0x208, wr=0x210, rd=0x214, last=0x218, prefetch=0x21C, aiq=0x220, gate=0x224,
         acfg=0x228, hi=0x22C, lo=0x230, playing=0x234, snext=0x238, spos=0x240, snlen=0x248, sleft=0x24C,
         serr=0x250, sdone=0x254, src=0x258, pcm=0x25C, dtk=0x260)
C_EJECT, C_MODE, C_TIMING, C_DISC, C_DISCLOCK, C_NOEXT, C_LOG = 0x18, 0x20, 0x24, 0x30, 0x38, 0x58, 0x64
LOCK_VTABLE = 0x40D854            # ODEM's critical-section lock class
U = nt.STREAM_UNIT


class Clock:
    def __init__(self):
        self.ms = 1000000

    def secs(self):
        return self.ms / 1000.0


class AIModel:
    """The DI bridge's audio FIFO, the same on both sides: level in bytes, room for a block,
    and what was written to it."""
    CAP = 0x40000

    def __init__(self):
        self.level, self.enabled, self.writes = 0, False, []

    def room(self):
        return self.CAP - self.level >= U

    def write(self, data):
        assert self.level + len(data) <= self.CAP, "audio FIFO overrun"
        self.level += len(data)
        self.writes.append(bytes(data))

    def play(self, n):
        if self.enabled:
            self.level = max(0, self.level - n)


class OdemDrive:
    def __init__(self, exe, disc, clock, work):
        self.disc, self.clock = disc, clock
        self.fifo = bytearray()
        self.calls = []
        self.ai = AIModel()
        self.sleeps = []
        self.in_thread = False
        self.tctx = None
        w = self.w = emu_win32.Win32(work)
        self._apis()
        w.load(exe, 0x400000, "odem.exe")
        self._hooks()
        self.obj = w.alloc(0x1000)
        self.cfg = w.alloc(0x100)
        disc_obj, vt = w.alloc(16), w.alloc(0x40)
        w.w32(disc_obj, vt)
        w.w32(vt + 0x10, w.stub("disc size", handler=self._disc_size_v, nargs=1))
        w.w32(self.obj + F["cfg"], self.cfg)
        w.w32(self.obj + F["di"], 0x1234)                        # its DI handle
        w.w32(self.obj + F["di"] + 0x12C, LOCK_VTABLE)           # and the lock around it
        w.w32(self.cfg + C_DISC, disc_obj)
        w.w32(self.cfg + C_DISCLOCK, LOCK_VTABLE)
        w.w32(self.cfg + C_NOEXT, 1)                             # no DiExtension.dll clients
        w.w32(self.obj + F["fifo"], 0x40)                        # the DI FIFO always has room
        w.w32(self.obj + F["err"], 0xFFFFFFFF)
        w.w32(self.obj + F["ring"], w.alloc(nt.CACHE_RING, 0x1000))
        w.w32(self.obj + F["src"], w.alloc(nt.STREAM_BLOCK))
        w.w32(self.obj + F["pcm"], w.alloc(2 * nt.STREAM_VALUES))
        q = w.alloc(0x40)
        self.call(AIQ_CTOR, (q, self.obj + F["di"]))
        w.w32(self.obj + F["aiq"], q)
        self.q = q
        self.tstack = w.alloc(0x10000, 0x1000)

    # Windows, LibDiToUsb and the C runtime, as ODEM's code calls them
    def _apis(self):
        w, ai, clock = self.w, self.ai, self.clock
        rec = self.calls.append

        def icx(dest, exch, comp):
            old = w.r32(dest)
            if old == comp:
                w.w32(dest, exch)
            return old

        def sleep(ms):
            self.sleeps.append(ms)
            if self.in_thread:
                w.uc.emu_stop()

        def readreg(h, reg, n, out):
            assert reg == nt.AI_FIFO_CTL // 2 or reg == nt.AI_FIFO_CTL, "ODEM read DI register %#x" % reg
            w.uc.mem_write(out, struct.pack("<H", 0x80 if ai.room() else 0))
            return 0

        def ai_count(h, out):
            w.w32(out, (ai.level // 8) * 8)
            return 0

        def ai_write(h, n, buf):
            ai.write(bytes(w.uc.mem_read(buf, n)))
            return 0

        def ai_enable(h, on):
            rec(("ai_fifo_enable", bool(on)))
            ai.enabled = bool(on)
            return 0

        def ai_clear(h):
            rec(("ai_fifo_clear",))
            ai.level = 0
            return 0

        def memset(d, v, n):
            w.uc.mem_write(d, bytes([v & 0xFF]) * n)
            return d

        def memmove(d, s, n):
            w.uc.mem_write(d, bytes(w.uc.mem_read(s, n)))
            return d

        def fail(*a):
            raise RuntimeError("ODEM called something this test doesn't answer (from %#x)"
                               % w.r32(w.stub_esp))
        zero = lambda *a: 0          # noqa: E731
        w.apis.update({
            "InitializeCriticalSection": (1, zero), "DeleteCriticalSection": (1, zero),
            "EnterCriticalSection": (1, zero), "LeaveCriticalSection": (1, zero),
            "InterlockedCompareExchange": (3, icx), "GetTickCount": (0, lambda: clock.ms & 0xFFFFFFFF),
            "timeGetTime": (0, lambda: clock.ms & 0xFFFFFFFF), "Sleep": (1, sleep),
            "QueryPerformanceFrequency": (1, lambda p: (w.w32(p, 1000), w.w32(p + 4, 0), 1)[2]),
            "GetCurrentThread": (0, lambda: 0xFFFFFFFE), "GetThreadPriority": (1, zero),
            "SetThreadPriority": (2, lambda *a: 1), "memset": (3, memset, "cdecl"),
            "memmove": (3, memmove, "cdecl"), "memcpy": (3, memmove, "cdecl"),
            "sprintf": (1, lambda buf: (w.uc.mem_write(buf, b"\0"), 0)[1], "cdecl"),   # error messages for its log
            "_DITOUSB_SetDIControlEx@12": (3, lambda h, a, b: (rec(("control_ex", a, b)), 0)[1]),
            "_DITOUSB_AIFifoEnable@8": (2, ai_enable), "_DITOUSB_AIFifoClear@4": (1, ai_clear),
            "_DITOUSB_DIFifoEnable@8": (2, lambda h, on: (rec(("di_fifo_enable", bool(on))), 0)[1]),
            "_DITOUSB_DIFifoClear@4": (1, lambda h: (rec(("di_fifo_clear",)), 0)[1]),
            "_DITOUSB_ReadRegister@16": (4, readreg), "_DITOUSB_GetAIFifoCount@8": (2, ai_count),
            "_DITOUSB_WriteAIFifo@12": (3, ai_write), "_DITOUSB_GetWin32LastError@8": (2, zero),
        })

    def _disc_size_v(self, out):
        self.w.uc.mem_write(out, struct.pack("<Q", len(self.disc)))
        return 1

    def _hooks(self):
        w = self.w

        def disc_size(out):
            w.uc.mem_write(out, struct.pack("<Q", len(self.disc)))
            return 1

        def read_file(posp, dst, n, got):
            off = struct.unpack("<Q", w.uc.mem_read(posp, 8))[0]
            data = self.disc[off:off + n] if off < len(self.disc) else b""
            w.uc.mem_write(dst, bytes(data))
            w.w32(got, len(data))
            return 1

        def write_di_fifo(n, ptr):
            self.fifo += w.uc.mem_read(ptr, n)
            self.calls.append(("di_fifo", n))
            return 0

        def new(n):
            return w.alloc(n)

        def ctor(name):
            return w.uc.reg_read(UC_X86_REG_ECX)

        def fail(*a):
            raise RuntimeError("ODEM threw an exception or called the logger")
        zero = lambda *a: 0          # noqa: E731
        for addr, name, n, fn, cdecl in (
                (0x403B80, "disc_size", 1, disc_size, False), (0x403B40, "read_file", 4, read_file, False),
                (0x407310, "write_di_fifo", 2, write_di_fifo, False), (0x408C20, "pause_wait", 0, zero, False),
                (0x407970, "timing_wait", 0, zero, False), (0x4025D6, "new", 1, new, True),
                (0x4025E2, "new", 1, new, True), (0x4025C4, "delete", 1, zero, True),
                (0x4025DC, "delete", 1, zero, True), (0x40304E, "cookie", 0, zero, False),
                (0x40BB64, "throw", 0, fail, False), (0x403C20, "log", 2, zero, False),
                (0x4025B2, "CSyncObject", 1, ctor, False), (0x4025CA, "throw", 0, fail, False)):
            w.hook_func(addr, name, n, fn, cdecl)

    # memory
    def r32(self, o):
        return self.w.r32(self.obj + o)

    def r64(self, o):
        return struct.unpack("<Q", self.w.uc.mem_read(self.obj + o, 8))[0]

    def s32(self, o):
        return struct.unpack("<i", self.w.uc.mem_read(self.obj + o, 4))[0]

    def w32(self, o, v):
        self.w.w32(self.obj + o, v)

    def call(self, fn, args=(), **regs):
        uc, w = self.w.uc, self.w
        esp = emu_win32.STACK + emu_win32.STACK_SIZE - 0x100
        for a in reversed(args):
            esp -= 4
            w.w32(esp, a)
        esp -= 4
        w.w32(esp, emu_win32.SENTINEL)
        uc.reg_write(UC_X86_REG_ESP, esp)
        for r, v in regs.items():
            uc.reg_write({"eax": UC_X86_REG_EAX, "ecx": UC_X86_REG_ECX, "esi": UC_X86_REG_ESI,
                          "edi": UC_X86_REG_EDI}[r], v)
        uc.emu_start(fn, emu_win32.SENTINEL, timeout=120_000_000)   # 2 minutes; an instruction count would trace every instruction
        return uc.reg_read(UC_X86_REG_EAX)

    # ODEM's loop, one iteration
    def step(self, kind, cmd=None):
        o = self.obj
        self.call(COVER, eax=o)
        if kind != "reset" and self.w.r32(self.cfg + C_MODE) == 1:
            # retry errors: no cached data (0x40AAAF, before a pending read, a command or idle)
            for f in (F["end"], F["end"] + 4, F["start"], F["start"] + 4, F["wr"], F["rd"]):
                self.w32(f, 0)
        # (0x407A00 and 0x407FF0, which come next, serve DiExtension.dll clients; cfg+0x58 turns them off)
        if kind == "cmd":
            self.w.uc.mem_write(o + F["cmd"], bytes(cmd))
            self.call(DISPATCH, (o,), edi=o)
        elif kind == "reset":
            self.call(DIRESET, esi=o)
        else:
            if self.r32(F["remain"]):
                self.call(PUMP, (o,), edi=o)
            else:
                if self.r32(F["playing"]) == 1:
                    self.call(REFILL, eax=o)
                if self.r32(F["prefetch"]):
                    self.call(PREFETCH, edi=o)
        err = self.r32(F["err"])
        if err != 0xFFFFFFFF:
            if err:
                self.call(REPORT, esi=o)
            self.w32(F["lasterr"], err)
            self.w32(F["err"], 0xFFFFFFFF)

    def ai_thread_turn(self):
        """Let ODEM's audio-writer thread run until it sleeps. Returns how long (ms)."""
        uc, w = self.w.uc, self.w
        if self.tctx is None:
            esp = self.tstack + 0x10000 - 0x100
            w.w32(esp - 4, self.q)
            w.w32(esp - 8, emu_win32.SENTINEL)
            uc.reg_write(UC_X86_REG_ESP, esp - 8)
            eip = AI_THREAD
        else:
            uc.context_restore(self.tctx)
            eip = uc.reg_read(UC_X86_REG_EIP)
        n = len(self.sleeps)
        self.in_thread = True
        try:
            uc.emu_start(eip, emu_win32.SENTINEL, timeout=120_000_000)   # 2 minutes; an instruction count would trace every instruction
        finally:
            self.in_thread = False
        self.tctx = uc.context_save()
        assert len(self.sleeps) == n + 1, "ODEM's audio thread didn't sleep"
        return self.sleeps[-1]

    # controls
    def eject_press(self):
        self.w.w32(self.cfg + C_EJECT, 1)

    def set_mode(self, mode):
        self.w.w32(self.cfg + C_MODE, {None: 0, "retry": 1, "fatal": 2}[mode])

    def set_state(self, st):
        self.w32(F["state"], st)

    def set_timing(self, on):
        self.w.w32(self.cfg + C_TIMING, int(on))

    def queue(self):
        """ODEM's audio queue (a std::deque of (buffer, value count)), oldest first. ODEM adds
        blocks at the front and its writer thread takes them from the back."""
        w, q = self.w, self.q + 8
        mp, mapsize, off, size = w.r32(q + 4), w.r32(q + 8), w.r32(q + 12), w.r32(q + 16)
        out = []
        for i in range(size):
            blk, j = (off + i) >> 1, (off + i) & 1
            if blk >= mapsize:
                blk -= mapsize
            e = w.r32(mp + 4 * blk) + 8 * j
            ptr, cnt = w.r32(e), w.r32(e + 4)
            out.append(bytes(w.uc.mem_read(ptr, 2 * cnt)))
        return out[::-1]

    def level(self):
        """ODEM's audio buffer level: the FIFO's count plus the queued blocks' values."""
        return (self.ai.level // 8) * 8 + sum(len(b) // 2 for b in self.queue())

    def snapshot(self):
        r, r64, s = self.r32, self.r64, self.s32
        st = {"state": r(F["state"]), "phase": r(F["phase"]), "lasterr": r(F["lasterr"]),
              "base": r64(F["base"]), "gate": r(F["gate"]) != 0, "acfg": r(F["acfg"]) != 0,
              "hi": r(F["hi"]), "lo": r(F["lo"]), "playing": r(F["playing"]) != 0, "snext": r64(F["snext"]),
              "snlen": r(F["snlen"]), "spos": r64(F["spos"]), "sleft": r(F["sleft"]), "serr": r(F["serr"]),
              "sdone": r(F["sdone"]), "remaining": r(F["remain"]), "prefetch": r(F["prefetch"]) != 0,
              "start": r64(F["start"]), "end": r64(F["end"]), "rd": r(F["rd"]), "wr": r(F["wr"]),
              # each channel's decoder state is (history 1, history 2, coefficients, shift): left, then right
              "dtk": [s(F["dtk"]), s(F["dtk"] + 4), s(F["dtk"] + 0x14), s(F["dtk"] + 0x18)]}
        if st["phase"] == 3:
            st.update(dir=r(F["dir"]), t0=r(F["t0"]), dur=r(F["dur"]))
        return _settled(st)


class UndevDrive:
    def __init__(self, path, clock):
        self.clock = clock
        self.fake = tm.FakeDIBridge()
        di = self.di = nt.DIBridge(self.fake)
        di.open()
        self.calls = []
        self.ai = AIModel()
        rec, ai = self.calls.append, self.ai
        reg_read1 = di.reg_read1
        di.control_ex = lambda set_bits=0, clear_bits=0: rec(("control_ex", set_bits, clear_bits))
        di.di_fifo_clear = lambda: rec(("di_fifo_clear",))
        di.di_fifo_enable = lambda on: rec(("di_fifo_enable", bool(on)))

        def ai_enable(on):
            rec(("ai_fifo_enable", bool(on)))
            ai.enabled = bool(on)

        def ai_clear():
            rec(("ai_fifo_clear",))
            ai.level = 0
        di.ai_fifo_enable, di.ai_fifo_clear = ai_enable, ai_clear
        di.write_ai_fifo = ai.write
        di.reg_read1 = lambda a: ((0x80 if ai.room() else 0) if a == nt.AI_FIFO_CTL else
                                  ai.level // 8 if a == nt.AI_FIFO_COUNT else reg_read1(a))
        self.emu = e = nt.DriveEmulator(di, nt.DiscImage(path), loaded=True, out=lambda *a: None)
        e._wait_until = lambda deadline: None
        self.fifo_mark = 0
        self.ai_tick = e.ai.tick
        e.ai.tick = lambda now=None: False            # the audio thread's turns are taken in step with ODEM's
        reply = e.reply

        def rep(data):
            rec(("di_fifo", len(data)))
            reply(data)
        e.reply = rep

    def step(self, kind, cmd=None):
        if kind == "cmd":
            self.fake.console_command(bytes(cmd))
        elif kind == "reset":
            self.fake.console_reset()
        self.emu.poll_once()

    def ai_thread_turn(self):
        e = self.emu
        now = self.clock.secs()
        e.ai.next = min(e.ai.next, now)               # it's this thread's turn now
        wrote = self.ai_tick(now)
        return int(round((e.ai.next - now) * 1000)), wrote

    def eject_press(self):
        self.emu.eject_load()

    def set_mode(self, mode):
        self.emu.error_mode = mode

    def set_state(self, st):
        self.emu.state = st

    def set_timing(self, on):
        self.emu.real_speed = on

    @property
    def fifo(self):
        return self.fake.fifo

    def snapshot(self):
        e, c = self.emu, self.emu.cache
        st = {"state": e.state, "phase": e.cover_phase, "lasterr": e.last_error, "base": e.base,
              "gate": e.id_just_read, "acfg": e.audio_cfg, "hi": e.audio_hi, "lo": e.audio_lo,
              "playing": e.playing, "snext": e.stream_next, "snlen": e.stream_next_len, "spos": e.stream_pos,
              "sleft": e.stream_left, "serr": e.stream_err, "sdone": e.stream_done,
              "remaining": e.pending[1] if e.pending else 0, "prefetch": c.prefetch, "start": c.start,
              "end": c.end, "rd": c.rd, "wr": c.wr, "dtk": list(e.dtk)}
        if e.cover_phase == 3:
            st.update(dir=e.cover_dir, t0=int(round(e.cover_t0 * 1000)) & 0xFFFFFFFF,
                      dur=int(round(e.cover_dur * 1000)))
        return _settled(st)


def _settled(st):
    """Leave out what can't matter yet: the 0xE4 levels before a 0xE4 ever set them (they're
    only used once it has)."""
    if not st["acfg"] and not st["playing"]:
        st.pop("hi")
        st.pop("lo")
    return st


class FakeTime:
    """undev's clock, the same as the one ODEM's GetTickCount reads here."""

    def __init__(self, clock):
        self.c = clock

    def monotonic(self):
        return self.c.secs()

    time = perf_counter = monotonic

    def sleep(self, s):
        pass


def make_disc(rnd, size):
    """Random bytes with a GameCube header, and stretches of well-formed streamed-audio
    frames (each frame's two header bytes repeated) so audio decodes for longer."""
    d = bytearray(rnd.getrandbits(8 * size).to_bytes(size, "little"))
    d[0:6] = b"GTSTZZ"
    d[0x1C:0x20] = b"\xC2\x33\x9F\x3D"
    for _ in range(size // 0x80000):
        a = rnd.randrange(0, size - 0x40000) & ~0x1F
        for f in range(a, a + rnd.randrange(0x800, 0x40000), 32):
            if f + 4 > size:
                break
            hl, hr = rnd.randrange(64), rnd.randrange(64)
            d[f:f + 4] = bytes([hl, hr, hl, hr])
    return bytes(d)


def random_command(rnd, size, lo_now, level):
    """One drive command: mostly well-formed, sometimes with bad fields."""
    bad = rnd.random() < 0.12
    junk = lambda: rnd.randrange(256) if bad else 0          # noqa: E731
    op = rnd.choice([0xA8] * 6 + [0x12, 0xAB, 0xAB, 0xE0, 0xE0, 0xE3, 0xD9, 0xD9, 0xDB, 0xDC, 0xDD, 0xDF,
                                 0xDA, 0xD2, 0xD0, 0xD1, 0xAD, 0xA4, 0xF0] + [0xE1] * 6 + [0xE2] * 4 + [0xE4] * 3)
    c = bytearray(12)
    c[0] = op
    if op == 0xA8:
        sub = 0x40 if rnd.random() < 0.3 else 0
        off = rnd.randrange(0, size + 0x8000) & ~3 if rnd.random() < 0.9 else rnd.randrange(0, 1 << 32) & ~3
        n = rnd.choice((0x20, 0x20, 0x8000, 0x10000, rnd.randrange(1, 0x400) * 0x20))
        c[1:4] = bytes([junk(), junk(), sub])
        c[4:12] = struct.pack(">II", (off >> 2) & 0xFFFFFFFF, n)
    elif op == 0xAB:
        c[1:4] = bytes([junk(), junk(), junk()])
        c[4:8] = struct.pack(">I", (rnd.randrange(0, size + 0x100000) >> 2) & 0xFFFFFFFF)
    elif op == 0xE3:
        c[1] = rnd.choice((0, 0, 2, 2, 0x10, 0x80, rnd.randrange(256)))
        c[2] = junk()
    elif op == 0xD9:
        c[1] = rnd.choice((0, 0x80, 0x80, 0x01 if bad else 0))
        c[4:8] = struct.pack(">I", rnd.randrange(0, 1 << 24) if rnd.random() < 0.5 else 0)
    elif op == 0xE4:
        hi = rnd.choice((0, 1, 2, 3 if bad else 1))
        lo = rnd.choice((0, 4, 5, 8, 10)) if (lo_now == 0 or not bad) else rnd.randrange(16)
        if 4 <= lo <= 10 and lo * U < level:
            lo = 10           # a buffer smaller than what's queued: ODEM's arithmetic wraps (not copied)
        c[1] = rnd.choice((1, 1, 1, 0)) | (rnd.choice((0, 2)) if bad else 0)
        c[2] = junk()
        c[3] = (hi << 4) | lo
    elif op == 0xE1:
        c[1] = rnd.choice((0, 0, 0, 1, 2, 3)) | (rnd.choice((4, 0x80)) if bad else 0)
        c[2] = junk()
        addr = rnd.randrange(0, size) if rnd.random() < 0.9 else rnd.randrange(0, size * 2)
        length = rnd.choice((0, 0x8000, 0x10000, 0x20000, 0x40000, rnd.randrange(0, 0x100000)))
        c[4:12] = struct.pack(">II", (addr >> 2) & 0xFFFFFFFF, length)
    elif op == 0xE2:
        c[1] = rnd.randrange(4) | (rnd.choice((4, 0x40)) if bad else 0)
        c[3] = junk()
    elif op == 0xF0:
        c[1:3] = bytes([0xFF, rnd.randrange(4)])
    else:
        c[1:4] = bytes([junk(), junk(), junk()])
        c[4:12] = bytes(rnd.randrange(256) if rnd.random() < 0.2 else 0 for _ in range(8))
    return bytes(c)


def run(exe, steps, seed, size, work, log_every=0):
    rnd = random.Random(seed)
    disc = make_disc(rnd, size)
    path = os.path.join(work, "disc%d.iso" % seed)
    open(path, "wb").write(disc)
    clock = Clock()
    nt.time = FakeTime(clock)
    o, u = OdemDrive(exe, disc, clock, work), UndevDrive(path, clock)
    for side in (o, u):
        side.set_state(nt.ST_ID_NOT_READ)
    stats = dict(commands=0, idle=0, ejects=0, resets=0, thread_turns=0, blocks=0, audio_bytes=0, errors=0,
                 fifo_bytes=0, ops=set(), sessions=0, queued=0)
    mode, state = None, nt.ST_ID_NOT_READ

    history = []

    def check(what, step):
        so, su = o.snapshot(), u.snapshot()
        if so != su:
            diff = {k: (so.get(k), su.get(k)) for k in set(so) | set(su) if so.get(k) != su.get(k)}
            raise AssertionError("seed %d step %d (%s): ODEM and undev differ: %s\nlast steps:\n  %s\nODEM:  %s\n"
                                 "queues: ODEM %d blocks, undev %d (undev level %#x, paused %s)"
                                 % (seed, step, what, diff, "\n  ".join(history[-14:]), so, len(o.queue()),
                                    len(u.emu.ai.queue), u.emu.ai.queued(), u.emu.paused))
        if o.calls != u.calls:
            raise AssertionError("seed %d step %d (%s): DI bridge calls differ:\n  ODEM  %s\n  undev %s"
                                 % (seed, step, what, o.calls[:12], u.calls[:12]))
        if bytes(o.fifo) != bytes(u.fifo):
            raise AssertionError("seed %d step %d (%s): data sent differs (ODEM %d bytes, undev %d)"
                                 % (seed, step, what, len(o.fifo), len(u.fifo)))
        if o.ai.writes != u.ai.writes or o.ai.level != u.ai.level:
            raise AssertionError("seed %d step %d (%s): audio FIFO writes differ (ODEM %d blocks, undev %d)"
                                 % (seed, step, what, len(o.ai.writes), len(u.ai.writes)))
        qo, qu = o.queue(), list(u.emu.ai.queue)
        if qo != qu:
            detail = []
            for k, (a, b) in enumerate(zip(qo, qu)):
                if a != b:
                    n = next((i for i in range(min(len(a), len(b))) if a[i] != b[i]), min(len(a), len(b)))
                    detail.append("block %d: %d vs %d bytes, first difference at byte %#x" % (k, len(a), len(b), n))
            raise AssertionError("seed %d step %d (%s): audio queues differ (ODEM %d blocks, undev %d): %s"
                                 % (seed, step, what, len(qo), len(qu), "; ".join(detail)))
        stats["fifo_bytes"] += len(o.fifo)
        stats["queued"] = max(stats["queued"], len(qo))
        stats["blocks"] += len(o.ai.writes)
        stats["audio_bytes"] += sum(len(b) for b in o.ai.writes)
        for side in (o, u):
            side.calls.clear()
            side.fifo.clear()
            side.ai.writes.clear()

    def both(kind, cmd=None):
        history.append("%d ms: %s %s (state %d, playing %d, level %#x)" % (
            clock.ms, kind, cmd.hex() if cmd else "", o.r32(F["state"]), o.r32(F["playing"]), o.ai.level))
        del history[:-40]
        o.step(kind, cmd)
        u.step(kind, cmd)

    t0 = time.time()
    for step in range(steps):
        if mode and rnd.random() < 0.25:
            mode = None
            o.set_mode(mode); u.set_mode(mode)
        r = rnd.random()
        if r < 0.10:                                  # an audio session: disc ID, 0xE4, then 0xE1s
            if rnd.random() < 0.8:                    # usually with the disc in and the drive ready
                for _ in range(4):
                    sn = o.snapshot()
                    if sn["phase"] == 1 or sn["state"] == nt.ST_NO_DISC:
                        o.eject_press(); u.eject_press()
                    elif sn["phase"] == 3:
                        clock.ms += 2001
                    elif sn["state"] in (nt.ST_DISC_CHANGED, nt.ST_MOTOR_STOPPED):
                        both("reset")
                        continue
                    else:
                        break
                    both("idle")
                if mode:
                    mode = None
                    o.set_mode(mode); u.set_mode(mode)
                check("drive made ready", step)
            lo = rnd.choice((4, 5, 8, 10, 0))
            if lo and lo * U < o.level():
                lo = 10
            seq = [bytes([0xA8, 0, 0, 0x40]) + struct.pack(">II", 0, 0x20),
                   bytes([0xE4, 1, 0, (rnd.choice((0, 1, 2)) << 4) | lo]) + bytes(8)]
            for _ in range(rnd.choice((1, 1, 2, 3))):
                addr = rnd.randrange(0, size - 0x8000) & ~0x7FFF
                length = rnd.choice((0x8000, 0x20000, 0x80000, 0x200000, 0))
                seq.append(bytes([0xE1, 0, 0, 0]) + struct.pack(">II", addr >> 2, length))
            for c in seq:
                stats["commands"] += 1
                stats["ops"].add(c[0])
                both("cmd", c)
                check("audio session: %s" % c.hex(), step)
                while o.r32(F["remain"]) or u.emu.pending:
                    both("idle")
                    check("pump in audio session", step)
            stats["sessions"] += 1
            if rnd.random() < 0.5:                    # and let it play for a while, undisturbed
                for k in range(rnd.randrange(10, 60)):
                    clock.ms += 500
                    o.ai.play(0x1C000); u.ai.play(0x1C000)
                    so = o.ai_thread_turn()
                    su, wrote = u.ai_thread_turn()
                    stats["thread_turns"] += 1
                    if so != su or (so == 500) != bool(wrote):
                        raise AssertionError("seed %d step %d: the audio thread's turn differs: ODEM slept %d ms, "
                                             "undev %d ms (wrote %s)" % (seed, step, so, su, wrote))
                    both("idle")
                    if k % 8 == 7:
                        check("playing", step)
                check("played", step)
        elif r < 0.40:
            c = random_command(rnd, size, o.r32(F["lo"]), o.level())
            stats["commands"] += 1
            stats["ops"].add(c[0])
            both("cmd", c)
            check("command %s" % c.hex(), step)
            k = 0
            while o.r32(F["remain"]) or u.emu.pending:
                both("idle")
                check("pump %d after %s" % (k, c.hex()), step)
                k += 1
                if k > 400:
                    raise AssertionError("seed %d step %d: a read never finished" % (seed, step))
        elif r < 0.62:
            for _ in range(rnd.choice((1, 2, 5, 12))):
                clock.ms += rnd.choice((1, 10, 50, 200))
                both("idle")
                stats["idle"] += 1
            check("idle", step)
        elif r < 0.70:
            o.eject_press(); u.eject_press()
            stats["ejects"] += 1
            clock.ms += rnd.choice((0, 1, 5, 100, 700))
            both("idle")
            check("eject/load pressed", step)
        elif r < 0.78:
            clock.ms += rnd.choice((300, 999, 1000, 1999, 2000, 2001, 2500))
            both("idle")
            check("time passes (cover)", step)
        elif r < 0.81:
            stats["resets"] += 1
            both("reset")
            check("console resets the drive", step)
        elif r < 0.95:
            for _ in range(rnd.choice((1, 2, 4, 8, 16))):
                gap = rnd.choice((10, 500))
                clock.ms += gap
                n = rnd.choice((0, 0x8000, U, 0x30000, 0x40000, 0x40000))
                o.ai.play(n); u.ai.play(n)
                so = o.ai_thread_turn()
                su, wrote = u.ai_thread_turn()
                stats["thread_turns"] += 1
                if so != su or (so == 500) != bool(wrote):
                    raise AssertionError("seed %d step %d: the audio thread's turn differs: ODEM slept %d ms, "
                                         "undev %d ms (wrote %s)" % (seed, step, so, su, wrote))
                both("idle")
            check("audio thread turns", step)
        elif r < 0.975:
            mode = rnd.choice((None, None, "retry", "fatal"))
            o.set_mode(mode); u.set_mode(mode)
        else:
            state = rnd.choice((nt.ST_READY, nt.ST_MOTOR_STOPPED, nt.ST_ID_NOT_READ))
            if o.snapshot()["phase"] == 0 and o.snapshot()["state"] not in (nt.ST_COVER_OPEN, nt.ST_NO_DISC):
                o.set_state(state); u.set_state(state)
        if log_every and step and step % log_every == 0:
            print("  seed %d: %d steps, %.0f s" % (seed, step, time.time() - t0))
    stats["ops"] = len(stats["ops"])
    return stats


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("ndev", help="NDEV folder (with ND-Installer-*), an installed NDEV folder, or ODEM.exe")
    ap.add_argument("--steps", type=int, default=3000)
    ap.add_argument("--seeds", default="1,2,3")
    ap.add_argument("--size", type=lambda x: int(x, 0), default=0x800000, help="disc size (default 8 MiB)")
    args = ap.parse_args()
    if emu_win32 is None:
        print("skipped: needs the Unicorn emulator (pip install unicorn)")
        return 0
    import test_odem_diff as tod
    exe = tod.find_odem(args.ndev)
    if not exe:
        print("skipped: no ODEM.exe in %s (or its installer)" % args.ndev)
        return 0
    work = tempfile.mkdtemp(prefix="undev_odem_drive_")
    total = 0
    real_time = nt.time
    try:
        for seed in (int(s) for s in args.seeds.split(",")):
            t = time.time()
            st = run(exe, args.steps, seed, args.size, work, log_every=max(1000, args.steps // 4))
            total += args.steps
            print("seed %d: %d steps match: %d commands (%d opcodes), %d idle loops, %d eject/load presses, "
                  "%d drive resets, %d audio sessions, %d audio-thread turns, %d audio blocks (%.1f MB of PCM) "
                  "to the FIFO, up to %d queued, %.0f KB sent (%.0f s)"
                  % (seed, args.steps, st["commands"], st["ops"], st["idle"], st["ejects"], st["resets"],
                     st["sessions"], st["thread_turns"], st["blocks"], st["audio_bytes"] / 1e6, st["queued"],
                     st["fifo_bytes"] / 1e3, time.time() - t))
    finally:
        nt.time = real_time
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("ODEM and undev agree on all %d steps" % total)
    return 0


if __name__ == "__main__":
    sys.exit(main())

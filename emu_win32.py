"""A small Win32 user-mode environment on Unicorn: enough of KERNEL32 and the C runtime's
needs to load and run 32-bit DLLs (the SDK's makervm.dll and ODEM's DlfFile.dll) for the
tests. Files are read from and written to one host folder, which the DLLs see as C:\\work.
Nothing of Nintendo's is part of it; the DLLs come from your own NDEV package and SDK."""
import os
import struct

from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE, UC_HOOK_MEM_UNMAPPED
from unicorn.x86_const import (UC_X86_REG_ESP, UC_X86_REG_EAX, UC_X86_REG_ECX, UC_X86_REG_EIP,
                               UC_X86_REG_GDTR, UC_X86_REG_FS, UC_X86_REG_EDX,
                               UC_X86_REG_SS, UC_X86_REG_DS, UC_X86_REG_ES)

STACK, STACK_SIZE = 0x00100000, 0x00100000
HEAP, HEAP_SIZE = 0x40000000, 0x20000000
STUB, STUB_SIZE = 0x7F000000, 0x00010000
TEB, GDT, STRS = 0x7FFD0000, 0x7FFE0000, 0x7FFC0000
SENTINEL = 0x7FFF0000
INVALID = 0xFFFFFFFF


class EmuError(Exception):
    pass


def _gdt_entry(base, limit, access, flags):
    d = (limit & 0xFFFF) | ((base & 0xFFFFFF) << 16) | (access << 40)
    d |= ((limit >> 16) & 0xF) << 48 | (flags << 52) | (((base >> 24) & 0xFF) << 56)
    return struct.pack("<Q", d)


class Win32:
    def __init__(self, root):
        """root: host folder that appears as C:\\work."""
        self.root = root
        self.uc = uc = Uc(UC_ARCH_X86, UC_MODE_32)
        for a, n in ((STACK, STACK_SIZE), (HEAP, HEAP_SIZE), (STUB, STUB_SIZE), (TEB, 0x1000),
                     (GDT, 0x1000), (STRS, 0x1000), (SENTINEL, 0x1000)):
            uc.mem_map(a, n)
        uc.mem_write(GDT, b"\0" * 8 + _gdt_entry(0, 0xFFFFF, 0x9A, 0xC) + _gdt_entry(0, 0xFFFFF, 0x92, 0xC)
                     + _gdt_entry(TEB, 0xFFF, 0x92, 0x4))
        uc.reg_write(UC_X86_REG_GDTR, (0, GDT, 4 * 8 - 1, 0))
        for r in (UC_X86_REG_SS, UC_X86_REG_DS, UC_X86_REG_ES):
            uc.reg_write(r, 2 << 3)
        uc.reg_write(UC_X86_REG_FS, 3 << 3)
        self.w32(TEB, INVALID)
        self.w32(TEB + 4, STACK + STACK_SIZE)
        self.w32(TEB + 8, STACK)
        self.w32(TEB + 0x18, TEB)
        self.heap = HEAP
        self.sizes = {}
        self.stubs = {}
        self.next_stub = STUB
        self.modules = {}            # lower-case name -> (base, exports)
        self.handles = {}
        self.next_handle = 0x1000
        self.last_error = 0
        self.tls = {}
        self.strs = STRS
        self.log = []
        self.cmdline = self.cstr(b"makervm.exe")
        self.env = self.cstr(b"\0")
        self.envw = self.cstr(b"\0\0\0\0")
        uc.hook_add(UC_HOOK_MEM_UNMAPPED, self._unmapped)
        self.apis = self._apis()

    # memory helpers
    def r32(self, a):
        return struct.unpack("<I", self.uc.mem_read(a, 4))[0]

    def w32(self, a, v):
        self.uc.mem_write(a, struct.pack("<I", v & 0xFFFFFFFF))

    def rstr(self, a, n=1024):
        out = bytearray()
        while a and len(out) < n:
            c = bytes(self.uc.mem_read(a, 64))
            i = c.find(b"\0")
            if i >= 0:
                out += c[:i]
                break
            out += c
            a += 64
        return bytes(out)

    def cstr(self, b):
        a = self.strs
        self.uc.mem_write(a, b + b"\0")
        self.strs += (len(b) + 4) & ~3
        return a

    def alloc(self, n, align=16):
        a = (self.heap + align - 1) & ~(align - 1)
        self.heap = a + max(n, 1)
        if self.heap > HEAP + HEAP_SIZE:
            raise EmuError("out of heap")
        self.sizes[a] = n
        return a

    def _unmapped(self, uc, access, addr, size, value, _):
        self.fault = "unmapped access at %08X (eip %08X)" % (addr, uc.reg_read(UC_X86_REG_EIP))
        return False

    # loading
    def load(self, data, base, name):
        uc = self.uc
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        nsec = struct.unpack_from("<H", data, pe + 6)[0]
        opt = pe + 24
        optsz = struct.unpack_from("<H", data, pe + 20)[0]
        pref = struct.unpack_from("<I", data, opt + 28)[0]
        size = struct.unpack_from("<I", data, opt + 56)[0]
        hdr = struct.unpack_from("<I", data, opt + 60)[0]
        entry = struct.unpack_from("<I", data, opt + 16)[0]
        dirs = [struct.unpack_from("<II", data, opt + 96 + 8 * i) for i in range(16)]
        uc.mem_map(base, (size + 0xFFF) & ~0xFFF)
        uc.mem_write(base, data[:hdr])
        for i in range(nsec):
            s = opt + optsz + 40 * i
            vsize, va, rsize, rptr = struct.unpack_from("<IIII", data, s + 8)
            uc.mem_write(base + va, data[rptr:rptr + min(rsize, vsize or rsize)])
        delta = (base - pref) & 0xFFFFFFFF
        if delta and dirs[5][0]:
            p, end = base + dirs[5][0], base + dirs[5][0] + dirs[5][1]
            while p < end:
                page, blk = self.r32(p), self.r32(p + 4)
                if not blk:
                    break
                for k in range((blk - 8) // 2):
                    e = struct.unpack("<H", uc.mem_read(p + 8 + 2 * k, 2))[0]
                    if e >> 12 == 3:
                        a = base + page + (e & 0xFFF)
                        self.w32(a, self.r32(a) + delta)
                p += blk
        exports = {}
        if dirs[0][0]:
            e = base + dirs[0][0]
            nnames, fn, nm, od = (self.r32(e + o) for o in (0x18, 0x1C, 0x20, 0x24))
            for i in range(nnames):
                n = self.rstr(base + self.r32(base + nm + 4 * i)).decode()
                o = struct.unpack("<H", uc.mem_read(base + od + 2 * i, 2))[0]
                exports[n] = base + self.r32(base + fn + 4 * o)
        self.modules[name.lower()] = (base, exports)
        if dirs[1][0]:
            k = base + dirs[1][0]
            while True:
                oft, _, _, nrva, ft = (self.r32(k + 4 * j) for j in range(5))
                if not nrva:
                    break
                dll = self.rstr(base + nrva).decode().lower()
                j = 0
                while True:
                    h = self.r32(base + (oft or ft) + 4 * j)
                    if not h:
                        break
                    fname = "#%d" % (h & 0xFFFF) if h & 0x80000000 else self.rstr(base + h + 2).decode()
                    if dll in self.modules and fname in self.modules[dll][1]:
                        addr = self.modules[dll][1][fname]
                    else:
                        addr = self.stub(fname, dll)
                    self.w32(base + ft + 4 * j, addr)
                    j += 1
                k += 20
        return base + entry, exports

    def stub(self, name, dll="", handler=None, nargs=None, cdecl=False):
        """An address that answers calls in Python. apis entries are (nargs, handler) for
        stdcall, or (nargs, handler, "cdecl") when the caller pops the arguments."""
        if handler is None:
            if name not in self.apis:
                handler, nargs = None, 0
            else:
                ent = self.apis[name]
                nargs, handler = ent[0], ent[1]
                cdecl = len(ent) > 2 and ent[2] == "cdecl"
        a = self.next_stub
        self.next_stub += 4
        self.uc.mem_write(a, b"\xC3")
        self.stubs[a] = (name, nargs, handler, cdecl)
        self.uc.hook_add(UC_HOOK_CODE, self._stub, None, begin=a, end=a)
        return a

    def hook_func(self, addr, name, nargs, handler, cdecl=False):
        """Answer calls to a function inside a loaded image (at addr) in Python instead."""
        self.stubs[addr] = (name, nargs, handler, cdecl)
        self.uc.hook_add(UC_HOOK_CODE, self._stub, None, begin=addr, end=addr)

    def _stub(self, uc, addr, size, _):
        name, nargs, fn, cdecl = self.stubs[addr]
        if fn is None:
            raise EmuError("unimplemented API " + name)
        esp = uc.reg_read(UC_X86_REG_ESP)
        ret = self.r32(esp)
        args = [self.r32(esp + 4 + 4 * i) for i in range(nargs)]
        self.stub_esp = esp
        rv = fn(*args)
        if rv is not None:
            uc.reg_write(UC_X86_REG_EAX, rv & 0xFFFFFFFF)
        if uc.reg_read(UC_X86_REG_EIP) == addr:   # unless the handler sent execution elsewhere
            uc.reg_write(UC_X86_REG_ESP, esp + 4 + (0 if cdecl else 4 * nargs))
            uc.reg_write(UC_X86_REG_EIP, ret)

    def call(self, addr, args=(), ecx=None, count=0):
        esp = STACK + STACK_SIZE - 0x100
        for v in reversed(args):
            esp -= 4
            self.w32(esp, v)
        esp -= 4
        self.w32(esp, SENTINEL)
        self.uc.reg_write(UC_X86_REG_ESP, esp)
        if ecx is not None:
            self.uc.reg_write(UC_X86_REG_ECX, ecx)
        self.fault = None
        try:
            self.uc.emu_start(addr, SENTINEL, count=count)
        except Exception as e:
            raise EmuError("%s: %s (eip %08X)" % (e, self.fault, self.uc.reg_read(UC_X86_REG_EIP)))
        return self.uc.reg_read(UC_X86_REG_EAX), self.uc.reg_read(UC_X86_REG_EDX)

    # files
    def host_path(self, p):
        p = p.replace("/", "\\")
        low = p.lower()
        for pre in ("c:\\work\\", "c:\\work"):
            if low.startswith(pre):
                rel = p[len(pre):]
                return os.path.join(self.root, *[x for x in rel.split("\\") if x])
        if ":" not in p and not p.startswith("\\"):
            return os.path.join(self.root, *[x for x in p.split("\\") if x])
        return None

    def _apis(self):
        uc = self

        def ver(p):
            uc.w32(p + 4, 5); uc.w32(p + 8, 1); uc.w32(p + 12, 2600); uc.w32(p + 16, 2)
            return 1

        def heapalloc(h, f, n):
            return uc.alloc(n)

        def heaprealloc(h, f, p, n):
            q = uc.alloc(n)
            old = uc.sizes.get(p, 0)
            uc.uc.mem_write(q, bytes(uc.uc.mem_read(p, min(old, n))))
            return q

        def valloc(a, n, t, prot):
            if a:
                return a
            return uc.alloc(n, 0x1000)

        def startup(p):
            uc.uc.mem_write(p, b"\0" * 68)
            uc.w32(p, 68)

        def cpinfo(cp, p):
            uc.uc.mem_write(p, b"\0" * 20)
            uc.w32(p, 1)
            uc.uc.mem_write(p + 4, b"?")
            return 1

        def modfile(h, buf, n):
            s = b"C:\\work\\makervm.dll"
            uc.uc.mem_write(buf, s + b"\0")
            return len(s)

        def modhandle(p):
            if not p:
                return 0x00400000
            n = uc.rstr(p).decode().lower()
            if n in uc.modules:
                return uc.modules[n][0]
            return 0x7E000000 if "kernel32" in n else 0

        def sysinfo(p):
            uc.uc.mem_write(p, b"\0" * 36)
            uc.w32(p + 4, 0x1000); uc.w32(p + 8, 0x10000); uc.w32(p + 12, 0x7FFEFFFF)
            uc.w32(p + 16, 1); uc.w32(p + 20, 1); uc.w32(p + 24, 586); uc.w32(p + 28, 0x10000)

        def vquery(a, buf, n):
            uc.uc.mem_write(buf, b"\0" * 28)
            uc.w32(buf, a & ~0xFFF); uc.w32(buf + 4, a & ~0xFFF); uc.w32(buf + 8, 4)
            uc.w32(buf + 12, 0x1000); uc.w32(buf + 16, 0x1000); uc.w32(buf + 20, 4); uc.w32(buf + 24, 0x20000)
            return 28

        def tlsalloc():
            i = len(uc.tls)
            uc.tls[i] = 0
            return i

        def tlsset(i, v):
            uc.tls[i] = v
            return 1

        def inc(p):
            uc.w32(p, uc.r32(p) + 1)
            return uc.r32(p)

        def dec(p):
            uc.w32(p, uc.r32(p) - 1)
            return uc.r32(p)

        def xchg(p, v):
            o = uc.r32(p)
            uc.w32(p, v)
            return o

        def mb2wc(cp, fl, src, n, dst, dn):
            s = uc.rstr(src) + b"\0" if n == INVALID else bytes(uc.uc.mem_read(src, n))
            w = s.decode("latin-1").encode("utf-16le")
            if dn:
                uc.uc.mem_write(dst, w[:2 * dn])
            return len(s)

        def wc2mb(cp, fl, src, n, dst, dn, dflt, used):
            if n == INVALID:
                b = bytearray()
                a = src
                while True:
                    c = bytes(uc.uc.mem_read(a, 2))
                    b += c
                    a += 2
                    if c == b"\0\0":
                        break
            else:
                b = bytes(uc.uc.mem_read(src, 2 * n))
            s = bytes(b).decode("utf-16le").encode("latin-1", "replace")
            if dn:
                uc.uc.mem_write(dst, s[:dn])
            return len(s)

        def strtypew(t, src, n, out):
            s = bytes(uc.uc.mem_read(src, 2 * n)).decode("utf-16le")
            for i, ch in enumerate(s):
                c = ord(ch)
                v = 0
                if ch.isupper(): v |= 1
                if ch.islower(): v |= 2
                if ch.isdigit(): v |= 4
                if ch.isspace(): v |= 8
                if ch in "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~": v |= 0x10
                if c < 32 or c == 127: v |= 0x20
                if ch == " ": v |= 0x40
                if ch.isalpha(): v |= 0x100
                uc.uc.mem_write(out + 2 * i, struct.pack("<H", v))
            return 1

        def strtypea(lcid, t, src, n, out):
            s = bytes(uc.uc.mem_read(src, n)).decode("latin-1")
            w = uc.alloc(2 * n + 2)
            uc.uc.mem_write(w, s.encode("utf-16le"))
            return strtypew(t, w, n, out)

        def lcmapa(lcid, fl, src, n, dst, dn):
            s = uc.rstr(src) + b"\0" if n == INVALID else bytes(uc.uc.mem_read(src, n))
            s = s.upper() if fl & 0x200 else s.lower() if fl & 0x100 else s
            if dn:
                uc.uc.mem_write(dst, s[:dn])
            return len(s)

        def lcmapw(lcid, fl, src, n, dst, dn):
            s = bytes(uc.uc.mem_read(src, 2 * n)).decode("utf-16le")
            s = s.upper() if fl & 0x200 else s.lower() if fl & 0x100 else s
            if dn:
                uc.uc.mem_write(dst, s.encode("utf-16le")[:2 * dn])
            return len(s)

        def localeinfo(lcid, t, buf, n):
            s = b"1252"
            if n:
                uc.uc.mem_write(buf, s + b"\0")
            return len(s) + 1

        def lstrcpy(d, s):
            uc.uc.mem_write(d, uc.rstr(s) + b"\0")
            return d

        def lstrcmp(a, b):
            x, y = uc.rstr(a), uc.rstr(b)
            return (x > y) - (x < y)

        def debugstr(p):
            uc.log.append(uc.rstr(p).decode("latin-1"))

        def createfile(name, acc, share, sec, disp, fl, tmpl):
            n = uc.rstr(name).decode("latin-1")
            hp = uc.host_path(n)
            if hp is None:
                uc.last_error = 3
                return INVALID
            if acc & 0x40000000:
                if disp in (3,) and not os.path.exists(hp):
                    uc.last_error = 2
                    return INVALID
                f = open(hp, "r+b" if disp in (3, 4) and os.path.exists(hp) else "w+b")
            else:
                if not os.path.isfile(hp):
                    uc.last_error = 2
                    return INVALID
                f = open(hp, "rb")
            h = uc.next_handle
            uc.next_handle += 4
            uc.handles[h] = f
            uc.last_error = 0
            return h

        def readfile(h, buf, n, nread, ovl):
            f = uc.handles[h]
            if ovl:
                f.seek(uc.r32(ovl + 8) | uc.r32(ovl + 12) << 32)
            d = f.read(n)
            uc.uc.mem_write(buf, d)
            if nread:
                uc.w32(nread, len(d))
            return 1

        def writefile(h, buf, n, nw, ovl):
            d = bytes(uc.uc.mem_read(buf, n))
            if h in uc.handles:
                if ovl:
                    uc.handles[h].seek(uc.r32(ovl + 8) | uc.r32(ovl + 12) << 32)
                uc.handles[h].write(d)
            else:
                uc.log.append(d.decode("latin-1"))
            if nw:
                uc.w32(nw, n)
            return 1

        def setfp(h, lo, hip, method):
            f = uc.handles[h]
            hi = uc.r32(hip) if hip else (0xFFFFFFFF if lo & 0x80000000 else 0)
            dist = struct.unpack("<q", struct.pack("<II", lo, hi))[0]
            f.seek(dist, method)
            pos = f.tell()
            if hip:
                uc.w32(hip, pos >> 32)
            return pos & 0xFFFFFFFF

        def setfpex(h, lo, hi, newp, method):
            f = uc.handles[h]
            f.seek(struct.unpack("<q", struct.pack("<II", lo, hi))[0], method)
            if newp:
                uc.uc.mem_write(newp, struct.pack("<Q", f.tell()))
            return 1

        def fsizeex(h, p):
            f = uc.handles[h]
            cur = f.tell()
            f.seek(0, 2)
            uc.uc.mem_write(p, struct.pack("<Q", f.tell()))
            f.seek(cur)
            return 1

        def close(h):
            f = uc.handles.pop(h, None)
            if f:
                f.close()
            return 1

        def fullpath(name, n, buf, part):
            s = uc.rstr(name).decode("latin-1").replace("/", "\\")
            if ":" not in s:
                s = "C:\\work\\" + s
            b = s.encode("latin-1")
            uc.uc.mem_write(buf, b + b"\0")
            if part:
                uc.w32(part, buf + b.rfind(b"\\") + 1)
            return len(b)

        def findext(p):
            s = uc.rstr(p)
            slash = max(s.rfind(b"\\"), s.rfind(b"/"))
            dot = s.rfind(b".")
            return p + (dot if dot > slash else len(s))

        def rmspec(p):
            s = uc.rstr(p)
            i = max(s.rfind(b"\\"), s.rfind(b"/"))
            uc.uc.mem_write(p + max(i, 0), b"\0")
            return 1

        def isrel(p):
            s = uc.rstr(p)
            return 0 if (len(s) > 1 and s[1:2] == b":") or s.startswith(b"\\") else 1

        def fail(*a):
            raise EmuError("program exit/exception")

        def setlasterr(e):
            uc.last_error = e

        def zero(*a):
            return 0

        def one(*a):
            return 1

        return {
            "GetVersionExA": (1, ver), "GetCommandLineA": (0, lambda: uc.cmdline),
            "GetEnvironmentStrings": (0, lambda: uc.env), "GetEnvironmentStringsW": (0, lambda: uc.envw),
            "FreeEnvironmentStringsA": (1, one), "FreeEnvironmentStringsW": (1, one),
            "GetStartupInfoA": (1, startup), "GetStdHandle": (1, lambda n: 0x100 + (n & 0xF)),
            "GetFileType": (1, lambda h: 1 if h in uc.handles else 2), "SetHandleCount": (1, lambda n: n),
            "GetACP": (0, lambda: 1252), "GetOEMCP": (0, lambda: 437), "GetCPInfo": (2, cpinfo),
            "IsValidCodePage": (1, one), "GetModuleFileNameA": (3, modfile), "GetModuleHandleA": (1, modhandle),
            "GetProcAddress": (2, zero), "LoadLibraryA": (1, zero), "TlsAlloc": (0, tlsalloc),
            "TlsGetValue": (1, lambda i: uc.tls.get(i, 0)), "TlsSetValue": (2, tlsset), "TlsFree": (1, one),
            "InitializeCriticalSection": (1, zero), "DeleteCriticalSection": (1, zero),
            "EnterCriticalSection": (1, zero), "LeaveCriticalSection": (1, zero),
            "InterlockedIncrement": (1, inc), "InterlockedDecrement": (1, dec), "InterlockedExchange": (2, xchg),
            "GetCurrentThreadId": (0, lambda: 1), "GetCurrentProcessId": (0, lambda: 4),
            "GetTickCount": (0, lambda: 1000), "QueryPerformanceCounter": (1, lambda p: (uc.w32(p, 0), uc.w32(p + 4, 0), 1)[2]),
            "GetSystemTimeAsFileTime": (1, lambda p: (uc.w32(p, 0), uc.w32(p + 4, 0), None)[2]),
            "SetUnhandledExceptionFilter": (1, zero), "UnhandledExceptionFilter": (1, zero),
            "IsBadReadPtr": (2, zero), "IsBadWritePtr": (2, zero), "IsBadCodePtr": (1, zero),
            "GetLastError": (0, lambda: uc.last_error), "SetLastError": (1, setlasterr),
            "GetSystemInfo": (1, sysinfo), "VirtualQuery": (3, vquery),
            "VirtualProtect": (4, lambda a, n, p, o: (o and uc.w32(o, 4), 1)[1]), "VirtualFree": (3, one),
            "VirtualAlloc": (4, valloc), "HeapAlloc": (3, heapalloc), "HeapFree": (3, one),
            "HeapReAlloc": (4, heaprealloc), "HeapSize": (3, lambda h, f, p: uc.sizes.get(p, 0)),
            "HeapCreate": (3, lambda *a: 0x5000), "HeapDestroy": (1, one),
            "MultiByteToWideChar": (6, mb2wc), "WideCharToMultiByte": (8, wc2mb),
            "GetStringTypeW": (4, strtypew), "GetStringTypeA": (5, strtypea),
            "LCMapStringA": (6, lcmapa), "LCMapStringW": (6, lcmapw),
            "GetLocaleInfoA": (4, localeinfo), "GetLocaleInfoW": (4, zero), "GetUserDefaultLCID": (0, lambda: 0x409),
            "IsValidLocale": (2, one), "EnumSystemLocalesA": (2, one),
            "lstrcpyA": (2, lstrcpy), "lstrcmpA": (2, lstrcmp), "lstrlenA": (1, lambda p: len(uc.rstr(p))),
            "OutputDebugStringA": (1, debugstr), "CreateFileA": (7, createfile), "ReadFile": (5, readfile),
            "WriteFile": (5, writefile), "SetFilePointer": (4, setfp), "SetFilePointerEx": (5, setfpex),
            "GetFileSizeEx": (2, fsizeex), "CloseHandle": (1, close), "FlushFileBuffers": (1, one),
            "SetEndOfFile": (1, one), "SetStdHandle": (2, one), "GetFullPathNameA": (4, fullpath),
            "PathFindExtensionA": (1, findext), "PathRemoveFileSpecA": (1, rmspec), "PathIsRelativeA": (1, isrel),
            "ExitProcess": (1, fail), "TerminateProcess": (2, fail), "RaiseException": (4, fail),
            "RtlUnwind": (4, fail), "GetCurrentProcess": (0, lambda: INVALID),
        }

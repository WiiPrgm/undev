"""Function names for the addresses in a crash dump.

When a Wii game built with the Revolution SDK crashes, its OS library prints a context
dump over OSReport: the registers (r0-r31, LR, CR, SRR0, SRR1, and DSISR/DAR for a bad
memory access), the exception and the instruction that caused it, and a stack trace
("Address:  Back Chain  LR Save", one line per frame). OSPanic prints the file and line,
then the same stack trace. Those are bare addresses; with the game's symbols they become
function names.

Symbols come from the linker map or the ELF the game was built with:
- CodeWarrior .map files ("section layout": start, size, virtual address, [file offset],
  alignment, name, object), which is also the format Dolphin saves symbol maps in;
- GNU ld .map files (devkitPPC: "0x80004000    symbol" lines);
- ELF files (.elf, .plf: the symbol table's functions and objects).
CodeWarrior's C++ names (Draw__4GameFv) are shown as Game::Draw().
"""
import bisect
import os
import re
import struct

_CW_LINE = re.compile(r"^\s*([0-9a-fA-F]{8})\s+([0-9a-fA-F]{6,8})\s+([0-9a-fA-F]{8})(?:\s+([0-9a-fA-F]{8}))?"
                      r"\s+(\d+)\s+(\S+)(?:\s+(.*?))?\s*$")
_GNU_SYM = re.compile(r"^\s+0x([0-9a-fA-F]{8,16})\s+([A-Za-z_.$][\w.$:<>~@]*)\s*$")
_GNU_SEC = re.compile(r"^\s*(\.\S+)\s+0x([0-9a-fA-F]{8,16})\s+0x([0-9a-fA-F]+)\s+(\S.*)$")
MAX_GAP = 0x10000          # a symbol without a size covers at most this much


class SymbolError(Exception):
    pass


class Symbols:
    """Sorted symbols: lookup(address) -> (name, offset, object) or None."""

    def __init__(self, entries, source=""):
        # entries: (address, size or 0, name, object, is_function)
        ents = sorted({(a, s, n, o or "", f) for a, s, n, o, f in entries if n and a}, key=lambda e: (e[0], -e[1]))
        self.starts, self.ents = [], []
        for e in ents:
            if self.starts and self.starts[-1] == e[0]:
                continue                     # keep the first (largest) symbol at an address
            self.starts.append(e[0])
            self.ents.append(e)
        self.source = source

    def __len__(self):
        return len(self.ents)

    def lookup(self, addr, functions_only=False):
        i = bisect.bisect_right(self.starts, addr) - 1
        while i >= 0:
            a, size, name, obj, func = self.ents[i]
            end = a + size if size else min(a + MAX_GAP, self.starts[i + 1] if i + 1 < len(self.starts) else a + MAX_GAP)
            if addr < end:
                if functions_only and not func:
                    return None
                return name, addr - a, obj
            if size:                          # inside a sized symbol's gap: maybe a bigger one before covers it
                i -= 1
                if i >= 0 and self.ents[i][1] and self.ents[i][0] + self.ents[i][1] > addr:
                    continue
            return None
        return None

    def describe(self, addr, functions_only=False):
        hit = self.lookup(addr, functions_only)
        if not hit:
            return None
        name, off, obj = hit
        s = demangle(name) + ("+0x%x" % off if off else "")
        if obj:
            s += " (%s)" % obj
        return s


# ----------------------------------------------------------------------------- readers
def load(path_or_bytes, name=None):
    """Symbols from a .map or ELF file (a path, or its bytes)."""
    if isinstance(path_or_bytes, (bytes, bytearray)):
        data = bytes(path_or_bytes)
        label = name or "symbols"
    else:
        with open(path_or_bytes, "rb") as f:
            data = f.read()
        label = name or os.path.basename(path_or_bytes)
    if data[:4] == b"\x7fELF":
        syms = Symbols(_elf_entries(data), label)
    else:
        text = data.decode("latin-1")
        ents = _cw_entries(text)
        if not ents:
            ents = _gnu_entries(text)
        syms = Symbols(ents, label)
    if not len(syms):
        raise SymbolError("%s has no symbols undev can read (a CodeWarrior or GNU .map, or an ELF)" % label)
    return syms


def _cw_entries(text):
    out = []
    section = None
    for line in text.splitlines():
        low = line.strip().lower()
        if low.endswith("section layout"):
            section = low.split()[0]
            continue
        if not line.strip() or section is None:
            continue
        m = _CW_LINE.match(line)
        if not m:
            if low.startswith(("memory map", "linker generated symbols")):
                section = None
            continue
        start, size, vaddr, _foff, _align, name, obj = m.groups()
        if name.startswith(".") or name == "*fill*":
            continue
        size, vaddr = int(size, 16), int(vaddr, 16)
        if not vaddr:
            continue
        code = section in (".init", ".text") or section.startswith(".text")
        obj = (obj or "").replace("\t", " ").strip()
        out.append((vaddr, size, name, obj, code))
    return out


def _gnu_entries(text):
    out = []
    sec, obj = None, ""
    for line in text.splitlines():
        if line and not line[0].isspace():
            sec = line.split()[0] if line.split() else None
            continue
        m = _GNU_SEC.match(line)
        if m:
            obj = os.path.basename(m.group(4).strip())
            continue
        m = _GNU_SYM.match(line)
        if m and sec:
            addr = int(m.group(1), 16)
            name = m.group(2)
            if addr and not name.startswith(".") and "=" not in line:
                out.append((addr, 0, name, obj, sec.startswith((".text", ".init"))))
    return out


def _elf_entries(data):
    if data[4] != 1:
        raise SymbolError("only 32-bit ELF files are supported")
    end = ">" if data[5] == 2 else "<"
    shoff, = struct.unpack_from(end + "I", data, 0x20)
    shentsize, shnum, shstrndx = struct.unpack_from(end + "HHH", data, 0x2E)
    secs = [struct.unpack_from(end + "IIIIIIIIII", data, shoff + i * shentsize) for i in range(shnum)]
    out = []
    for name, typ, flags, addr, off, size, link, info, align, entsize in secs:
        if typ not in (2, 11):               # SHT_SYMTAB, SHT_DYNSYM
            continue
        stroff = secs[link][4]
        for k in range(size // 16):
            st_name, value, sz, st_info, _other, shndx = struct.unpack_from(end + "IIIBBH", data, off + 16 * k)
            kind = st_info & 0xF
            if kind not in (0, 1, 2) or not value or shndx == 0:
                continue
            n = data[stroff + st_name:data.index(b"\0", stroff + st_name)].decode("latin-1")
            if not n or n.startswith("$"):
                continue
            func = kind == 2 or (kind == 0 and shndx < len(secs) and secs[shndx][2] & 4)   # SHF_EXECINSTR
            out.append((value, sz, n, "", bool(func)))
    return out


# ----------------------------------------------------------------------------- CodeWarrior names
_BASIC = {"v": "void", "b": "bool", "c": "char", "s": "short", "i": "int", "l": "long", "x": "long long",
          "f": "float", "d": "double", "r": "long double", "w": "wchar_t", "e": "..."}


def demangle(name):
    """CodeWarrior's C++ names, e.g. Draw__4GameFv -> Game::Draw(), __ct__4GameFi -> Game::Game(int).
    Anything it doesn't follow is returned as it is."""
    try:
        return _demangle(name) or name
    except (IndexError, ValueError):
        return name


def _demangle(name):
    i = name.find("__", 1)
    while i > 0 and i + 2 < len(name) and not (name[i + 2].isdigit() or name[i + 2] in "QF"):
        i = name.find("__", i + 1)
    if i <= 0 or i + 2 >= len(name):
        return None
    base, rest = name[:i], name[i + 2:]
    quals, pos = [], 0
    if rest[pos] == "Q":
        n = int(rest[pos + 1])
        pos += 2
        for _ in range(n):
            q, pos = _ident(rest, pos)
            quals.append(q)
    elif rest[pos].isdigit():
        q, pos = _ident(rest, pos)
        quals.append(q)
    const = False
    if pos < len(rest) and rest[pos] == "C":
        const, pos = True, pos + 1
    args, func = [], False
    if pos < len(rest) and rest[pos] == "F":
        func, pos = True, pos + 1
        while pos < len(rest):
            t, pos = _type(rest, pos)
            args.append(t)
    elif pos < len(rest):
        return None
    cls = quals[-1].split("<")[0] if quals else ""
    if base == "__ct":
        base = cls
    elif base == "__dt":
        base = "~" + cls
    elif base.startswith("__"):
        ops = {"__as": "operator=", "__eq": "operator==", "__ne": "operator!=", "__pl": "operator+",
               "__mi": "operator-", "__ml": "operator*", "__dv": "operator/", "__vc": "operator[]",
               "__cl": "operator()", "__nw": "operator new", "__dl": "operator delete",
               "__nwa": "operator new[]", "__dla": "operator delete[]", "__lt": "operator<", "__gt": "operator>",
               "__le": "operator<=", "__ge": "operator>=", "__apl": "operator+=", "__ami": "operator-="}
        base = ops.get(base, base)
    if args == ["void"]:
        args = []
    full = "::".join(quals + [base])
    return full + ("(%s)" % ", ".join(args) if func else "") + (" const" if const else "")


def _ident(s, pos):
    j = pos
    while s[j].isdigit():
        j += 1
    n = int(s[pos:j])
    return s[j:j + n], j + n


def _type(s, pos):
    pre = ""
    while s[pos] in "CVSU":
        pre += {"C": "const ", "V": "volatile ", "S": "signed ", "U": "unsigned "}[s[pos]]
        pos += 1
    c = s[pos]
    if c in "PR":
        if s[pos + 1] == "F":                 # pointer to a function: PF<args>_<return type>
            t, pos = _type(s, pos + 1)
            return pre + (t if c == "P" else t.replace("(*)", "(&)")), pos
        t, pos = _type(s, pos + 1)
        return pre + t + ("*" if c == "P" else "&"), pos
    if c in _BASIC:
        return pre + _BASIC[c], pos + 1
    if c.isdigit():
        t, pos = _ident(s, pos)
        return pre + t, pos
    if c == "Q":
        n = int(s[pos + 1])
        pos += 2
        parts = []
        for _ in range(n):
            q, pos = _ident(s, pos)
            parts.append(q)
        return pre + "::".join(parts), pos
    if c == "A":                              # array: A<n>_<type>
        j = s.index("_", pos)
        n = s[pos + 1:j]
        t, pos = _type(s, j + 1)
        return pre + "%s[%s]" % (t, n), pos
    if c == "F":                              # function pointer: F<args>_<ret>
        pos += 1
        args = []
        while s[pos] != "_":
            t, pos = _type(s, pos)
            args.append(t)
        ret, pos = _type(s, pos + 1)
        return pre + "%s (*)(%s)" % (ret, ", ".join(a for a in args if a != "void")), pos
    raise ValueError("unknown type code %r" % c)


# ----------------------------------------------------------------------------- crash dumps
_HEX = r"0x([0-9a-fA-F]{1,8})"
_RULES = [
    # (pattern, which groups hold code addresses, label)
    (re.compile(r"^\s*" + _HEX + r":\s+" + _HEX + r"\s+" + _HEX + r"\s*$"), (3,), None),     # stack frame
    (re.compile(r"\bLR\s+=\s+" + _HEX), (1,), "LR"),
    (re.compile(r"\bSRR0\s+=\s+" + _HEX), (1,), "SRR0"),
    (re.compile(r"Instruction at " + _HEX), (1,), "at"),
    (re.compile(r"fetch instruction from invalid address " + _HEX), (1,), "at"),
    (re.compile(r"\bPC\s*[=:]\s*" + _HEX), (1,), "PC"),
]
_REG = re.compile(r"\b(r\d{1,2})\s+=\s+" + _HEX)


class Annotator:
    """Adds function names to crash-dump lines. feed(text) returns the text with names added
    to the lines it completes (keeps a partial last line until its end arrives)."""

    def __init__(self, symbols):
        self.syms = symbols
        self.partial = ""

    def notes(self, line):
        """What the addresses in one line are, or None."""
        notes = []
        for rx, groups, label in _RULES:
            m = rx.search(line)
            if not m:
                continue
            for g in groups:
                d = self.syms.describe(int(m.group(g), 16), functions_only=True)
                if d:
                    notes.append(("%s: %s" % (label, d)) if label else d)
            if notes:
                break
        if not notes and "= 0x" in line:
            for m in _REG.finditer(line):               # a register holding a code address (a function pointer)
                d = self.syms.describe(int(m.group(2), 16), functions_only=True)
                if d:
                    notes.append("%s: %s" % (m.group(1), d))
        return "; ".join(notes) if notes else None

    def line(self, line):
        n = self.notes(line)
        return line + "   <- " + n if n else line

    def feed(self, text, separate=False):
        """Lines with names added. separate=False: on the same line, so a line is held until it
        ends. separate=True: text passes straight through, and the names follow on a line of
        their own once a line ends (for live output)."""
        if separate:
            out = []
            for piece in re.split(r"(\n)", text):
                if piece == "\n":
                    line, self.partial = self.partial, ""
                    out.append("\n")
                    n = self.notes(line.rstrip("\r"))
                    if n:
                        out.append("        <- %s\n" % n)
                elif piece:
                    self.partial += piece
                    out.append(piece)
            return "".join(out)
        text = self.partial + text
        lines = text.split("\n")
        self.partial = lines.pop()
        out = [self.line(l.rstrip("\r")) for l in lines]
        return "\n".join(out) + ("\n" if lines else "")

    def flush(self):
        rest, self.partial = self.partial, ""
        return self.line(rest) if rest else ""


def annotate(text, symbols):
    a = Annotator(symbols)
    return a.feed(text) + a.flush()


# ----------------------------------------------------------------------------- finding symbols
SYMBOL_EXTS = (".map", ".elf", ".plf")


def candidates(disc_path):
    """Symbol files that probably belong to a disc: next to it with the same name, in its game
    folder (an unpacked .rpf or a .dlf's folder), then any .map/.elf beside it."""
    if not disc_path:
        return []
    out = []
    d = os.path.dirname(os.path.abspath(disc_path))
    stem = os.path.splitext(os.path.basename(disc_path))[0]
    for ext in SYMBOL_EXTS:
        out.append(os.path.join(d, stem + ext))
    for sub in ("", "sys", "files", os.path.join("..", "sys"), os.path.join(stem, "sys"), os.path.join(stem, "files")):
        p = os.path.join(d, sub)
        try:
            names = sorted(os.listdir(p))
        except OSError:
            continue
        for n in names:
            if n.lower().endswith(SYMBOL_EXTS):
                out.append(os.path.join(p, n))
    seen, res = set(), []
    for p in out:
        k = os.path.normcase(os.path.abspath(p))
        if k not in seen and os.path.isfile(p):
            seen.add(k)
            res.append(os.path.abspath(p))
    return res


def on_disc(img, fs_base, shift=2):
    """[(name, size, reader)] for .map/.elf files inside a disc's file system."""
    from .discbuild import read_fst
    try:
        ents = read_fst(lambda o, n: img.read(fs_base + o, n)[0], shift)[0]
    except Exception:
        return []
    out = []
    for e in ents:
        parts, is_dir = e[0], e[1]
        if is_dir or not parts or not parts[-1].lower().endswith(SYMBOL_EXTS):
            continue
        off, size = e[2], e[3]
        out.append(("/".join(parts), size, (lambda o=off, n=size: img.read(fs_base + o, n)[0])))
    return out

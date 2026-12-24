"""Build, pack, unpack and read Wii development discs in Nintendo's NDEV formats.

Formats (worked out from NdevMakeDlf.exe, DlfFile.dll, rdpack.exe and real files):

  .rcf  raw disc bytes 0 .. 0x840000: a disc header (game ID, title, hashing and
        encryption turned off) followed by the SDK's rvl.bin (disc 0x40000..0x840000:
        partition table, update partition, and a game partition header whose ticket
        and TMD are Nintendo's stock dev-signed ones).  Nothing is ever re-signed.
  .dsf  the game partition's system area: boot.bin, bi2, apploader, DOL, FST.
  .dlf  text, CRLF:   v2.00
                      RVL_CONFIG_FILE,"<.rcf>"
                      0x0000000000000000,"<.dsf>"
                      0x<16 hex digits>,"<file>"      (partition data offsets)
                      0x<end>,""
  .rpf  all of the above packed into one file (Nintendo's rdpack); see undev.RpfImage.

Layout rules copied from NdevMakeDlf (checked byte for byte against Nintendo's output):
files in FST order (names sorted by their upper-case form), 4-byte aligned or [LbaAlign]-aligned,
packed backwards from the outer edge so the last one ends 0x20 before the end of the
user area.
"""
import fnmatch, os, struct
from dataclasses import dataclass, field

RCF_SIZE = 0x840000          # disc bytes before the game partition's data
SYS_BASE = 0x40000           # rvl.bin covers disc 0x40000 .. 0x840000
SYS_SIZE = RCF_SIZE - SYS_BASE
WII_MAGIC = 0x5D1C9EA3
DOL_ALIGN = 0x100
FST_ALIGN = 0x100
DEFAULT_ALIGN = [(1, "*.adp", 0x8000), (1, "*.wav", 0x8000), (1, "*.pcm", 0x8000),
                 (1, "*.dat", 0x8000), (1, "*.hvqm", 0x8000)]
SKIP_NAMES = {"thumbs.db", "desktop.ini", ".ds_store"}


class BuildError(Exception):
    pass


def _up(x, a):
    return (x + a - 1) // a * a


def _down(x, a):
    return x // a * a


def _enc(name):
    try:
        return name.encode("cp932")
    except UnicodeEncodeError:
        return name.encode("latin-1", "replace")


def _dec(raw):
    try:
        return raw.decode("cp932")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


# =========================================================================== settings
@dataclass
class BuildSettings:
    """The .ddf values undev supports (names follow Nintendo's sections)."""
    game_name: str = "RABA"           # [DiskID] GameName (4 characters)
    company: str = "ZZ"               # [DiskID] Company (2 characters)
    disc_number: int = 0
    game_version: int = 0
    title: str = "Sample Game Name"   # [DiskID] DiskInfo
    fst_max_length: int = 0           # [BB2] 0 = the FST's own size
    fst_end_address: int = 0x80400000
    user_end: int = 0x100000000       # [BB2] FSTuserEnd: 0x100000000 single layer, 0x1DC000000 dual
    outer: bool = True                # [Layout] "*",1  (from the outer edge, Nintendo's default)
    lba_align: list = field(default_factory=lambda: list(DEFAULT_ALIGN))
    debug_flag: object = None         # [BI2] DEBUGFLAG override (None = keep bi2.bin's)
    keep_boot_id: bool = False        # use boot.bin's ID/title instead of the fields above

    def game_id(self):
        return (self.game_name + "    ")[:4] + (self.company + "  ")[:2]


# =========================================================================== sources
@dataclass
class GameSource:
    """What a disc is built from."""
    dvdroot: str                      # folder that becomes the disc's file system
    boot: bytes = None                # boot.bin (0x440), optional
    bi2: bytes = None                 # bi2.bin (0x2000)
    apploader: bytes = None
    dol: bytes = None                 # main.dol
    system_area: bytes = None         # disc 0x40000..0x840000 (rvl.bin or from an .rpf/.rcf)
    origin: str = ""
    entries: list = None              # instead of scanning dvdroot: [(parts, is_dir, size, Extent)]


class Extent:
    """A file's bytes inside something else (a retail disc's partition), so a disc can be
    built without extracting the files first. read(offset, n) -> bytes."""

    def __init__(self, read, offset, size, name):
        self.read, self.offset, self.size, self.name = read, offset, size, name

    def __str__(self):
        return self.name

    def chunks(self, step=1 << 20):
        pos = 0
        while pos < self.size:
            n = min(step, self.size - pos)
            yield self.read(self.offset + pos, n)
            pos += n


def find_sys_dir(folder):
    """The 'sys' folder of an extracted disc (folder/sys, folder/DATA/sys, folder/*/sys)."""
    cands = [os.path.join(folder, "sys"), os.path.join(folder, "DATA", "sys")]
    try:
        cands += [os.path.join(folder, d, "sys") for d in sorted(os.listdir(folder))]
    except OSError:
        pass
    for c in cands:
        if os.path.isfile(os.path.join(c, "boot.bin")) or os.path.isfile(os.path.join(c, "main.dol")):
            return c
    return None


def _maybe(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def system_area_from(path):
    """Disc 0x40000..0x840000 from an SDK rvl.bin, an .rcf, an .rpf or a raw unencrypted image."""
    with open(path, "rb") as f:
        head = f.read(4)
        f.seek(0, 2)
        size = f.tell()
        if len(head) == 4 and struct.unpack("<I", head)[0] == 0xE0F92B6A:     # .rpf
            f.seek(0x18)
            base = struct.unpack("<I", f.read(4))[0]
            f.seek(base + SYS_BASE)
            return f.read(SYS_SIZE)
        if size == SYS_SIZE:                                                    # rvl.bin
            f.seek(0)
            return f.read()
        if size >= RCF_SIZE:                                                    # .rcf / raw disc
            f.seek(SYS_BASE)
            return f.read(SYS_SIZE)
    raise BuildError("%s doesn't contain a Wii system area (needs at least %#x bytes)"
                     % (os.path.basename(path), RCF_SIZE))


def load_game_folder(folder, system_area=None):
    """A folder with sys/ (boot.bin, bi2.bin, apploader.img, main.dol) and files/.
    undev's own unpack also leaves disc/rvl.bin there, which is used if no other
    system area is given."""
    sysd = find_sys_dir(folder)
    if not sysd:
        raise BuildError("no sys/ folder with boot.bin or main.dol in %s" % folder)
    top = os.path.dirname(sysd)
    files = os.path.join(top, "files")
    if not os.path.isdir(files):
        raise BuildError("no files/ folder next to %s" % sysd)
    src = GameSource(dvdroot=files, boot=_maybe(os.path.join(sysd, "boot.bin")),
                     bi2=_maybe(os.path.join(sysd, "bi2.bin")),
                     apploader=_maybe(os.path.join(sysd, "apploader.img")),
                     dol=_maybe(os.path.join(sysd, "main.dol")), origin=top)
    if system_area is not None:
        src.system_area = system_area
    else:
        for p in (os.path.join(top, "disc", "rvl.bin"), os.path.join(folder, "disc", "rvl.bin")):
            if os.path.exists(p):
                src.system_area = system_area_from(p)
                break
    return src


# =========================================================================== DOL / FST
def dol_size(dol):
    if len(dol) < 0x100:
        raise BuildError("main.dol is too short to be a DOL")
    offs = struct.unpack(">18I", dol[0:0x48])
    sizes = struct.unpack(">18I", dol[0x90:0xD8])
    end = max([o + s for o, s in zip(offs, sizes) if s] + [0x100])
    return end


def scan_dvdroot(root):
    """[(path parts, is_dir, size, full path)] in FST order: names sorted by their upper-case
    form, like NdevMakeDlf (so '_' sorts after letters)."""
    out = []

    def walk(d, parts):
        try:
            ents = [e for e in os.scandir(d) if e.name.lower() not in SKIP_NAMES]
        except OSError as e:
            raise BuildError("can't read %s: %s" % (d, e))
        ents.sort(key=lambda e: e.name.upper())
        for e in ents:
            if e.is_dir():
                out.append((parts + [e.name], True, 0, e.path))
                walk(e.path, parts + [e.name])
            else:
                out.append((parts + [e.name], False, e.stat().st_size, e.path))
    walk(root, [])
    return out


def build_fst(entries, offsets):
    """FST bytes for scan_dvdroot() entries; offsets[i] = partition offset of file i."""
    n = len(entries) + 1
    names, nmap = bytearray(), []
    for parts, *_ in entries:
        nmap.append(len(names))
        names += _enc(parts[-1]) + b"\0"
    recs = [struct.pack(">III", 0x01000000, 0, n)]
    # parent index / next index for directories
    for i, (parts, is_dir, size, _p) in enumerate(entries):
        idx = i + 1
        if is_dir:
            depth = len(parts)
            parent = 0
            for j in range(i - 1, -1, -1):
                if entries[j][1] and len(entries[j][0]) == depth - 1 and entries[j][0] == parts[:-1]:
                    parent = j + 1
                    break
            nxt = idx + 1
            while nxt - 1 < len(entries) and entries[nxt - 1][0][:depth] == parts and len(entries[nxt - 1][0]) > depth:
                nxt += 1
            recs.append(struct.pack(">III", 0x01000000 | nmap[i], parent, nxt))
        else:
            recs.append(struct.pack(">III", nmap[i], offsets.get(i, 0) >> 2, size))
    return b"".join(recs) + bytes(names)


# =========================================================================== layout
@dataclass
class Layout:
    rcf: bytes
    dsf: bytes
    files: list            # [(partition offset, size, path)] ascending, zero-size files left out
    end: int               # partition offset of the end line / end marker
    game_id: str
    title: str
    warnings: list

    @property
    def disc_size(self):
        return RCF_SIZE + self.end

    def summary(self):
        used = sum(s for _o, s, _p in self.files)
        return ("%s  %r: system area %d KiB, %d files, %.1f MiB of data, disc size %#x"
                % (self.game_id, self.title, len(self.dsf) // 1024, len(self.files),
                   used / 1048576, self.disc_size))


def _align_for(name, path, rules):
    best = None
    for prio, pat, al in rules:
        if fnmatch.fnmatch(name.lower(), pat.lower()) or fnmatch.fnmatch(path.lower(), pat.lower()):
            if best is None or prio > best[0]:
                best = (prio, al)
    return max(4, best[1]) if best else 4


def make_layout(src, st):
    """Lay out a disc the way NdevMakeDlf does. Returns a Layout."""
    warnings = []
    if src.system_area is None or len(src.system_area) != SYS_SIZE:
        raise BuildError("no system area: choose the SDK's rvl.bin or an existing .rpf to take it from")
    if not src.apploader:
        raise BuildError("no apploader.img (sys/apploader.img, or the SDK's RVL/boot/apploader.img)")
    if not src.dol:
        raise BuildError("no main.dol")
    bi2 = bytearray((src.bi2 or b"")[:0x2000].ljust(0x2000, b"\0"))
    if not src.bi2:
        warnings.append("no bi2.bin: using an empty one")
    if st.debug_flag is not None:
        struct.pack_into(">I", bi2, 0x0C, int(st.debug_flag))
    boot = bytearray((src.boot or b"")[:0x440].ljust(0x440, b"\0"))
    if st.keep_boot_id and src.boot:
        gid, title = boot[0:6].decode("latin-1"), _dec(boot[0x20:0x60].split(b"\0")[0])
    else:
        gid, title = st.game_id(), st.title
        boot[0:6] = gid.encode("latin-1", "replace")[:6].ljust(6, b"\0")
        boot[6], boot[7] = st.disc_number & 0xFF, st.game_version & 0xFF
        boot[0x20:0x60] = _enc(title)[:0x3F].ljust(0x40, b"\0")
    struct.pack_into(">I", boot, 0x18, WII_MAGIC)
    boot[0x60] = boot[0x61] = 1                 # hashing and encryption off
    # system area: boot.bin, bi2, apploader, DOL, FST
    app_end = 0x2440 + len(src.apploader)
    dol_off = _up(app_end, DOL_ALIGN)
    dsize = dol_size(src.dol)
    dol = src.dol[:dsize].ljust(dsize, b"\0")
    fst_off = _up(dol_off + dsize, FST_ALIGN)
    entries = src.entries if src.entries is not None else scan_dvdroot(src.dvdroot)
    files = [(i, e) for i, e in enumerate(entries) if not e[1]]
    fst_len = _up(len(build_fst(entries, {})), 4)
    sys_end = fst_off + fst_len
    user_end_rel = st.user_end - RCF_SIZE
    offsets = {}
    if st.outer:
        pos = (user_end_rel - 0x20) & ~3
        for i, (parts, _d, size, path) in reversed(files):
            al = _align_for(parts[-1], "/".join(parts), st.lba_align)
            pos = _down(pos - size, al)
            offsets[i] = pos
        lowest = min(offsets.values()) if offsets else user_end_rel
        if lowest < sys_end:
            raise BuildError("the files don't fit: %d bytes over (use a dual-layer size)" % (sys_end - lowest))
        file_end = (user_end_rel - 0x20) & ~3
    else:
        pos = _up(sys_end, 0x8000)
        for i, (parts, _d, size, path) in files:
            al = _align_for(parts[-1], "/".join(parts), st.lba_align)
            pos = _up(pos, al)
            offsets[i] = pos
            pos += size
        if pos + 0x20 > user_end_rel:
            raise BuildError("the files don't fit: %d bytes over (use a dual-layer size)" % (pos + 0x20 - user_end_rel))
        file_end = _up(pos, 4)
    fst = build_fst(entries, offsets)
    fst += b"\0" * (-len(fst) % 4)
    fst_ram = st.fst_end_address - _up(len(fst), 0x20)
    if fst_ram < 0x80000000:
        warnings.append("FST end address leaves the FST outside MEM1")
    sys_rounded = _up(sys_end, 0x8000)
    fst_max = max(st.fst_max_length, len(fst))
    struct.pack_into(">8I", boot, 0x420, dol_off >> 2, fst_off >> 2, len(fst) >> 2, _up(fst_max, 4) >> 2,
                     fst_ram, sys_rounded >> 2, (file_end - sys_rounded) >> 2, 0)
    dsf = bytearray(sys_end)
    dsf[0:0x440] = boot
    dsf[0x440:0x2440] = bi2
    dsf[0x2440:app_end] = src.apploader
    dsf[dol_off:dol_off + dsize] = dol
    dsf[fst_off:fst_off + len(fst)] = fst
    header = bytearray(SYS_BASE)
    header[0:0x420] = boot[0:0x420]
    rcf = bytes(header) + bytes(src.system_area)
    flist = sorted((offsets[i], e[2], e[3]) for i, e in files if e[2] > 0)
    return Layout(rcf=rcf, dsf=bytes(dsf), files=flist, end=user_end_rel, game_id=gid,
                  title=title, warnings=warnings)


# =========================================================================== writers
def _copy(path, out, progress, done, total, cancel):
    if isinstance(path, Extent):
        for b in path.chunks():
            if cancel and cancel():
                raise BuildError("cancelled")
            out.write(b)
            done += len(b)
            if progress:
                progress(done, total)
        return done
    with open(path, "rb") as f:
        while True:
            if cancel and cancel():
                raise BuildError("cancelled")
            b = f.read(1 << 20)
            if not b:
                return done
            out.write(b)
            done += len(b)
            if progress:
                progress(done, total)


def write_rpf(layout, path, progress=None, cancel=None):
    """Write an .rpf (same bytes rdpack would produce from the equivalent .dlf)."""
    ents = [(0, len(layout.rcf), len(layout.dsf))]
    doff = len(layout.rcf) + len(layout.dsf)
    for off, size, _p in layout.files:
        ents.append((off, doff, size))
        doff += size
    ents.append((layout.end, doff, RCF_SIZE + layout.end))
    n = len(ents)
    base = 0x20 + 24 * n
    total = base + doff
    tmp = path + ".part"
    with open(tmp, "wb") as out:
        out.write(struct.pack("<8I", 0xE0F92B6A, 0, 0x20, 0, 0x20, n, base, 0))
        for e in ents:
            out.write(struct.pack("<3Q", *e))
        out.write(layout.rcf)
        out.write(layout.dsf)
        done = base + len(layout.rcf) + len(layout.dsf)
        for off, size, p in layout.files:
            before = done
            done = _copy(p, out, progress, done, total, cancel)
            if done - before != size:
                raise BuildError("%s changed size while building" % p)
    os.replace(tmp, path)
    return total


def write_dlf(layout, dlf_path, absolute=False):
    """Write <name>.dlf plus <name>.rcf and <name>.dsf next to it. The .dlf points at the
    game's files where they are (relative paths unless absolute=True)."""
    if any(isinstance(p, Extent) for _o, _s, p in layout.files):
        raise BuildError("a .dlf points at files on disk: extract the game first")
    stem = os.path.splitext(dlf_path)[0]
    rcf, dsf = stem + ".rcf", stem + ".dsf"
    with open(rcf, "wb") as f:
        f.write(layout.rcf)
    with open(dsf, "wb") as f:
        f.write(layout.dsf)
    here = os.path.dirname(os.path.abspath(dlf_path))

    def ref(p):
        p = os.path.abspath(p)
        if not absolute:
            try:
                p = os.path.relpath(p, here)
            except ValueError:          # another drive
                pass
        return p.replace("/", "\\")
    lines = ["v2.00", 'RVL_CONFIG_FILE,"%s"' % ref(rcf), '0x%016x,"%s"' % (0, ref(dsf))]
    lines += ['0x%016x,"%s"' % (off, ref(p)) for off, _s, p in layout.files]
    lines.append('0x%016x,""' % layout.end)
    with open(dlf_path, "w", newline="\r\n", encoding="cp932", errors="replace") as f:
        f.write("\n".join(lines) + "\n")
    return [dlf_path, rcf, dsf]


# =========================================================================== reading .dlf
class DlfError(Exception):
    pass


def parse_dlf(path):
    """Returns (version, rcf path or None, [(offset, path)], end offset)."""
    here = os.path.dirname(os.path.abspath(path))
    raw = open(path, "rb").read()
    text = _dec(raw)
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines or not lines[0].lower().startswith("v"):
        raise DlfError("not a .dlf (no version line)")
    ver = lines[0][1:]
    if ver not in ("2.00", "1.00"):
        raise DlfError("unsupported .dlf version %s" % ver)

    def fix(p):
        p = p.replace("\\", os.sep) if os.sep == "/" else p
        return p if os.path.isabs(p) else os.path.join(here, p)
    rcf, items, end = None, [], None
    for ln in lines[1:]:
        if ln.upper().startswith("RVL_CONFIG_FILE"):
            rcf = fix(ln.split(",", 1)[1].strip().strip('"'))
            continue
        try:
            a, b = ln.split(",", 1)
            off = int(a.strip(), 16)
        except ValueError:
            raise DlfError("bad line: %s" % ln)
        name = b.strip()
        if not (name.startswith('"') and name.endswith('"')):
            raise DlfError("bad file name: %s" % ln)
        name = name[1:-1]
        if name == "":
            end = off
        else:
            items.append((off, fix(name)))
    return ver, rcf, items, end


class DlfImage:
    """Serve a .dlf disc layout (Wii v2.00 with .rcf, or GameCube v1.00) like ODEM does."""

    def __init__(self, path):
        self.path = path
        self.version, self.rcf_path, items, end = parse_dlf(path)
        self.prefix = b""
        if self.rcf_path:
            if not os.path.exists(self.rcf_path):
                raise DlfError("missing %s" % self.rcf_path)
            self.prefix = open(self.rcf_path, "rb").read()
        self.base = len(self.prefix)
        self.extents = []
        missing = []
        for off, p in items:
            try:
                size = os.path.getsize(p)
            except OSError:
                missing.append(p)
                continue
            self.extents.append((self.base + off, size, p))
        if missing:
            raise DlfError("%d file(s) listed in the .dlf are missing, e.g. %s" % (len(missing), missing[0]))
        self.extents.sort()
        self.starts = [e[0] for e in self.extents]
        last = max([o + s for o, s, _ in self.extents] + [self.base])
        self.size = self.base + end if end is not None else max(last, 0x100000000 if self.base else 0x57058000)
        self._fh = {}

    def _open(self, p):
        f = self._fh.get(p)
        if f is None:
            if len(self._fh) > 64:
                for x in self._fh.values():
                    x.close()
                self._fh.clear()
            f = self._fh[p] = open(p, "rb")
        return f

    def read(self, offset, length):
        import bisect
        out = bytearray(length)
        end = offset + length
        if offset < self.base:
            n = min(end, self.base) - offset
            out[0:n] = self.prefix[offset:offset + n]
        i = max(0, bisect.bisect_right(self.starts, offset) - 1)
        while i < len(self.extents):
            a, s, p = self.extents[i]
            if a >= end:
                break
            lo, hi = max(offset, a), min(end, a + s)
            if lo < hi:
                f = self._open(p)
                f.seek(lo - a)
                b = f.read(hi - lo)
                out[lo - offset:lo - offset + len(b)] = b
            i += 1
        return bytes(out), end <= self.size

    def describe(self):
        h = self.read(0, 0x80)[0]
        return ["disc layout file (.dlf v%s)" % self.version,
                "  game id %s  title %r" % (h[0:6].decode("latin-1"), _dec(h[0x20:0x60].split(b"\0")[0])),
                "  %d files + system area (.dsf), .rcf %#x bytes, emulated disc size %#x" % (
                    len(self.extents) - 1, self.base, self.size)]


# =========================================================================== rpf <-> folder
def read_fst(read_part, shift=2):
    """[(parts, is_dir, offset, size)] from a partition reader read_part(off, n). Wii
    offsets are stored >> 2; pass shift=0 for a GameCube disc, which stores bytes."""
    boot = read_part(0, 0x440)
    dol, fst, fsz = (x << shift for x in struct.unpack(">III", boot[0x420:0x42C]))
    fstb = read_part(fst, fsz)
    n = struct.unpack(">I", fstb[8:12])[0]
    strt = 12 * n
    out, stack = [], []
    for i in range(1, n):
        while stack and i >= stack[-1][0]:
            stack.pop()
        t, a, b = struct.unpack(">III", fstb[12 * i:12 * i + 12])
        nm = _dec(fstb[strt + (t & 0xFFFFFF):].split(b"\0")[0])
        parts = (stack[-1][1] if stack else []) + [nm]
        if t >> 24:
            out.append((parts, True, 0, 0))
            stack.append((b, parts))
        else:
            out.append((parts, False, a << shift, b))
    return out, boot, dol, fst, fsz


def _safe_parts(parts):
    for p in parts:
        if p in ("", ".", "..") or "/" in p or "\\" in p or ":" in p:
            raise BuildError("unsafe file name in the FST: %r" % "/".join(parts))
    return parts


def unpack(img, out_dir, name=None, progress=None, cancel=None):
    """Unpack an .rpf (or a .dlf, or an unencrypted image) into an editable game folder:
         sys/boot.bin bi2.bin apploader.img main.dol fst.bin
         disc/rvl.bin        (the system area: partition table and dev-signed partition header)
         files/...           (the disc's file system)
         <name>.dlf .rcf .dsf (serve the folder directly, or rebuild an .rpf later)"""
    pd = getattr(img, "part_data", None) or RCF_SIZE

    def part(off, n):
        return img.read(pd + off, n)[0]
    rcf = img.read(0, RCF_SIZE)[0]
    ents, boot, dol_off, fst_off, fst_sz = read_fst(part)
    os.makedirs(os.path.join(out_dir, "sys"), exist_ok=True)
    os.makedirs(os.path.join(out_dir, "disc"), exist_ok=True)
    os.makedirs(os.path.join(out_dir, "files"), exist_ok=True)
    bi2 = part(0x440, 0x2000)
    ah = part(0x2440, 0x20)
    app_len = 0x20 + sum(struct.unpack(">II", ah[0x14:0x1C]))
    app = part(0x2440, app_len)
    dhead = part(dol_off, 0x100)
    offs, sizes = struct.unpack(">18I", dhead[0:0x48]), struct.unpack(">18I", dhead[0x90:0xD8])
    dlen = max([o + s for o, s in zip(offs, sizes) if s] + [0x100])
    w = {"sys/boot.bin": boot, "sys/bi2.bin": bi2, "sys/apploader.img": app,
         "sys/main.dol": part(dol_off, dlen), "sys/fst.bin": part(fst_off, fst_sz),
         "disc/rvl.bin": rcf[SYS_BASE:RCF_SIZE]}
    for rel, data in w.items():
        with open(os.path.join(out_dir, *rel.split("/")), "wb") as f:
            f.write(data)
    total = sum(e[3] for e in ents if not e[1]) or 1
    done = 0
    for parts, is_dir, off, size in ents:
        if cancel and cancel():
            raise BuildError("cancelled")
        target = os.path.join(out_dir, "files", *_safe_parts(parts))
        if is_dir:
            os.makedirs(target, exist_ok=True)
            continue
        with open(target, "wb") as f:
            pos = 0
            while pos < size:
                n = min(1 << 20, size - pos)
                f.write(part(off + pos, n))
                pos += n
                done += n
                if progress:
                    progress(done, total)
    # a .dlf for the unpacked folder, using its own rcf/dsf and files
    name = name or "disc"
    dsf_len = fst_off + fst_sz
    lay = Layout(rcf=rcf, dsf=part(0, dsf_len),
                 files=sorted((off, size, os.path.join(out_dir, "files", *parts))
                              for parts, is_dir, off, size in ents if not is_dir and size),
                 end=img.size - pd, game_id=boot[0:6].decode("latin-1"),
                 title=_dec(boot[0x20:0x60].split(b"\0")[0]), warnings=[])
    write_dlf(lay, os.path.join(out_dir, name + ".dlf"))
    return lay


def layout_from_dlf(path):
    """A Layout from an existing .dlf set (to pack it into an .rpf)."""
    ver, rcf, items, end = parse_dlf(path)
    if ver != "2.00" or not rcf:
        raise BuildError("only Wii .dlf files (v2.00 with an .rcf) can be packed")
    items = sorted(items)
    if not items or items[0][0] != 0:
        raise BuildError("the .dlf has no system area (.dsf) at offset 0")
    dsf = open(items[0][1], "rb").read()
    rcfb = open(rcf, "rb").read()
    files = [(o, os.path.getsize(p), p) for o, p in items[1:] if os.path.getsize(p)]
    if end is None:
        end = 0x100000000 - len(rcfb)
    return Layout(rcf=rcfb, dsf=dsf, files=files, end=end, game_id=dsf[0:6].decode("latin-1"),
                  title=_dec(dsf[0x20:0x60].split(b"\0")[0]), warnings=[])


# =========================================================================== image info
def image_info(path):
    """Plain facts about a disc source, for the GUI and `undev inspect`."""
    import undev
    info = {"path": path, "file": os.path.basename(path)}
    try:
        info["bytes"] = os.path.getsize(path)
        img = undev.open_image(path)
    except Exception as e:
        info["error"] = str(e)
        reason = getattr(e, "reason", None)
        if reason:                                  # a password-protected master (rvmcrypt.RvmLocked)
            ext = os.path.splitext(path)[1].lower()
            info["locked"] = reason
            info["protected"] = True
            info["type"] = "Master image (%s), password-protected" % ext
            info["notes"] = [str(e)[0].upper() + str(e)[1:] + "."]
        return info
    info["kind"] = type(img).__name__.replace("Image", "")
    ext = os.path.splitext(path)[1].lower()
    info["type"] = {"RpfImage": "Packed dev disc (.rpf)", "DlfImage": "Disc layout (.dlf)",
                    "WbfsImage": "WBFS image (.wbfs)"}.get(
        type(img).__name__, "Master image (%s)" % ext if ext in (".rvm", ".gcm") else "Disc image (%s)" % ext)
    h = img.read(0, 0x80)[0]
    info["game_id"] = h[0:6].decode("latin-1", "replace").strip("\0")
    info["title"] = _dec(h[0x20:0x60].split(b"\0")[0])
    info["wii"] = struct.unpack(">I", h[0x18:0x1C])[0] == WII_MAGIC
    info["gamecube"] = not info["wii"] and struct.unpack(">I", h[0x1C:0x20])[0] == 0xC2339F3D
    info["hashing"] = h[0x60] == 0 and not info["gamecube"]
    info["encryption"] = h[0x61] == 0 and not info["gamecube"]
    info["size"] = img.size
    info["fs_base"], info["fs_shift"] = getattr(img, "part_data", None) or RCF_SIZE, 2
    if info["gamecube"]:
        header = getattr(img, "header", 0)
        info["type"] = "GameCube %s (%s)" % ("master" if header else "disc", ext)
        info["fs_base"], info["fs_shift"] = 0, 0
        info["audio_streaming"] = bool(h[8])
        info["stream_buffer"] = (h[9] & 0x0F) or 10
        notes = ["GameCube disc: the NDEV's System Menu boots it in GameCube mode "
                 "(the BC title, then MIOS from the console's NAND)."]
        if h[8]:
            notes.append("Uses DVD audio streaming (buffer size %d); undev streams it to the "
                         "console the way Nintendo's ODEM does." % info["stream_buffer"])
        if header:
            notes.append("Master image: served after its %#x-byte header." % header)
        elif ext == ".gcm":
            notes.append("Raw image (no master header): served from its first byte.")
        info["notes"] = notes
    if info["wii"]:
        from .ndevinfo import system_area_info
        sa = system_area_info(img.read(SYS_BASE, SYS_SIZE)[0])
        info.update({k: sa.get(k) for k in ("signed", "ios", "title_id", "ticket_issuer")})
        notes = []
        info["retail"] = sa.get("signed") == "retail"
        if info["retail"]:
            notes.append("Retail-signed: the NDEV can't boot it as it is. undev can rebuild it as a dev "
                         "disc on your SDK's dev-signed system area, without re-signing anything "
                         "(Convert…, or 'undev.py convert').")
        elif sa.get("signed") == "debug (dev)":
            notes.append("Dev-signed: serves as-is, no re-signing needed.")
        if ext == ".rvm":
            notes.append("RVT-R master: served after its 0x8000-byte header.")
        if info["encryption"] and not info["retail"] and type(img).__name__ not in ("RpfImage", "DlfImage"):
            notes.append("Encrypted game partition: serves as it is (the console decrypts it). For its file "
                         "names in the Disc access monitor, undev needs the dev common key: keys.bin from a "
                         "BootMii backup of your NDEV's NAND, saved as debug_common_key.bin next to undev (or "
                         "set in Settings).")
        info["notes"] = notes
    if getattr(img, "plain", None) is not None:
        how = {"password": "with its password",
               "padding": "without the password (worked out from the disc's zero padding)",
               "rebuilt": "without the password: its disc header was rebuilt from the game partition (makervm.dll "
                          "wasn't found to unscramble the original)"}.get(getattr(img, "unlocked_by", None), "")
        info.setdefault("notes", []).append(
            "Password-protected master (makervm -e), opened %s: undev unscrambles its first 128 KiB as it "
            "reads it, so it serves like any other." % how)
        info["type"] += ", password-protected"
        info["protected"] = True
    if getattr(img, "header", 0) == 0x8000:
        info.update(master_facts(img))
        if info["master_header"]:
            info.setdefault("notes", []).append(
                "Its master header doesn't check out (%s): the file may be damaged, or it wasn't made by "
                "makervm. Verify checks the whole disc." % info["master_header"])
    if not info["encryption"] or type(img).__name__ in ("RpfImage", "DlfImage"):
        try:
            pd, sh = info["fs_base"], info["fs_shift"]
            ents = read_fst(lambda o, n: img.read(pd + o, n)[0], sh)[0]
            info["files"] = sum(1 for e in ents if not e[1])
        except Exception:
            pass
    return info


def master_facts(img):
    """What a master's header and size say, without reading the disc: master_header (None if
    its checksum is right, else why not), master_layout, master_discs, master_crc."""
    from . import rvmmaster as rm
    img.f.seek(0)
    h = img.f.read(rm.HEADER)
    n = img.data_size
    layout = {rm.SL_SIZE: "a whole single-layer disc", rm.DL_SIZE: "a whole dual-layer disc",
              rm.GC_SIZE: "a whole GameCube disc"}.get(n)
    if layout is None:
        layout = ("stops after the last file (makervm -q)" if n % rm.BLOCK == 0 and n < rm.DL_SIZE else
                  "not a whole number of 32 KiB blocks" if n % rm.BLOCK else "longer than a disc")
    bad = rm.check_header(h)
    return {"master_header": bad, "master_layout": layout, "master_discs": h[0x844] if not bad else None,
            "master_crc": rm.disc_crc(h) if not bad else None}


# =========================================================================== disc map
class DiscMap:
    """What is at a disc offset: the disc header, the partition table, the partition's
    header, boot.bin, bi2.bin, the apploader, main.dol, the FST or a file (with the offset
    inside it). Used by the GUI's disc access monitor and the Disc drive page.

    `outer` regions are in disc offsets; `inner` ones are in the game partition's own
    offsets, which start at disc offset `part` and, on a disc with hashing on, skip the
    0x400 bytes of hashes at the start of every 0x8000-byte cluster."""

    def __init__(self, outer, inner=(), part=None, hashed=False, size=0, note=None, key_file=None, files=None):
        self.key_file = key_file        # the key file that decrypted the partition, if it was encrypted
        self.outer = sorted(outer)
        self.inner = sorted(inner)
        self.part, self.hashed, self.size, self.note = part, hashed, size, note
        self._os = [r[0] for r in self.outer]
        self._is = [r[0] for r in self.inner]
        self.files = files if files is not None else (sum(1 for r in self.inner if r[3] == "file") +
                                                       sum(1 for r in self.outer if r[3] == "file"))

    @staticmethod
    def _find(starts, regions, off):
        import bisect
        i = bisect.bisect_right(starts, off) - 1
        if i >= 0 and regions[i][0] <= off < regions[i][1]:
            return i
        return None

    def logical(self, off):
        """Partition offset of disc offset off (None for hashes or outside the partition)."""
        if self.part is None or off < self.part:
            return None
        rel = off - self.part
        if not self.hashed:
            return rel
        c, w = divmod(rel, 0x8000)
        return None if w < 0x400 else c * 0x7C00 + w - 0x400

    def lookup(self, off):
        """(name, kind, offset inside it) or None. kind: 'file', 'system' or 'hashes'."""
        if self.part is not None and off >= self.part and self.inner:
            lo = self.logical(off)
            if lo is None:
                return ("hashes", "hashes", 0)
            i = self._find(self._is, self.inner, lo)
            if i is not None:
                s, e, name, kind = self.inner[i]
                return (name, kind, lo - s)
            return None
        i = self._find(self._os, self.outer, off)
        if i is not None:
            s, e, name, kind = self.outer[i]
            return (name, kind, off - s)
        return None

    def spans(self, off, n):
        """[(name, kind, offset inside it, bytes)] for the n bytes at off, in order (only the
        parts that belong to something)."""
        out, end = [], off + n
        while off < end:
            hit = self.lookup(off)
            step = self._run(off, end, hit)
            if hit:
                if out and out[-1][0] == hit[0] and out[-1][2] + out[-1][3] == hit[2]:
                    out[-1] = (hit[0], hit[1], out[-1][2], out[-1][3] + step)
                else:
                    out.append((hit[0], hit[1], hit[2], step))
            off += step
        return out

    def _run(self, off, end, hit):
        """How far from off the same region (or gap) goes, up to end."""
        import bisect
        nxt = end
        if self.part is not None and off >= self.part and self.inner:
            rel = off - self.part
            if self.hashed:
                c, w = divmod(rel, 0x8000)
                if w < 0x400:
                    return min(end, self.part + c * 0x8000 + 0x400) - off
                nxt = min(nxt, self.part + (c + 1) * 0x8000)
            lo = self.logical(off)
            if hit:
                s, e = self.inner[self._find(self._is, self.inner, lo)][:2]
                lim = e - lo
            else:
                i = bisect.bisect_right(self._is, lo)
                lim = (self._is[i] - lo) if i < len(self._is) else end - off
            return max(1, min(nxt - off, lim))
        if self.part is not None and self.inner:
            nxt = min(nxt, self.part)
        if hit:
            s, e = self.outer[self._find(self._os, self.outer, off)][:2]
            return max(1, min(nxt, e) - off)
        i = bisect.bisect_right(self._os, off)
        lim = self._os[i] if i < len(self._os) else end
        return max(1, min(nxt, lim) - off)


def _dol_size(b):
    if len(b) < 0x100:
        return 0x100
    offs = struct.unpack(">18I", b[0:0x48])
    sizes = struct.unpack(">18I", b[0x90:0xD8])
    return max([0x100] + [o + s for o, s in zip(offs, sizes) if o and s])


ENCRYPTED_HELP = ("the game partition is encrypted: for file names, put debug_common_key.bin (the dev "
                  "common key, or keys.bin from a BootMii backup of your NDEV's NAND, renamed) next to undev "
                  "or in the games folder, or set it in Settings")


def disc_map(img, key_files=()):
    """A DiscMap for an open disc image (undev.open_image). key_files: candidate key files
    (undevlib.retail.key_files) for a disc whose game partition is encrypted."""
    h = img.read(0, 0x80)[0]
    size = img.size
    wii = struct.unpack(">I", h[0x18:0x1C])[0] == WII_MAGIC
    gc = not wii and struct.unpack(">I", h[0x1C:0x20])[0] == 0xC2339F3D
    outer, inner = [], []
    if gc:
        part, shift, hashed = 0, 0, False
        read = lambda o, n: img.read(o, n)[0]           # noqa: E731
    elif wii:
        outer.append((0, 0x40000, "disc header", "system"))
        outer.append((0x40000, 0x50000, "partition table", "system"))
        part = getattr(img, "part_data", None)
        pofs = None
        try:
            t = img.read(0x40000, 0x20)[0]
            for g in range(4):
                cnt, tab = struct.unpack(">II", t[8 * g:8 * g + 8])
                ents = img.read(tab << 2, 8 * min(cnt, 64))[0] if cnt else b""
                for k in range(0, len(ents), 8):
                    po, typ = struct.unpack(">II", ents[k:k + 8])
                    if typ == 0 and pofs is None:
                        pofs = po << 2
        except Exception:
            pofs = None
        if part is None and pofs is not None:
            ph = img.read(pofs + 0x2B8, 4)[0]
            part = pofs + (struct.unpack(">I", ph)[0] << 2) if len(ph) == 4 else None
        if part is None:
            part = RCF_SIZE
        ph_start = pofs if pofs is not None and 0x50000 <= pofs < part else 0x50000
        if ph_start > 0x50000:
            outer.append((0x50000, ph_start, "system area", "system"))
        outer.append((ph_start, part, "partition header (ticket, TMD, hashes)", "system"))
        linear = type(img).__name__ in ("RpfImage", "DlfImage")
        hashed = h[0x60] == 0 and not linear
        shift = 2
        key_file = None
        if h[0x61] == 0 and not linear:
            from . import retail, aes
            if pofs is None or not key_files:
                return DiscMap(outer, (), part, False, size, ENCRYPTED_HELP)
            try:
                tk, key_file = retail.unlock_partition(lambda o, n: img.read(o, n)[0], pofs, part, key_files)
            except aes.AesUnavailable as e:
                return DiscMap(outer, (), part, False, size, "the game partition is encrypted and %s" % e)
            if tk is None:
                return DiscMap(outer, (), part, False, size,
                               "the game partition is encrypted and none of the key files (%s) decrypts it"
                               % ", ".join(os.path.basename(p) for p in key_files))
            hashed = True
            read = retail.partition_reader(lambda o, n: img.read(o, n)[0], part, tk)

        def read_plain(o, n):
            if not hashed:
                return img.read(part + o, n)[0]
            out = bytearray()
            while n > 0:
                c, w = divmod(o, 0x7C00)
                k = min(n, 0x7C00 - w)
                out += img.read(part + c * 0x8000 + 0x400 + w, k)[0]
                o, n = o + k, n - k
            return bytes(out)
        if key_file is None:
            read = read_plain
    else:
        return DiscMap([], (), None, False, size, "not a Wii or GameCube disc")
    regs = inner if wii else outer
    try:
        ents, boot, dol, fst, fsz = read_fst(read, shift)
        regs.append((0, 0x440, "boot.bin", "system"))
        regs.append((0x440, 0x2440, "bi2.bin", "system"))
        ah = read(0x2440, 0x20)
        asz = 0x20 + struct.unpack(">I", ah[0x14:0x18])[0] + struct.unpack(">I", ah[0x18:0x1C])[0]
        regs.append((0x2440, 0x2440 + asz, "apploader", "system"))
        if dol:
            regs.append((dol, dol + _dol_size(read(dol, 0x100)), "main.dol", "system"))
        if fst:
            regs.append((fst, fst + fsz, "fst.bin", "system"))
        for parts, is_dir, off, n in ents:
            if not is_dir and n:
                regs.append((off, off + n, "/".join(parts), "file"))
    except Exception as e:
        return DiscMap(outer, inner, part if wii else None, wii and hashed, size,
                       "can't read the file system: %s" % e, key_file=key_file if wii else None)
    # overlapping entries (a file inside main.dol's range, say): keep the first by start
    def tidy(rs):
        rs.sort()
        out = []
        for r in rs:
            if out and r[0] < out[-1][1]:
                if r[3] == "file" and out[-1][3] == "system":
                    out[-1] = (out[-1][0], r[0], out[-1][2], out[-1][3])
                    if out[-1][1] <= out[-1][0]:
                        out.pop()
                else:
                    continue
            out.append(r)
        return out
    return DiscMap(tidy(outer), tidy(inner), part if wii else None, wii and hashed, size,
                   key_file=key_file if wii else None, files=sum(1 for e in ents if not e[1]))


class MapAxis:
    """The map's horizontal axis: the stretches of the disc that hold something, with the
    long empty ones in between drawn as narrow breaks (a dev disc keeps its system area at
    the start and its files near the end of a 4 GB disc, with nothing in between)."""
    BREAK = 0.015            # share of the width per break
    MIN_SEG = 0.03           # least share a stretch gets

    def __init__(self, size, segments=None):
        self.size = max(1, size)
        segs = segments or [(0, self.size)]
        nb = len(segs) - 1
        avail = 1.0 - nb * self.BREAK
        total = float(sum(e - s for s, e in segs)) or 1.0
        shares = [max(self.MIN_SEG, (e - s) / total) for s, e in segs]
        k = avail / sum(shares)
        self.segs, x = [], 0.0
        for (s, e), sh in zip(segs, shares):
            self.segs.append((s, e, x, x + sh * k))
            x += sh * k + self.BREAK

    @classmethod
    def from_map(cls, m, size):
        iv = [(r[0], r[1]) for r in m.outer]
        for r in m.inner:
            iv.append((m.part + cls._disc(m, r[0]), m.part + cls._disc(m, r[1])))
        iv = sorted((max(0, a), min(size, b)) for a, b in iv if b > a)
        if not iv:
            return cls(size)
        used = sum(b - a for a, b in iv)
        gap = max(4 << 20, used // 50)
        merged = [list(iv[0])]
        for a, b in iv[1:]:
            if a - merged[-1][1] <= gap:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        if merged[0][0] <= gap:
            merged[0][0] = 0
        return cls(size, [tuple(x) for x in merged])

    @staticmethod
    def _disc(m, lo):
        if not m.hashed:
            return lo
        c, w = divmod(lo, 0x7C00)
        return c * 0x8000 + 0x400 + w

    def frac(self, off):
        """Position (0..1) of a disc offset; offsets in a break sit in its middle."""
        for i, (s, e, x0, x1) in enumerate(self.segs):
            if off < s:
                return x0 - self.BREAK / 2 if i else x0
            if off < e:
                return x0 + (x1 - x0) * (off - s) / (e - s)
        return self.segs[-1][3]

    def spans(self, off, n):
        """[(x0, x1, bytes)] for the parts of off..off+n that are on the axis."""
        out, end = [], off + n
        for s, e, x0, x1 in self.segs:
            a, b = max(off, s), min(end, e)
            if a < b:
                out.append((x0 + (x1 - x0) * (a - s) / (e - s), x0 + (x1 - x0) * (b - s) / (e - s), b - a))
        return out

    def offset(self, f):
        """Disc offset at position f, or (gap start, gap end) for a break."""
        prev = None
        for s, e, x0, x1 in self.segs:
            if f < x0:
                return (prev, s) if prev is not None else s
            if f <= x1:
                return int(s + (e - s) * (f - x0) / max(1e-9, x1 - x0))
            prev = e
        return self.segs[-1][1]

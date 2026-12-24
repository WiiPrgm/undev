"""Retail Wii discs (.iso, .wbfs): read the game partition and rebuild it as a dev disc.

A retail disc's game partition is encrypted with a title key that only Nintendo's retail
common key unlocks, and its ticket and TMD are signed by the retail CA, so an NDEV can't
boot it. undev doesn't re-sign anything: it takes the game's files out of the partition
and lays them on the dev-signed system area from your Revolution SDK (rvl.bin), the same
way NdevMakeDlf builds any dev disc. The result is an ordinary .rpf, or a game folder
with a .dlf.

The common key is Nintendo's and undev doesn't include it. It's read from your own
files: keys.bin from a BootMii NAND backup, otp.bin, or a 16-byte common-key.bin (the
name Wiimms ISO Tools uses). A key is only used if it actually decrypts the disc. The same
goes for the dev (debug) common key that encrypted dev discs (an .rvm, say) use, read from
debug_common_key.bin (the 16-byte key, or an NDEV's keys.bin from a BootMii backup of its
NAND, renamed); undev uses it only to show those discs' file names (partition_reader below).

Partition data comes in 0x8000-byte clusters: 0x400 bytes of hashes, then 0x7C00 bytes
of data, AES-128-CBC encrypted with the title key and the IV at cluster offset 0x3D0.
"""
import os, struct

from . import aes
from .discbuild import (BuildError, BuildSettings, Extent, GameSource, RCF_SIZE, SKIP_NAMES,
                        WII_MAGIC, _dec, _safe_parts, dol_size, load_game_folder,
                        make_layout, read_fst, write_dlf, write_rpf)

CLUSTER, HASHES, DATA = 0x8000, 0x400, 0x7C00
SINGLE_LAYER, DUAL_LAYER = 0x118240000, 0x1FB4E0000
RETAIL_CA, DEV_CA = b"Root-CA00000001", b"Root-CA00000002"
KEY_NAMES = {"keys.bin": 0x114,            # BootMii NAND backup: the OTP starts at 0x100
             "otp.bin": 0x14,
             "common-key.bin": 0, "common_key.bin": 0, "ckey.bin": 0,
             "korean-key.bin": 0, "korean_key.bin": 0, "kkey.bin": 0,
             # the dev (debug) common key, under a name that can sit beside a Wii's keys.bin:
             # the 16-byte key, or an NDEV's keys.bin / otp.bin renamed (told apart by size)
             "debug_common_key.bin": None}
NO_KEY_HELP = ("undev reads the Wii common key from your own files and doesn't include it. Put keys.bin "
               "from a BootMii NAND backup (or a 16-byte common-key.bin) in undev's folder or the games "
               "folder, or point Settings (or --key) at it. Or extract the disc with Dolphin (right-click "
               "the game, Properties, Filesystem, right-click the disc, Extract Entire Disc) into the "
               "games folder, then build it like any game folder.")


class RetailError(Exception):
    pass


# =========================================================================== images
class RawImage:
    def __init__(self, path):
        self.path = path
        self.f = open(path, "rb")
        self.f.seek(0, 2)
        self.size = self.data_size = self.f.tell()

    def read(self, offset, length):
        out = b""
        if offset < self.data_size:
            self.f.seek(offset)
            out = self.f.read(min(length, self.data_size - offset))
        return out.ljust(length, b"\0"), offset + length <= self.size

    def describe(self):
        return ["raw image, %d bytes" % self.data_size]


def wbfs_parts(path):
    """game.wbfs plus game.wbf1, game.wbf2, ... (split for FAT32)."""
    parts, stem = [path], os.path.splitext(path)[0]
    for i in range(1, 10):
        p = "%s.wbf%d" % (stem, i)
        if not os.path.exists(p):
            break
        parts.append(p)
    return parts


class WbfsImage:
    """A .wbfs file (one game, as USB loaders and Wii Backup Manager write them). Layout from
    libwbfs: header ('WBFS', sector counts and sizes), the disc's info one hard-disk sector in
    (a copy of the disc header, then one big-endian u16 per WBFS sector: where that part of
    the disc is in the file, 0 = not stored)."""

    def __init__(self, path):
        self.path = path
        self.files = []
        pos = 0
        for p in wbfs_parts(path):
            size = os.path.getsize(p)
            self.files.append((pos, size, open(p, "rb")))
            pos += size
        self.file_size = pos
        head = self._raw(0, 13)
        magic, _n, hd_s, ws_s = struct.unpack(">4sIBB", head[:10])
        if magic != b"WBFS":
            raise RetailError("%s isn't a WBFS file" % os.path.basename(path))
        if not (9 <= hd_s <= 16 and hd_s < ws_s <= 30 and ws_s >= 15):
            raise RetailError("%s: unexpected WBFS sector sizes" % os.path.basename(path))
        if head[12] == 0:
            raise RetailError("%s holds no game" % os.path.basename(path))
        self.ws_s = ws_s
        n = (143432 * 2) >> (ws_s - 15)
        info = self._raw(1 << hd_s, 0x100 + 2 * n)
        self.header = info[:0x100]
        self.wlba = struct.unpack(">%dH" % n, info[0x100:])
        used = [i for i, v in enumerate(self.wlba) if v]
        top = (used[-1] + 1) << ws_s if used else 0
        self.size = self.data_size = SINGLE_LAYER if top <= SINGLE_LAYER else DUAL_LAYER

    def _raw(self, off, n):
        out = bytearray()
        for start, size, f in self.files:
            if n <= 0:
                break
            if off < start + size and off + n > start:
                a = max(off, start)
                take = min(off + n, start + size) - a
                if a > off + len(out):
                    out += bytes(a - off - len(out))
                f.seek(a - start)
                out += f.read(take)
        return bytes(out).ljust(n, b"\0")

    def read(self, offset, length):
        out = bytearray()
        pos, end = offset, offset + length
        mask = (1 << self.ws_s) - 1
        while pos < end:
            sec = pos >> self.ws_s
            n = min(end - pos, (1 << self.ws_s) - (pos & mask))
            iw = self.wlba[sec] if sec < len(self.wlba) else 0
            out += self._raw((iw << self.ws_s) + (pos & mask), n) if iw else bytes(n)
            pos += n
        return bytes(out), end <= self.size

    def describe(self):
        return ["WBFS image, %d bytes in %d file(s), %d KiB blocks"
                % (self.file_size, len(self.files), (1 << self.ws_s) // 1024)]


def open_disc(path):
    if os.path.splitext(path)[1].lower() == ".wbfs":
        return WbfsImage(path)
    return RawImage(path)


# =========================================================================== keys
def key_files(dirs, extra=None):
    """Candidate key files: `extra` (a path or a list of them) first, then the known names
    in each folder (and a keys/ subfolder)."""
    out, seen = [], set()
    cands = [p for p in ([extra] if isinstance(extra, str) else list(extra or ())) if p]
    for d in dirs:
        for sub in (d, os.path.join(d, "keys")):
            try:
                names = {n.lower(): n for n in os.listdir(sub)}
            except OSError:
                continue
            cands += [os.path.join(sub, names[k]) for k in KEY_NAMES if k in names]
    for p in cands:
        rp = os.path.normcase(os.path.realpath(p))
        if rp not in seen and os.path.isfile(p):
            seen.add(rp)
            out.append(p)
    return out


def keys_in(path):
    """The 16-byte keys a file can hold, by its name or size."""
    try:
        data = open(path, "rb").read(0x1000)
    except OSError:
        return []
    off = KEY_NAMES.get(os.path.basename(path).lower())
    if off is None:
        off = {16: 0, 0x80: 0x14, 0x400: 0x114}.get(len(data))
    if off is None and len(data) == 32:
        try:                                            # a hex string
            return [bytes.fromhex(data.decode("ascii").strip())]
        except ValueError:
            return []
    if off is None or len(data) < off + 16:
        return []
    k = data[off:off + 16]
    return [k] if any(k) else []


def unlock_partition(read, pofs, data_start, files):
    """(title key, key file) for an encrypted game partition whose ticket is at disc offset
    pofs and data at data_start (read(off, n) reads the disc): the first candidate key
    (retail, Korean or dev common key) that decrypts its boot.bin. (None, None) if none does."""
    tik = read(pofs, 0x2A4)
    enc, tid = tik[0x1BF:0x1CF], tik[0x1DC:0x1E4]
    raw = read(data_start, CLUSTER)
    for path in files:
        for k in keys_in(path):
            tk = aes.cbc_decrypt(k, tid + bytes(8), enc)
            boot = aes.cbc_decrypt(tk, raw[0x3D0:0x3E0], raw[HASHES:HASHES + 0x20])
            if struct.unpack(">I", boot[0x18:0x1C])[0] == WII_MAGIC:
                return tk, path
    return None, None


def partition_reader(read, data_start, title_key):
    """read_part(off, n) for an encrypted partition: decrypted data at its own offsets."""
    cache = {}

    def cluster(c):
        if c not in cache:
            if len(cache) > 64:
                cache.clear()
            raw = read(data_start + c * CLUSTER, CLUSTER)
            cache[c] = aes.cbc_decrypt(title_key, raw[0x3D0:0x3E0], raw[HASHES:CLUSTER])
        return cache[c]

    def read_part(off, n):
        out = bytearray()
        while n > 0:
            c, w = divmod(off, DATA)
            k = min(n, DATA - w)
            out += cluster(c)[w:w + k]
            off, n = off + k, n - k
        return bytes(out)
    return read_part


# =========================================================================== disc
class RetailDisc:
    """A Wii disc image's game partition: what it is, and (once unlocked) its files."""

    def __init__(self, path):
        self.path = path
        self.img = open_disc(path)
        h = self.read(0, 0x440)
        if struct.unpack(">I", h[0x18:0x1C])[0] != WII_MAGIC:
            raise RetailError("%s isn't a Wii disc" % os.path.basename(path))
        self.game_id = h[0:6].decode("latin-1", "replace").strip("\0")
        self.title = _dec(h[0x20:0x60].split(b"\0")[0])
        self.hashed, self.encrypted = h[0x60] == 0, h[0x61] == 0
        parts = []
        for g in range(4):
            cnt, tbl = struct.unpack(">II", self.read(0x40000 + 8 * g, 8))
            for i in range(min(cnt, 16)):
                po, pt = struct.unpack(">II", self.read((tbl << 2) + 8 * i, 8))
                parts.append((po << 2, pt))
        game = [p for p, t in parts if t == 0]
        if not game:
            raise RetailError("%s has no game partition" % os.path.basename(path))
        P = self.partition = game[0]
        tik = self.read(P, 0x2A4)
        tmd_size, tmd_off, _cs, _co, _h3, data_off, data_size = struct.unpack(">7I", self.read(P + 0x2A4, 0x1C))
        tmd = self.read(P + (tmd_off << 2), 0x1E4)
        issuer = tik[0x140:0x180].split(b"\0")[0]
        self.issuer = issuer.decode("latin-1", "replace")
        self.signed = "retail" if RETAIL_CA in issuer else "debug (dev)" if DEV_CA in issuer else "unknown"
        self.retail = self.signed == "retail"
        self.enc_title_key = tik[0x1BF:0x1CF]
        self.title_id = tik[0x1DC:0x1E4]
        self.key_index = tik[0x1F1]
        self.ios = struct.unpack(">Q", tmd[0x184:0x18C])[0] & 0xFFFFFFFF
        self.data_start, self.data_size = P + (data_off << 2), data_size << 2
        self.title_key = None
        self.key_file = None
        self._cache = (None, None, b"")

    def read(self, off, n):
        return self.img.read(off, n)[0]

    @property
    def korean(self):
        return self.key_index == 1

    def unlock(self, files):
        """Find the key that decrypts this disc among `files` (see key_files). Raises
        RetailError with what to do if none does."""
        if not self.encrypted:
            self.title_key = b""
            return None
        raw = self.read(self.data_start, CLUSTER)
        tried = 0
        for path in files:
            for k in keys_in(path):
                tried += 1
                tk = aes.cbc_decrypt(k, self.title_id + bytes(8), self.enc_title_key)
                boot = aes.cbc_decrypt(tk, raw[0x3D0:0x3E0], raw[HASHES:HASHES + 0x20])
                if struct.unpack(">I", boot[0x18:0x1C])[0] == WII_MAGIC:
                    self.title_key, self.key_file = tk, path
                    self._cache = (None, None, b"")
                    return path
        which = "the Korean common key (korean-key.bin)" if self.korean else "the Wii common key"
        if tried:
            raise RetailError("None of the key files (%s) decrypts this disc: it needs %s."
                              % (", ".join(os.path.basename(p) for p in files), which))
        raise RetailError("No key file found. " + NO_KEY_HELP)

    def part(self, off, n):
        """Decrypted bytes of the game partition's data (logical offsets)."""
        if self.title_key is None:
            raise RetailError("the disc isn't unlocked")
        if not self.encrypted:
            return self.read(self.data_start + off, n)
        out = bytearray()
        while n > 0:
            c, w = divmod(off, DATA)
            c0, cnt, buf = self._cache
            if c0 is None or not (c0 <= c < c0 + cnt):
                last = (off + n - 1) // DATA
                cnt = max(1, min(last - c + 1, 128))
                raw = self.read(self.data_start + c * CLUSTER, cnt * CLUSTER)
                buf = b"".join(aes.cbc_decrypt(self.title_key, raw[i + 0x3D0:i + 0x3E0], raw[i + HASHES:i + CLUSTER])
                               for i in range(0, cnt * CLUSTER, CLUSTER))
                c0 = c
                self._cache = (c0, cnt, buf)
            start = (c - c0) * DATA + w
            take = min(n, len(buf) - start)
            out += buf[start:start + take]
            off += take
            n -= take
        return bytes(out)

    # ----------------------------------------------------------------- contents
    def contents(self):
        """(boot, bi2, apploader, dol, entries) with entries in undev's FST order
        [(parts, is_dir, size, Extent or None)]."""
        ents, boot, dol_off, _fst_off, _fst_sz = read_fst(self.part)
        bi2 = self.part(0x440, 0x2000)
        ah = self.part(0x2440, 0x20)
        app = self.part(0x2440, 0x20 + sum(struct.unpack(">II", ah[0x14:0x1C])))
        dhead = self.part(dol_off, 0x100)
        dol = self.part(dol_off, dol_size(dhead + bytes(0x100)))
        tree = {}
        for parts, is_dir, off, size in ents:
            _safe_parts(parts)
            tree.setdefault(tuple(parts[:-1]), []).append((parts[-1], is_dir, size, off))
        out = []

        def walk(prefix):
            for name, is_dir, size, off in sorted(tree.get(prefix, []), key=lambda e: e[0].upper()):
                if name.lower() in SKIP_NAMES:
                    continue
                parts = list(prefix) + [name]
                if is_dir:
                    out.append((parts, True, 0, None))
                    walk(tuple(parts))
                else:
                    out.append((parts, False, size, Extent(self.part, off, size, "/".join(parts))))
        walk(())
        return boot, bi2, app, dol, out

    def summary(self):
        """Facts for the prompt (needs unlock() first for the file count and size)."""
        s = {"game_id": self.game_id, "title": self.title, "ios": self.ios, "signed": self.signed,
             "korean": self.korean, "key_file": self.key_file}
        if self.title_key is not None:
            _b, _bi, app, dol, ents = self.contents()
            files = [e for e in ents if not e[1]]
            s["files"] = len(files)
            s["bytes"] = sum(e[2] for e in files) + len(app) + len(dol) + 0x2440 + RCF_SIZE
        return s


# =========================================================================== converting
def game_source(disc, system_area):
    boot, bi2, app, dol, ents = disc.contents()
    return GameSource(dvdroot=None, boot=boot, bi2=bi2, apploader=app, dol=dol,
                      system_area=system_area, origin=disc.path, entries=ents)


def layout(src):
    """Nintendo's layout, single layer if the game fits, else dual layer."""
    st = BuildSettings(keep_boot_id=True)
    try:
        return make_layout(src, st)
    except BuildError as e:
        if "don't fit" not in str(e):
            raise
    st.user_end = 0x1DC000000
    lay = make_layout(src, st)
    lay.warnings.append("dual-layer disc")
    return lay


def to_rpf(disc, out_path, system_area, progress=None, cancel=None):
    """Write the game as one .rpf (straight from the disc image, nothing extracted)."""
    lay = layout(game_source(disc, system_area))
    write_rpf(lay, out_path, progress=progress, cancel=cancel)
    return lay


def to_folder(disc, out_dir, system_area, name=None, progress=None, cancel=None):
    """Extract the game into out_dir (sys/, files/, disc/rvl.bin = the SDK system area) and
    write <name>.dlf there. Returns (layout, dlf path)."""
    boot, bi2, app, dol, ents = disc.contents()
    for d in ("sys", "files", "disc"):
        os.makedirs(os.path.join(out_dir, d), exist_ok=True)
    fst_off, fst_sz = (x << 2 for x in struct.unpack(">II", boot[0x424:0x42C]))
    for rel, data in (("sys/boot.bin", boot), ("sys/bi2.bin", bi2), ("sys/apploader.img", app),
                      ("sys/main.dol", dol), ("sys/fst.bin", disc.part(fst_off, fst_sz)),
                      ("disc/rvl.bin", system_area)):
        with open(os.path.join(out_dir, *rel.split("/")), "wb") as f:
            f.write(data)
    total = sum(e[2] for e in ents if not e[1]) or 1
    done = 0
    for parts, is_dir, size, ext in ents:
        target = os.path.join(out_dir, "files", *parts)
        if is_dir:
            os.makedirs(target, exist_ok=True)
            continue
        with open(target, "wb") as f:
            for chunk in ext.chunks():
                if cancel and cancel():
                    raise BuildError("cancelled")
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    lay = layout(load_game_folder(out_dir))
    name = name or os.path.basename(os.path.normpath(out_dir))
    dlf = os.path.join(out_dir, name + ".dlf")
    write_dlf(lay, dlf)
    return lay, dlf


def pick_system_area(game_ios, areas):
    """areas: [(path, label, ios)] newest first. The one whose IOS matches the game's, else
    the first. Returns (path, label, ios) or None."""
    if not areas:
        return None
    for a in areas:
        if a[2] == game_ios:
            return a
    return areas[0]


def free_space(folder):
    import shutil
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return None


def default_outputs(path):
    """(rpf path, folder for the .dlf) next to the disc image; the folder name is unused."""
    stem = os.path.splitext(path)[0]
    folder, i = stem, 2
    while os.path.exists(folder) and os.listdir(folder):
        folder = "%s %d" % (stem, i)
        i += 1
    return stem + ".rpf", folder

"""Write RVT-R master images (.rvm, and .gcm for GameCube) the way the SDK's makervm does.

Worked out from makervm.dll (SDK 3.2) and checked against it running in Unicorn
(test_rvm_master.py). A master is a 0x8000-byte header followed by every 32 KiB block of
the disc, from offset 0 to the end of the disc:

- the .rcf (disc header + system area), the .dsf and each file at its place;
- after a file (and the .dsf), zeros up to the next 4-byte boundary and 0x1C more;
- everything else is filler: each 32 KiB block of it comes from a lagged Fibonacci generator
  (521 words, lag 32) seeded from the first four bytes of the game ID, the disc number and
  the block's number, which is how Nintendo's masters fill unused space;
- the disc is 0x118240000 bytes (single layer) unless the files go past that (then
  0x1FB4E0000, dual layer); a GameCube master is 0x57058000 bytes.

Header (big-endian, all zeros otherwise): 0x000 FF FF 00 00; 0x82E the CRC-16 (XMODEM) of
the header itself, taken while 0x82E, 0x832 and 0x846 are still zero; 0x832 the CRC-16 of
the whole disc; 0x844 the number of discs in the set (the disc header's byte 0x45F, at least
1); 0x846 1 for a password-protected master (see rvmcrypt).
"""
import binascii
import os
import struct

BLOCK = 0x8000
HEADER = 0x8000
SL_SIZE = 0x118240000
DL_SIZE = 0x1FB4E0000
GC_SIZE = 0x57058000
TAIL_ZEROS = 0x1C
_K, _J = 521, 32
_M32 = 0xFFFFFFFF

try:                                    # optional: makes filler about 50 times faster
    import numpy as _np
except ImportError:                     # pragma: no cover
    _np = None


class MasterError(Exception):
    pass


def seed(disc_header, block):
    """The filler generator's seed for one 32 KiB block (makervm.dll 0x10004C70)."""
    b0, b1, b2, b3 = disc_header[0:4]
    s = ((((b2 << 8) | b1) << 16) | ((b3 + b2) << 8) | (b0 + b1)) ^ disc_header[6]
    s = (s * 0x260BCD5) & _M32
    return s ^ (((block * 0x1FFF) & _M32) * 0x2E90EDD & _M32)


def _init_words(s):
    buf = [0] * _K
    x = s
    for i in range(17):
        w = 0
        for _ in range(32):
            x = (x * 0x5D588B65 + 1) & _M32
            w = (w >> 1) | (x & 0x80000000)
        buf[i] = w
    buf[16] ^= (buf[0] >> 9) ^ ((buf[16] << 23) & _M32)
    for i in range(17, _K):
        buf[i] = ((buf[i - 17] << 23) & _M32) ^ (buf[i - 16] >> 9) ^ buf[i - 1]
    return buf


def _forward(buf):
    for i in range(_J):
        buf[i] ^= buf[i + _K - _J]
    for i in range(_J, _K):
        buf[i] ^= buf[i - _J]


def _pack(words):
    # makervm writes each word as w>>24, w>>18, w>>8, w (the second byte is shifted by 18)
    return b"".join(struct.pack(">I", (w & 0xFF00FFFF) | ((w >> 2) & 0x00FF0000)) for w in words)


def filler_block_py(disc_header, block):
    """One 32 KiB block of filler, in plain Python."""
    buf = _init_words(seed(disc_header, block))
    for _ in range(3):
        _forward(buf)
    out = []
    while len(out) < BLOCK // 4:
        _forward(buf)
        out.extend(buf)
    return _pack(out[:BLOCK // 4])


def filler_blocks(disc_header, first, count):
    """count consecutive 32 KiB blocks of filler, starting at block number `first`."""
    if _np is None or count < 4:
        return b"".join(filler_block_py(disc_header, first + i) for i in range(count))
    np = _np
    n = count
    x = np.array([seed(disc_header, first + i) for i in range(n)], dtype=np.uint32)
    buf = np.zeros((_K, n), dtype=np.uint32)
    mul, top = np.uint32(0x5D588B65), np.uint32(0x80000000)
    one = np.uint32(1)
    for i in range(17):
        w = np.zeros(n, dtype=np.uint32)
        for _ in range(32):
            x = x * mul + one
            w = (w >> one) | (x & top)
        buf[i] = w
    buf[16] ^= (buf[0] >> np.uint32(9)) ^ (buf[16] << np.uint32(23))
    s9, s23 = np.uint32(9), np.uint32(23)
    for i in range(17, _K):
        buf[i] = (buf[i - 17] << s23) ^ (buf[i - 16] >> s9) ^ buf[i - 1]

    def forward():
        buf[0:_J] ^= buf[_K - _J:_K]
        for c in range(_J, _K, _J):
            e = min(c + _J, _K)
            buf[c:e] ^= buf[c - _J:e - _J]
    for _ in range(3):
        forward()
    words = BLOCK // 4
    rounds = -(-words // _K)
    out = np.empty((rounds * _K, n), dtype=np.uint32)
    for r in range(rounds):
        forward()
        out[r * _K:(r + 1) * _K] = buf
    w = out[:words].T
    w = (w & np.uint32(0xFF00FFFF)) | ((w >> np.uint32(2)) & np.uint32(0x00FF0000))
    return w.astype(">u4").tobytes()


class Piece:
    """Something placed on the disc: bytes, or a file (or part of one) on disk. zeros=False
    leaves out the zeros makervm puts after a file (for a disc that already has them)."""

    def __init__(self, start, size, data=None, path=None, offset=0, zeros=True):
        self.start, self.size, self.data, self.path, self.offset = start, size, data, path, offset
        self.zeros = zeros

    def read(self, off, n):
        if self.data is not None:
            return bytes(self.data[off:off + n])
        with open(self.path, "rb") as f:
            f.seek(self.offset + off)
            return f.read(n)


def plan(pieces, disc_size):
    """[(start, end, kind, piece)] covering the disc: 'data', 'zero' and 'fill' runs."""
    pieces = sorted(pieces, key=lambda p: p.start)
    runs = []
    pos = 0
    for i, p in enumerate(pieces):
        if p.start < pos:
            raise MasterError("pieces overlap at 0x%X" % p.start)
        if p.start > pos:
            runs.append((pos, p.start, "fill", None))
        nxt = pieces[i + 1].start if i + 1 < len(pieces) else disc_size
        if p.start + p.size > nxt:
            raise MasterError("a file at 0x%X runs into the next one" % p.start)
        if p.size:
            runs.append((p.start, p.start + p.size, "data", p))
        end = p.start + p.size
        z = min(nxt, end + (-end % 4) + TAIL_ZEROS) if p.zeros else end
        if z > end:
            runs.append((end, z, "zero", None))
        if nxt > z:
            runs.append((z, nxt, "fill", None))
        pos = nxt
    if pos < disc_size:
        runs.append((pos, disc_size, "fill", None))
    return runs


def disc_size_for(end, gamecube=False, size=None):
    """makervm's disc size: single layer unless the disc's end (the .dlf's end line, after
    the .rcf) is past it. `size` overrides it."""
    if size:
        return size
    if gamecube:
        return GC_SIZE
    return SL_SIZE if end <= SL_SIZE else DL_SIZE


def trimmed_size(pieces):
    """makervm -q: the disc up to the 32 KiB boundary after the last file."""
    end = max((p.start + p.size for p in pieces), default=0)
    return -(-end // BLOCK) * BLOCK


def header_block(crc_disc, discs=1, protected=False):
    h = bytearray(HEADER)
    h[0:4] = b"\xFF\xFF\x00\x00"
    h[0x844] = max(1, min(discs, 255))
    struct.pack_into(">H", h, 0x82E, binascii.crc_hqx(bytes(h), 0))
    struct.pack_into(">H", h, 0x832, crc_disc)
    h[0x846] = 1 if protected else 0
    return bytes(h)


def blocks(runs, disc_header, length, chunk=512):
    """Yield the disc's first `length` bytes in order, `chunk` blocks at a time."""
    nblocks = -(-length // BLOCK)
    i = 0
    r = 0
    while i < nblocks:
        n = min(chunk, nblocks - i)
        lo, hi = i * BLOCK, (i + n) * BLOCK
        out = bytearray(hi - lo)
        fill_needed = []
        while r < len(runs) and runs[r][1] <= lo:
            r += 1
        k = r
        while k < len(runs) and runs[k][0] < hi:
            s, e, kind, p = runs[k]
            a, b = max(s, lo), min(e, hi)
            if kind == "data":
                d = p.read(a - p.start, b - a)
                if len(d) != b - a:
                    raise MasterError("%s is shorter than expected" % (p.path or "data"))
                out[a - lo:b - lo] = d
            elif kind == "fill":
                fill_needed.append((a, b))
            k += 1
        if fill_needed:
            bl = sorted({x // BLOCK for a, b in fill_needed for x in range(a - a % BLOCK, b, BLOCK)})
            # generate runs of consecutive blocks together
            gen = {}
            j = 0
            while j < len(bl):
                m = j
                while m + 1 < len(bl) and bl[m + 1] == bl[m] + 1:
                    m += 1
                data = filler_blocks(disc_header, bl[j], m - j + 1)
                for q in range(m - j + 1):
                    gen[bl[j] + q] = data[q * BLOCK:(q + 1) * BLOCK]
                j = m + 1
            for a, b in fill_needed:
                x = a
                while x < b:
                    blk = x // BLOCK
                    y = min(b, (blk + 1) * BLOCK)
                    out[x - lo:y - lo] = gen[blk][x % BLOCK:y - blk * BLOCK]
                    x = y
        yield bytes(out)
        i += n


def pieces_from_layout(layout):
    """(pieces, end) for a discbuild Layout: .rcf, .dsf and files at their partition
    offsets, which count from the end of the .rcf."""
    rcf = len(layout.rcf)
    ps = [Piece(0, rcf, data=layout.rcf), Piece(rcf, len(layout.dsf), data=layout.dsf)]
    for off, size, path in layout.files:
        if hasattr(path, "chunks"):
            ps.append(_ExtentPiece(rcf + off, size, path))
        else:
            ps.append(Piece(rcf + off, size, path=path))
    return ps, rcf + layout.end


class ReaderPiece(Piece):
    """Bytes that come from a function read(offset, length) (an opened disc image)."""

    def __init__(self, start, size, reader, zeros=True):
        super().__init__(start, size, zeros=zeros)
        self.reader = reader

    def read(self, off, n):
        return self.reader(off, n)


class _ExtentPiece(Piece):
    """A file inside another image (a discbuild Extent)."""

    def __init__(self, start, size, extent):
        super().__init__(start, size)
        self.extent = extent
        self._cache = None

    def read(self, off, n):
        if self._cache is None:
            self._cache = b"".join(self.extent.chunks())
        return self._cache[off:off + n]


def pieces_from_rpf(path):
    """(pieces, end, disc header) straight from an .rpf's table (nothing is copied)."""
    with open(path, "rb") as f:
        hdr = f.read(0x20)
        magic, _, tab, _, _, n, base, _ = struct.unpack("<8I", hdr)
        if magic != 0xE0F92B6A:
            raise MasterError("%s isn't an .rpf" % os.path.basename(path))
        f.seek(tab)
        ents = [struct.unpack("<3Q", f.read(24)) for _ in range(n)]
        f.seek(base)
        disc_header = f.read(0x460)
    rcf_len, dsf_len = ents[0][1], ents[0][2]
    ps = [Piece(0, rcf_len, path=path, offset=base), Piece(rcf_len, dsf_len, path=path, offset=base + rcf_len)]
    for poff, doff, size in ents[1:-1]:
        ps.append(Piece(rcf_len + poff, size, path=path, offset=base + doff))
    return ps, rcf_len + ents[-1][0], disc_header


def pieces_from_dlf(path):
    """(pieces, end, disc header, gamecube) for a .dlf: a Wii v2.00 one (offsets count from
    the end of its .rcf) or a GameCube v1.00 one (disc offsets). Empty files are kept: makervm
    puts zeros where they are."""
    from .discbuild import parse_dlf
    ver, rcf, items, end = parse_dlf(path)
    ps = []
    base = 0
    if rcf:
        base = os.path.getsize(rcf)
        ps.append(Piece(0, base, path=rcf))
    for off, p in items:
        ps.append(Piece(base + off, os.path.getsize(p), path=p))
    if not ps:
        raise MasterError("the .dlf lists no files")
    first = min(ps, key=lambda x: x.start)
    if end is None:
        end = max(x.start + x.size for x in ps)
    else:
        end += base
    return ps, end, first.read(0, 0x460).ljust(0x460, b"\0"), not rcf


def write_master(pieces, out_path, disc_header, end=None, password=None, gamecube=False, size=None,
                 trim=False, discs=None, table_dirs=(), progress=None, cancel=None):
    """Write a master the way makervm does. disc_header: the disc's first 0x460 bytes (ID,
    disc number, and byte 0x45F, the number of discs). end: where the disc's contents end
    (the .dlf's end line), which picks single or dual layer. password: makervm -e's.
    trim: stop after the last file, like makervm -q."""
    from . import rvmcrypt
    if end is None:
        end = max((p.start + p.size for p in pieces), default=0)
    dsize = disc_size_for(end, gamecube, size)
    if dsize % BLOCK:
        raise MasterError("the disc size must be a multiple of 32 KiB")
    length = min(dsize, trimmed_size(pieces)) if trim else dsize
    runs = plan(pieces, dsize)
    if discs is None:
        discs = disc_header[0x45F] if len(disc_header) > 0x45F and disc_header[0x45F] else 1
    pw = table = None
    if password is not None:
        pw = password.encode("cp932") if isinstance(password, str) else bytes(password)
        table = rvmcrypt.find_table(list(table_dirs))
        if not table:
            raise MasterError("a password needs makervm.dll from your Revolution SDK (for its table)")
    tmp = out_path + ".part"
    crc = 0
    done = 0
    try:
        with open(tmp, "wb") as f:
            f.write(b"\0" * HEADER)
            for chunk in blocks(runs, disc_header, length):
                if cancel and cancel():
                    raise MasterError("cancelled")
                crc = binascii.crc_hqx(chunk, crc)
                if pw is not None and done < rvmcrypt.SIZE:
                    n = min(len(chunk), rvmcrypt.SIZE - done)
                    chunk = rvmcrypt.encrypt(chunk[:n], pw, table, start=done) + chunk[n:]
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, length)
            f.seek(0)
            f.write(header_block(crc, discs, pw is not None))
        os.replace(tmp, out_path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return HEADER + length


def check_header(h):
    """None if `h` (a master's first 0x8000 bytes) has a valid header checksum, else why not."""
    if len(h) < HEADER or h[0:4] != b"\xFF\xFF\x00\x00":
        return "it doesn't start like a master (FF FF 00 00)"
    t = bytearray(h[:HEADER])
    want = struct.unpack_from(">H", t, 0x82E)[0]
    t[0x82E:0x830] = t[0x832:0x834] = b"\0\0"
    t[0x846] = 0
    if binascii.crc_hqx(bytes(t), 0) != want:
        return "its header checksum doesn't match"
    return None


def disc_crc(h):
    """The CRC-16 of the disc that a master's header records."""
    return struct.unpack_from(">H", h, 0x832)[0]

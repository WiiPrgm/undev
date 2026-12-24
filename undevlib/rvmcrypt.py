"""Password-protected master images: .rvm (and .gcm) files made with `makervm -e <password>`.

What makervm does (reverse-engineered from the SDK's makervm.dll, and checked by running
makervm.dll's own decoder on files this module encrypts; see test_rvm_password.py):

* The 0x8000-byte master header gets byte 0x846 set to 1.
* The first 0x20000 bytes of the disc (the disc header and what follows it) are scrambled
  in 256-byte units. Unit n (disc offset n * 0x100) is permuted and XORed with a table and
  a keystream made from the password's bytes; the rest of the disc is left as it is.

The 256-byte table is part of Nintendo's makervm.dll, so undev doesn't include it: it reads
it from makervm.dll in your Revolution SDK (X86/bin), checks it against TABLE_SHA256, and
uses it only to undo the scrambling. A password is right when the disc header it gives
has a Wii or GameCube disc magic.

The password isn't needed, though (open() below): it only makes a 256-byte XOR pad that is
the same for every unit, so one unit whose contents are known gives the pad. The scrambled
area nearly always has a unit of zero padding (on a Wii disc, all of it after the 0x440-byte
disc header is zeros), so undev tries each unit as zeros and keeps the pad that turns the
first unit into a disc header. Without makervm.dll, a Wii disc header can be rebuilt from
the game partition's boot.bin instead (the partition isn't scrambled), see undev.py.
"""
import glob, hashlib, os

FLAG = 0x846                  # in the master header: 1 = password-protected
SIZE = 0x20000                # disc bytes that are scrambled
UNIT = 0x100
TABLE_SHA256 = "d88cbaf7ebfcf17acc32221132e116429a2bfbc0885144d3bea6af0a374bfeff"
WII_MAGIC, GC_MAGIC = b"\x5d\x1c\x9e\xa3", b"\xc2\x33\x9f\x3d"

_table = None                 # set by find_table() or set_table(); False: act as if there's none


class RvmLocked(Exception):
    """A password-protected master that can't be opened yet. reason: 'password' (none
    given), 'wrong' (the password doesn't fit) or 'table' (makervm.dll not found)."""

    def __init__(self, msg, reason):
        super().__init__(msg)
        self.reason = reason


def is_protected(master_header):
    return len(master_header) > FLAG and master_header[FLAG] != 0


def table_from_dll(path):
    """makervm.dll's table, or None if the file doesn't hold it."""
    try:
        data = open(path, "rb").read()
    except OSError:
        return None
    for step in (16, 1):                          # aligned first: it's found at once
        for o in range(0, len(data) - 255, step):
            w = data[o:o + 256]
            if len(set(w)) == 256 and hashlib.sha256(w).hexdigest() == TABLE_SHA256:
                return w
    return None


def find_table(dirs, extra=None):
    """The table from makervm.dll in a Revolution SDK near `dirs` (or the file `extra`)."""
    global _table
    if _table is False:
        return None
    if _table is not None:
        return _table
    from .ndevinfo import find_sdks
    cands = [extra] if extra else []
    for root in find_sdks([d for d in dirs if d]):
        cands.append(os.path.join(root, "X86", "bin", "makervm.dll"))
    for d in dirs:
        if d:
            cands += glob.glob(os.path.join(d, "makervm.dll"))
    for p in cands:
        if p and os.path.isfile(p):
            t = table_from_dll(p)
            if t:
                _table = t
                return t
    return None


def set_table(t):
    """Use table t (tests use a made-up one); None goes back to looking for makervm.dll;
    False acts as if makervm.dll can't be found."""
    global _table
    _table = t


def _keystream(password, table):
    """The XOR each position j of a unit gets: the same for every unit."""
    ks, acc = bytearray(UNIT), 0
    for j in range(UNIT):
        v = 0
        for c in password:
            acc = (acc + c) & 0xFF
            v ^= table[acc] ^ acc
        ks[j] = v
    return ks


def decrypt(data, password, table, start=0):
    """Undo makervm's scrambling of `data`, the disc bytes from offset `start` (both whole
    256-byte units). password: bytes."""
    return decrypt_pad(data, _keystream(password, table), table, start)


def decrypt_pad(data, ks, table, start=0):
    """decrypt() with the 256-byte pad itself instead of the password that makes it."""
    out = bytearray(len(data))
    for base in range(0, len(data) - len(data) % UNIT, UNIT):
        idx = (start + base) // UNIT
        for j in range(UNIT):
            p = (idx + j) & 0xFF
            k = table[p]
            out[base + k] = data[base + p] ^ k ^ p ^ ks[j]
    return bytes(out)


def encrypt(data, password, table, start=0):
    """What makervm -e does to the disc bytes from `start` (the inverse of decrypt)."""
    ks = _keystream(password, table)
    out = bytearray(len(data))
    for base in range(0, len(data) - len(data) % UNIT, UNIT):
        idx = (start + base) // UNIT
        for j in range(UNIT):
            p = (idx + j) & 0xFF
            k = table[p]
            out[base + p] = data[base + k] ^ p ^ k ^ ks[j]
    return bytes(out)


def _is_header(h):
    return h[0x18:0x1C] == WII_MAGIC or h[0x1C:0x20] == GC_MAGIC


def recover_pad(scrambled, table):
    """The pad, found without the password: assume a unit is all zeros, work out the pad that
    makes it so, and keep it if it turns the first unit into a disc header. None if no unit
    gives one."""
    head, tried = scrambled[:UNIT], set()
    for u in range(len(scrambled) // UNIT - 1, 0, -1):          # the padding is at the end
        unit = scrambled[u * UNIT:(u + 1) * UNIT]
        ks = bytes(unit[(u + j) & 0xFF] ^ table[(u + j) & 0xFF] ^ ((u + j) & 0xFF) for j in range(UNIT))
        if ks in tried:
            continue
        tried.add(ks)
        if _is_header(decrypt_pad(head, ks, table)):
            return ks
    return None


def _encodings(password):
    if isinstance(password, bytes):
        return [password]
    out = []
    for enc in ("utf-8", "cp932", "latin-1"):     # makervm took it from a (Japanese) Windows console
        try:
            b = password.encode(enc)
        except UnicodeEncodeError:
            continue
        if b not in out:
            out.append(b)
    return out


def unlock(scrambled, password, table):
    """The first SIZE disc bytes in the clear, or None if the password doesn't fit."""
    head = scrambled[:UNIT]
    for pw in _encodings(password):
        if _is_header(decrypt(head, pw, table)):
            return decrypt(scrambled, pw, table)
    return None


def unlock_without_password(scrambled, table):
    """The first SIZE disc bytes in the clear using recover_pad, or None."""
    ks = recover_pad(scrambled, table)
    return decrypt_pad(scrambled, ks, table) if ks is not None else None

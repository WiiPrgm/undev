"""Minimal reader for InstallShield 5/6 cabinets (data1.hdr + data1.cab, data2.cab, ...).

Nintendo's NDEV installer (ND-Installer-*/data1.cab) is one; undev reads it to show the
NDEV software's tool versions and default settings without installing anything.
Only what that needs is implemented: list files, read a file (zlib chunks, split
across volumes).  Based on the format as documented by the unshield project.
"""
import hashlib, os, struct, zlib

SIG = 0x28635349                     # "ISc("
FILE_SPLIT, FILE_OBFUSCATED, FILE_COMPRESSED, FILE_INVALID = 1, 2, 4, 8


class CabError(Exception):
    pass


class Cabinet:
    def __init__(self, path):
        """path: data1.hdr or data1.cab (the other volumes are found next to it)."""
        base, ext = os.path.splitext(path)
        self.dir = os.path.dirname(path)
        stem = os.path.basename(base)
        while stem and stem[-1].isdigit():
            stem = stem[:-1]
        self.stem = stem
        hdr = os.path.join(self.dir, stem + "1.hdr")
        self.hdr = open(hdr if os.path.exists(hdr) else path, "rb").read()
        sig, ver, _vol, cdo, _cds = struct.unpack_from("<5I", self.hdr, 0)
        if sig != SIG:
            raise CabError("not an InstallShield cabinet header")
        self.major = 6 if (ver >> 24) == 1 else ((ver >> 12) & 0xF)
        if self.major < 5:
            raise CabError("InstallShield version %d cabinets are not supported" % self.major)
        p = cdo + 0xC
        self.ft_off = struct.unpack_from("<I", self.hdr, p)[0]
        self.dir_count = struct.unpack_from("<I", self.hdr, p + 0x10)[0]
        self.file_count = struct.unpack_from("<I", self.hdr, p + 0x1C)[0]
        self.ft_off2 = struct.unpack_from("<I", self.hdr, p + 0x20)[0]
        self.cdo = cdo
        ft = cdo + self.ft_off
        self.dirs = [self._cstr(ft + struct.unpack_from("<I", self.hdr, ft + 4 * i)[0])
                     for i in range(self.dir_count)]
        self.files = []
        for i in range(self.file_count):
            q = ft + self.ft_off2 + i * 0x57
            flags = struct.unpack_from("<H", self.hdr, q)[0]
            exp, comp, off = struct.unpack_from("<3Q", self.hdr, q + 2)
            md5 = self.hdr[q + 0x1A:q + 0x2A]
            name_off, dir_idx = struct.unpack_from("<IH", self.hdr, q + 0x3A)
            vol = struct.unpack_from("<H", self.hdr, q + 0x55)[0]
            if flags & FILE_INVALID or name_off == 0 or (off == 0 and not flags & FILE_COMPRESSED):
                continue                    # not stored in the cabinet (loose setup files)
            name = self._cstr(ft + name_off)
            d = self.dirs[dir_idx] if dir_idx < len(self.dirs) else ""
            self.files.append({"index": i, "name": name, "dir": d, "flags": flags, "size": exp,
                               "csize": comp, "offset": off, "md5": md5, "volume": vol})

    def _cstr(self, p):
        e = self.hdr.index(b"\0", p)
        return self.hdr[p:e].decode("latin-1")

    def find(self, name, dirpart=None):
        n = name.lower()
        for f in self.files:
            if f["name"].lower() == n and (dirpart is None or dirpart.lower() in f["dir"].lower()):
                return f
        return None

    def _volume(self, n):
        path = os.path.join(self.dir, "%s%d.cab" % (self.stem, n))
        if not os.path.exists(path):
            raise CabError("missing cabinet volume %s" % os.path.basename(path))
        fh = open(path, "rb")
        h = fh.read(0x54)
        data_off = struct.unpack_from("<I", h, 0x14)[0]
        first_idx, last_idx = struct.unpack_from("<II", h, 0x1C)
        first_off, first_exp, first_comp = struct.unpack_from("<QQQ", h, 0x24)
        last_off, last_exp, last_comp = struct.unpack_from("<QQQ", h, 0x3C)
        return fh, {"data_off": data_off, "first": first_idx, "last": last_idx,
                    "first_off": first_off, "first_comp": first_comp,
                    "last_off": last_off, "last_comp": last_comp}

    def read(self, f, verify=True):
        """Return the contents of file f (an entry of self.files)."""
        vol = f["volume"]
        fh, vh = self._volume(vol)
        need = f["csize"] if f["flags"] & FILE_COMPRESSED else f["size"]
        if f["index"] == vh["last"] and vh["last_off"]:
            pos, avail = vh["last_off"], vh["last_comp"]
        else:
            pos, avail = f["offset"], need
        raw = bytearray()
        while True:
            fh.seek(pos)
            take = min(avail, need - len(raw))
            raw += fh.read(take)
            fh.close()
            if len(raw) >= need:
                break
            vol += 1                                   # continues in the next volume
            fh, vh = self._volume(vol)
            pos, avail = vh["first_off"], vh["first_comp"]
        if f["flags"] & FILE_OBFUSCATED:
            raise CabError("obfuscated cabinet files are not supported")
        if f["flags"] & FILE_COMPRESSED:
            out, p = bytearray(), 0
            while p < len(raw) and len(out) < f["size"]:
                n = struct.unpack_from("<H", raw, p)[0]
                out += zlib.decompressobj(-15).decompress(bytes(raw[p + 2:p + 2 + n]))
                p += 2 + n
            data = bytes(out[:f["size"]])
        else:
            data = bytes(raw[:f["size"]])
        if verify and any(f["md5"]) and hashlib.md5(data).digest() != f["md5"]:
            raise CabError("MD5 mismatch for %s" % f["name"])
        return data

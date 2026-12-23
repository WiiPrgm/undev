"""Read version information from Windows PE files (.exe/.dll/.sys) without Windows."""
import struct

_KEYS = ("FileDescription", "FileVersion", "ProductName", "ProductVersion", "CompanyName",
         "LegalCopyright", "OriginalFilename", "InternalName")


def pe_version(data):
    """Return {'file_version': 'a.b.c.d', 'product_version': ..., 'FileDescription': ...}
    or {} if the file has no version resource.  `data` is the file's bytes."""
    out = {}
    i = data.find(b"\xbd\x04\xef\xfe")              # VS_FIXEDFILEINFO signature
    if i >= 0 and i + 24 <= len(data):
        fms, fls, pms, pls = struct.unpack_from("<4I", data, i + 8)
        out["file_version"] = "%d.%d.%d.%d" % (fms >> 16, fms & 0xFFFF, fls >> 16, fls & 0xFFFF)
        out["product_version"] = "%d.%d.%d.%d" % (pms >> 16, pms & 0xFFFF, pls >> 16, pls & 0xFFFF)
    for key in _KEYS:
        k = key.encode("utf-16-le") + b"\0\0"
        j = data.find(k, max(0, i - 0x100) if i >= 0 else 0)
        if j < 0:
            continue
        j += len(k)
        j = (j + 3) & ~3                              # values are 32-bit aligned
        e = j
        while e + 1 < len(data) and data[e:e + 2] != b"\0\0":
            e += 2
        try:
            v = data[j:e].decode("utf-16-le").strip()
        except UnicodeDecodeError:
            continue
        if v and v.isprintable():
            out[key] = v
    return out


def pe_version_file(path):
    try:
        with open(path, "rb") as f:
            return pe_version(f.read())
    except OSError:
        return {}

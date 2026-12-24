"""The game library: every disc undev can serve under one folder.

Lists .rpf (packed), .dlf (disc layout, usually inside an unpacked game folder), .rvm
(RVT-R master), Wii .iso / .wbfs images (usually retail discs, which undev offers to
convert) and GameCube .iso / .gcm images, looking through subfolders. Folders that can't hold games
(Nintendo's NDEV package and SDK, undev's own code, version control) are skipped, and
so are the sys/, files/ and disc/ folders inside an unpacked game, which can hold
thousands of the game's own files. An extracted game folder without a .dlf yet is
listed too, so it can be built.
"""
import os, time

EXTS = (".rpf", ".dlf", ".rvm", ".iso", ".gcm", ".wbfs")
SKIP_NAMES = {".git", ".svn", "__pycache__", "node_modules", "undevlib", "undevgui", "screenshots",
              "$recycle.bin", "system volume information"}
SKIP_PREFIXES = ("ndev-", "nd-drivers", "nd-installer", "rvl_sdk", "revolution_sdk")
GAME_PARTS = {"sys", "files", "disc"}
MAX_DEPTH = 6
MAX_DIRS = 5000
KIND = {".rpf": "Packed disc (.rpf)", ".dlf": "Disc layout (.dlf)", ".rvm": "RVT-R master (.rvm)",
        ".iso": "Disc image (.iso)", ".gcm": "GameCube image (.gcm)", ".wbfs": "WBFS image (.wbfs)",
        "folder": "Game folder (not built)"}


WII_MAGIC, GC_MAGIC = b"\x5d\x1c\x9e\xa3", b"\xc2\x33\x9f\x3d"


def disc_type(path):
    """'wii', 'gc', 'locked' (a password-protected master) or None for an .iso/.gcm/.wbfs, so
    a PC's install ISO isn't listed. Looks for the disc magic at the start and after a
    0x8000-byte master header (.gcm)."""
    locked = False
    try:
        with open(path, "rb") as f:
            first = f.read(0x850)
            locked = path.lower().endswith(".gcm") and len(first) > 0x846 and first[0x846] != 0
            heads = [first[:0x20]]
            if heads[0][:4] == b"WBFS":
                f.seek(1 << heads[0][8] if 9 <= heads[0][8] <= 16 else 0x200)
                heads = [f.read(0x20)]
            else:
                f.seek(0x8000)
                heads.append(f.read(0x20))
    except OSError:
        return None
    for h in heads:
        if len(h) == 0x20 and h[0x18:0x1C] == WII_MAGIC:
            return "wii"
        if len(h) == 0x20 and h[0x1C:0x20] == GC_MAGIC:
            return "gc"
    return "locked" if locked else None



def _is_game_folder(names):
    low = {n.lower() for n in names}
    return "sys" in low and "files" in low


def scan(folder, max_depth=MAX_DEPTH, max_dirs=MAX_DIRS):
    """[{'path', 'kind', 'rel', 'bytes', 'mtime'}] sorted by relative path; plus a note if the
    scan stopped early. kind is the extension (.rpf/.dlf/.rvm) or 'folder'."""
    out, dirs, note = [], 0, None
    folder = os.path.abspath(folder)

    def walk(d, depth):
        nonlocal dirs, note
        dirs += 1
        if dirs > max_dirs:
            note = "stopped after %d folders: choose a smaller games folder" % max_dirs
            return
        try:
            ents = list(os.scandir(d))
        except OSError:
            return
        names = [e.name for e in ents]
        game = _is_game_folder(names)
        has_dlf = False
        for e in ents:
            try:
                if not e.is_file():
                    continue
            except OSError:
                continue
            ext = os.path.splitext(e.name)[1].lower()
            if ext in EXTS:
                if ext in (".iso", ".gcm", ".wbfs") and not disc_type(e.path):
                    continue
                has_dlf |= ext == ".dlf"
                st = e.stat()
                out.append({"path": e.path, "kind": ext, "rel": os.path.relpath(e.path, folder),
                            "bytes": st.st_size, "mtime": st.st_mtime})
        if game and not has_dlf and d != folder:
            out.append({"path": d, "kind": "folder", "rel": os.path.relpath(d, folder) + os.sep,
                        "bytes": None, "mtime": os.path.getmtime(d)})
        if depth >= max_depth:
            return
        for e in sorted(ents, key=lambda e: e.name.lower()):
            low = e.name.lower()
            try:
                if not e.is_dir() or e.is_symlink():
                    continue
            except OSError:
                continue
            if low in SKIP_NAMES or low.startswith(SKIP_PREFIXES) or low.startswith("."):
                continue
            if game and low in GAME_PARTS:
                continue                 # the game's own files, not more games
            walk(e.path, depth + 1)
    walk(folder, 0)
    out.sort(key=lambda g: g["rel"].lower())
    return out, note


_CACHE = {}


def details(entry):
    """Facts about one library entry (cached until the file changes)."""
    key = (entry["path"], entry.get("mtime"), entry.get("bytes"))
    if key in _CACHE:
        return _CACHE[key]
    if entry["kind"] == "folder":
        info = folder_details(entry["path"])
    else:
        from .discbuild import image_info
        info = image_info(entry["path"])
        if entry["kind"] == ".dlf" and "error" not in info:
            info["bytes"] = dlf_bytes(entry["path"])
    info["kind_label"] = KIND[entry["kind"]]
    _CACHE[key] = info
    return info


def dlf_bytes(path):
    """Total size of a .dlf's files (what an .rpf built from it would hold, roughly)."""
    from .discbuild import parse_dlf
    try:
        _v, rcf, items, _end = parse_dlf(path)
        return sum(os.path.getsize(p) for _o, p in items if os.path.exists(p)) + (
            os.path.getsize(rcf) if rcf and os.path.exists(rcf) else 0)
    except Exception:
        return None


def folder_details(path):
    from .discbuild import find_sys_dir, _dec
    info = {"path": path, "file": os.path.basename(path.rstrip("\\/"))}
    sysd = find_sys_dir(path)
    try:
        boot = open(os.path.join(sysd, "boot.bin"), "rb").read(0x80)
        info["game_id"] = boot[0:6].decode("latin-1", "replace").strip("\0")
        info["title"] = _dec(boot[0x20:0x60].split(b"\0")[0])
    except (OSError, TypeError):
        info["game_id"], info["title"] = "", os.path.basename(path)
    n = size = 0
    for root, _dirs, files in os.walk(os.path.join(path, "files")):
        n += len(files)
        for f in files:
            try:
                size += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    info["files"], info["bytes"] = n, size
    info["notes"] = ["Extracted game files without a .dlf yet: build one (Make DLF / RPF) to serve it."]
    return info


def find(folder, name):
    """Paths of library entries whose file name is `name` (case-insensitive)."""
    games, _note = scan(folder)
    low = name.lower()
    return [g["path"] for g in games if os.path.basename(g["path"]).lower() == low]


def ago(ts):
    if not ts:
        return "–"
    d = time.time() - ts
    if d < 90:
        return "just now"
    if d < 3600:
        return "%d min ago" % (d // 60)
    days = (time.localtime().tm_yday - time.localtime(ts).tm_yday) if time.localtime().tm_year == time.localtime(ts).tm_year else 99
    if days == 0:
        return "today " + time.strftime("%H:%M", time.localtime(ts))
    if days == 1:
        return "yesterday " + time.strftime("%H:%M", time.localtime(ts))
    return time.strftime("%Y-%m-%d", time.localtime(ts))

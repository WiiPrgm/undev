"""Read everything undev can learn from Nintendo's NDEV folder(s), the Revolution SDK and,
on Windows, an installed copy of the NDEV software.

Nothing here writes anywhere; every reader tolerates missing or odd files.
"""
import glob, hashlib, os, re, struct

from .pever import pe_version, pe_version_file

DRIVER_FILES = ("DITOUSB2.dll", "EXITOUSB2.dll", "DITOUSB.sys", "EXITOUSB.sys", "DPInst.exe",
                "WdfCoInstaller01007.dll", "WinUSBCoInstaller.dll", "WUDFUpdate_01007.dll")
FIRMWARE_LABELS = {
    "di_fx2": "DI TO USB chip program", "exi_fx2_type1": "EXI TO USB chip program",
    "exi_fx2_type2": "Mr. EXI chip program", "di_fpga_2009": "DI FPGA (2009 driver)",
    "di_fpga_2007": "DI FPGA (2007 driver)", "exi_fpga": "EXI FPGA"}


# --------------------------------------------------------------------------- text files
def _read_text(path, limit=200000):
    try:
        raw = open(path, "rb").read(limit)
    except OSError:
        return None
    for enc in ("utf-8-sig", "cp932", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1", "replace")


def changelog_entries(text):
    """[(date, kind, [titles])] from Nintendo's ChangeLog.txt, newest first."""
    out, cur = [], None
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        m = re.match(r"\s*(\d{4}/\d{2}/\d{2})\s+(NDEV .*)$", ln)
        if m and i and set(lines[i - 1].strip()) == {"="}:
            cur = (m.group(1), m.group(2).strip(), [])
            out.append(cur)
        elif cur and ln.startswith("- ") and i and set(lines[i - 1].strip()) == {"-"}:
            cur[2].append(ln[2:].strip())
    return out


def parse_ini(text):
    """{section: [(key, value)]} for INI-like files (.ini, .ddf); keeps repeated keys."""
    out, sec = {}, None
    for ln in text.splitlines():
        ln = ln.split(";", 1)[0].strip() if not ln.lstrip().startswith('"') else ln.strip()
        if not ln:
            continue
        if ln.startswith("[") and "]" in ln:
            sec = ln[1:ln.index("]")].strip()
            out.setdefault(sec, [])
        elif "=" in ln and sec is not None:
            k, v = ln.split("=", 1)
            out[sec].append((k.strip(), v.strip()))
    return out


def ddf_defaults(ddf):
    """Turn a parsed .ddf into the values the Build page uses."""
    def val(sec, key, default=None):
        for k, v in ddf.get(sec, []):
            if k.lower() == key.lower():
                return v.strip('"')
        return default

    def num(s, default):
        try:
            return int(s, 0)
        except (TypeError, ValueError):
            return default
    align = []
    for k, v in ddf.get("LbaAlign", []):
        m = re.match(r'"([^"]+)"\s*,\s*(\S+)', v)
        if m:
            align.append((num(k, 0), m.group(1), num(m.group(2), 0x8000)))
    layout = []
    for k, v in ddf.get("Layout", []):
        m = re.match(r'"([^"]+)"\s*,\s*(-?\S+)', v)
        if m:
            layout.append((num(k, 0), m.group(1), num(m.group(2), 1)))
    return {"game_name": val("DiskID", "GameName", ""), "company": val("DiskID", "Company", ""),
            "disc_number": num(val("DiskID", "DiskNumber"), 0),
            "game_version": num(val("DiskID", "GameVersion"), 0),
            "title": val("DiskID", "DiskInfo", ""),
            "fst_max_length": num(val("BB2", "FSTMaxLength"), 0),
            "fst_end_address": num(val("BB2", "FSTEndAddress"), 0x80400000),
            "user_end": num(val("BB2", "FSTuserEnd"), 0x100000000),
            "debug_flag": val("BI2", "DEBUGFLAG"),
            "lba_align": align, "layout": layout,
            "dvdroot": val("Input", "DvdRoot")}


# --------------------------------------------------------------------------- packages
def find_packages(dirs):
    """NDEV package folders (NDEV-*) in or directly under each of dirs, newest first."""
    seen, out = set(), []
    for base in dirs:
        if not base or not os.path.isdir(base):
            continue
        cands = [base] + [os.path.join(base, d) for d in os.listdir(base)
                          if d.upper().startswith("NDEV") and os.path.isdir(os.path.join(base, d))]
        for c in cands:
            real = os.path.realpath(c)
            if real in seen:
                continue
            if glob.glob(os.path.join(c, "ND-Drivers*")) or glob.glob(os.path.join(c, "ND-Installer*")):
                seen.add(real)
                out.append(c)
    return sorted(out, key=lambda p: os.path.basename(p), reverse=True)


def _driver_info(ddir):
    info = {"path": ddir, "name": os.path.basename(ddir), "infs": [], "files": []}
    for inf in sorted(glob.glob(os.path.join(ddir, "*.inf"))):
        t = _read_text(inf) or ""
        ver = re.search(r"DriverVer\s*=\s*([^\r\n;]+)", t, re.I)
        ids = sorted(set(re.findall(r"USB\\VID_[0-9A-F]{4}&PID_[0-9A-F]{4}", t, re.I)))
        desc = re.findall(r'DeviceDesc\s*=\s*"([^"]+)"', t, re.I)
        info["infs"].append({"file": os.path.basename(inf), "driver_ver": ver.group(1).strip() if ver else None,
                             "hardware_ids": ids, "description": desc[0] if desc else None})
    for f in sorted(os.listdir(ddir)):
        if f.lower().endswith((".dll", ".sys", ".exe")):
            v = pe_version_file(os.path.join(ddir, f))
            info["files"].append({"file": f, "version": v.get("file_version"),
                                  "description": v.get("FileDescription"),
                                  "size": os.path.getsize(os.path.join(ddir, f))})
    return info


def _installer_info(idir):
    out = {"path": idir, "name": os.path.basename(idir), "tools": [], "settings": {}}
    ini = _read_text(os.path.join(idir, "Setup.ini"))
    if ini:
        s = parse_ini(ini)
        out["app_name"] = dict(s.get("Startup", [])).get("AppName")
        out["product_guid"] = dict(s.get("Startup", [])).get("ProductGUID")
    cab = os.path.join(idir, "data1.hdr")
    if not os.path.exists(cab):
        return out
    try:
        from .ishield import Cabinet
        c = Cabinet(cab)
    except Exception as e:
        out["error"] = "can't read the installer: %s" % e
        return out
    for f in c.files:
        if not f["dir"].lower().startswith(("bin", "lib")):
            continue
        rec = {"file": f["name"], "folder": f["dir"], "size": f["size"]}
        low = f["name"].lower()
        try:
            if low.endswith((".exe", ".dll")):
                v = pe_version(c.read(f))
                rec["version"], rec["description"] = v.get("file_version"), v.get("FileDescription")
            elif low.endswith((".ddf", ".ini")):
                text = c.read(f).decode("cp932", "replace")
                out["settings"][f["name"]] = text
        except Exception as e:
            rec["error"] = str(e)
        out["tools"].append(rec)
    return out


def package_info(pkg):
    """Everything about one NDEV-* folder."""
    info = {"path": pkg, "name": os.path.basename(pkg), "drivers": [], "installers": [],
            "manuals": sorted(os.path.basename(p) for p in glob.glob(os.path.join(pkg, "*.pdf")))}
    cl = _read_text(os.path.join(pkg, "ChangeLog.txt"))
    if cl:
        info["changelog"] = changelog_entries(cl)
        m = re.search(r"Revision History\s*\n\s*([A-Z][a-z]+ \d{1,2}, \d{4})", cl)
        info["date"] = m.group(1) if m else None
    rd = _read_text(os.path.join(pkg, "readme.txt"))
    if rd:
        m = re.search(r"previous official release \(([^)]+)\)", rd)
        info["previous_release"] = m.group(1) if m else None
        info.setdefault("date", None)
        if not info["date"]:
            m = re.search(r"\n\s*([A-Z][a-z]+ \d{1,2}, \d{4})", rd)
            info["date"] = m.group(1) if m else None
    for d in sorted(glob.glob(os.path.join(pkg, "ND-Drivers*"))):
        if os.path.isdir(d):
            info["drivers"].append(_driver_info(d))
    for d in sorted(glob.glob(os.path.join(pkg, "ND-Installer*"))):
        if os.path.isdir(d):
            info["installers"].append(_installer_info(d))
    return info


def firmware_info(fw):
    """[(label, name, status, source file)] using undev's FirmwareStore."""
    rows = []
    for name in ("di_fx2", "exi_fx2_type2", "exi_fx2_type1", "di_fpga_2009", "di_fpga_2007", "exi_fpga"):
        try:
            data = fw.get(name)
            src, md5 = fw.sources.get(name, ("?", "?"))
            rows.append((FIRMWARE_LABELS[name], name, "found, checksum OK (%d bytes, md5 %s)" % (len(data), md5[:8]), src))
        except Exception:
            rows.append((FIRMWARE_LABELS[name], name, "not found", ""))
    return rows


# --------------------------------------------------------------------------- SDK
def find_sdks(dirs):
    """Revolution SDK roots (folders with X86/bin and RVL) near undev or in REVOLUTION_SDK_ROOT."""
    cands = []
    env = os.environ.get("REVOLUTION_SDK_ROOT")
    if env:
        cands.append(env)
    for base in dirs:
        if not base or not os.path.isdir(base):
            continue
        for d in os.listdir(base):
            p = os.path.join(base, d)
            if "SDK" in d.upper() and os.path.isdir(p):
                cands += [p, os.path.join(p, "RVL_SDK")]
    out, seen = [], set()
    for c in cands:
        if os.path.isdir(os.path.join(c, "X86", "bin")) and os.path.isdir(os.path.join(c, "RVL")):
            r = os.path.realpath(c)
            if r not in seen:
                seen.add(r)
                out.append(c)
    return out


def system_area_info(data, base=0x40000):
    """Describe a Wii system area (disc bytes from `base`): partition table, ticket, TMD."""
    def at(off, n):
        o = off - base
        return data[o:o + n] if 0 <= o and o + n <= len(data) else None
    try:
        cnt, tbl = struct.unpack(">II", at(0x40000, 8))
        parts = []
        for i in range(min(cnt, 8)):
            po, pt = struct.unpack(">II", at((tbl << 2) + 8 * i, 8))
            parts.append((po << 2, pt))
        game = [p for p, t in parts if t == 0]
        if not game:
            return {"partitions": parts}
        P = game[0]
        tik = at(P, 0x2A4)
        tmd_size, tmd_off = struct.unpack(">II", at(P + 0x2A4, 8))
        tmd = at(P + (tmd_off << 2), min(tmd_size, 0x200))
        data_off = struct.unpack(">I", at(P + 0x2B8, 4))[0] << 2
        ios = struct.unpack(">Q", tmd[0x184:0x18C])[0] & 0xFFFFFFFF
        tid = tmd[0x18C:0x194]
        return {"partitions": parts, "game_partition": P, "data_start": P + data_off,
                "ticket_issuer": tik[0x140:0x180].split(b"\0")[0].decode("latin-1"),
                "tmd_issuer": tmd[0x140:0x180].split(b"\0")[0].decode("latin-1"),
                "ios": ios, "title_id": "%08X-%s" % (struct.unpack(">I", tid[:4])[0],
                                                     tid[4:].decode("latin-1", "replace")),
                "signed": "debug (dev)" if b"CA00000002" in tik[0x140:0x180] else
                          "retail" if b"CA00000001" in tik[0x140:0x180] else "unknown"}
    except Exception as e:
        return {"error": str(e)}


def sdk_info(root):
    info = {"path": root, "name": os.path.basename(os.path.dirname(root.rstrip("\\/")))
            if os.path.basename(root.rstrip("\\/")).upper() == "RVL_SDK" else os.path.basename(root)}
    m = re.search(r"(\d+)_(\d+)(?:_(\d+))?-(\d{8}\w?)", info["name"])
    if m:
        info["version"] = "%s.%s%s (%s)" % (m.group(1), m.group(2), "." + m.group(3) if m.group(3) else "", m.group(4))
    rvl = os.path.join(root, "X86", "bin", "rvl.bin")
    if os.path.exists(rvl):
        data = open(rvl, "rb").read()
        info["rvl_bin"] = dict(system_area_info(data), path=rvl, size=len(data),
                               md5=hashlib.md5(data).hexdigest())
    app = os.path.join(root, "RVL", "boot", "apploader.img")
    if os.path.exists(app):
        h = open(app, "rb").read(0x20)
        info["apploader"] = {"path": app, "date": h[:10].decode("latin-1", "replace"),
                             "size": os.path.getsize(app)}
    bi2 = os.path.join(root, "X86", "bin", "bi2.bin")
    if os.path.exists(bi2):
        info["bi2"] = {"path": bi2, "size": os.path.getsize(bi2)}
    tools = []
    for t in ("makedol.exe", "makedevpart.exe", "makervm.exe", "rdpack.exe", "makemaster"):
        p = os.path.join(root, "X86", "bin", t)
        if os.path.exists(p):
            v = pe_version_file(p) if t.endswith(".exe") else {}
            tools.append((t, v.get("file_version")))
    info["tools"] = tools
    return info


# --------------------------------------------------------------------------- installed (Windows)
def _reg_values(root, path):
    import winreg
    out = []
    try:
        k = winreg.OpenKey(root, path)
    except OSError:
        return None
    i = 0
    while True:
        try:
            n, v, _ = winreg.EnumValue(k, i)
        except OSError:
            break
        out.append((n, v))
        i += 1
    j = 0
    while True:
        try:
            sub = winreg.EnumKey(k, j)
        except OSError:
            break
        sv = _reg_values(root, path + "\\" + sub) or []
        out += [("%s\\%s" % (sub, n), v) for n, v in sv]
        j += 1
    return out


def installed_info():
    """Settings of an installed NDEV software copy, if any (Windows only)."""
    info = {"env": {k: os.environ.get(k) for k in ("NDEV", "REVOLUTION_SDK_ROOT")
                    if os.environ.get(k)}}
    if os.name == "nt":
        try:
            import winreg
            for hive, hname in ((winreg.HKEY_CURRENT_USER, "HKCU"), (winreg.HKEY_LOCAL_MACHINE, "HKLM")):
                v = _reg_values(hive, r"SOFTWARE\Nintendo\NDEV")
                if v is not None:
                    info["ndenv_%s" % hname] = v          # SetNdEnv values (e.g. DvdRoot)
                v = _reg_values(hive, r"Software\Hudson\ODEMSrv")
                if v is not None:
                    info["odem_%s" % hname] = v           # ODEM window, settings, recent files
        except Exception as e:
            info["registry_error"] = str(e)
    ndev = os.environ.get("NDEV")
    if ndev and os.path.isdir(os.path.join(ndev, "bin")):
        b = os.path.join(ndev, "bin")
        info["bin"] = b
        info["tools"] = [(f, pe_version_file(os.path.join(b, f)).get("file_version"))
                         for f in sorted(os.listdir(b)) if f.lower().endswith((".exe", ".dll"))]
        for f in ("NdevRun.ddf", "ddfEditor.INI", "ODEMSrv.ini"):
            t = _read_text(os.path.join(b, f))
            if t:
                info.setdefault("settings", {})[f] = t
    return info


def scan(dirs, fw=None):
    """One dict with everything, for the GUI's NDEV software page and `undev ndev-info`."""
    pkgs = find_packages(dirs)
    return {"packages": [package_info(p) for p in pkgs],
            "firmware": firmware_info(fw) if fw is not None else [],
            "sdks": [sdk_info(s) for s in find_sdks(dirs)],
            "installed": installed_info()}


def default_ddf(info):
    """The NdevRun.ddf defaults: installed copy first, then the newest installer's."""
    t = (info.get("installed", {}).get("settings") or {}).get("NdevRun.ddf")
    if not t:
        for p in info.get("packages", []):
            for inst in p.get("installers", []):
                t = inst.get("settings", {}).get("NdevRun.ddf")
                if t:
                    break
            if t:
                break
    return ddf_defaults(parse_ini(t)) if t else None

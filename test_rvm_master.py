"""Checks undev's RVT-R master writer (undevlib/rvmmaster.py) and unlocked copies.

python3 test_rvm_master.py [NDEV-FOLDER]

Without a folder, it builds masters from made-up discs and reads them back (a made-up
table stands in for makervm.dll's). Given your folder with the NDEV package and the
Revolution SDK, it also runs the SDK's makervm.dll (with ODEM's DlfFile.dll from the NDEV
installer) in Unicorn on the same discs and checks that undev writes the same files byte
for byte: from a .dlf and an .rpf, with and without a password, trimmed (-q), GameCube
mode, empty files, the disc count and dual-layer sizes, and that makervm -d's own decoder
gives the same file as undev's unlocked copy. Nothing of Nintendo's is part of this test.
"""
import binascii
import glob
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import test_undev_mock as tm       # noqa: E402  (USB stub before undev is imported)
tm.install_usb_stub()
import undev                       # noqa: E402
import test_discbuild as td        # noqa: E402
from undevlib import discbuild as db, rvmcrypt, rvmmaster as rm   # noqa: E402

PASSED = []


def check(cond, what):
    if not cond:
        print("FAIL " + what)
        sys.exit(1)
    PASSED.append(what)
    print("  ok  " + what)


def small_game(tmp, name="game", gid=None, inner=True):
    root = os.path.join(tmp, name)
    td.make_folder(root)
    if gid:
        p = os.path.join(root, "sys", "boot.bin")
        b = bytearray(open(p, "rb").read())
        b[0:6] = gid
        open(p, "wb").write(b)
    src = db.load_game_folder(root)
    lay = db.make_layout(src, db.BuildSettings(keep_boot_id=True, outer=not inner))
    dlf = os.path.join(tmp, name + ".dlf")
    db.write_dlf(lay, dlf)
    rpf = os.path.join(tmp, name + ".rpf")
    db.write_rpf(lay, rpf)
    return root, dlf, rpf, lay


def gc_image(path, size=0x60000, seed=3):
    rnd = random.Random(seed)
    d = bytearray(rnd.getrandbits(8) for _ in range(size))
    d[0:6] = b"GTSTZZ"
    d[6:8] = b"\0\0"
    struct.pack_into(">I", d, 0x1C, 0xC2339F3D)
    d[0x20:0x40] = b"GameCube test".ljust(0x20, b"\0")
    open(path, "wb").write(d)
    return bytes(d)


# ----------------------------------------------------------------------------- without Nintendo files
def own_checks(tmp):
    hdr = b"RTSTZZ\x01\x00"
    if rm._np is not None:
        a = rm.filler_blocks(hdr, 0x1234, 6)
        check(all(a[i * rm.BLOCK:(i + 1) * rm.BLOCK] == rm.filler_block_py(hdr, 0x1234 + i) for i in range(6)),
              "filler: the numpy generator and the plain Python one agree")
    else:
        print("  --  numpy isn't installed: filler checked in plain Python only")
    b0, b1 = rm.filler_block_py(hdr, 7), rm.filler_block_py(hdr, 8)
    check(b0 != b1 and rm.filler_block_py(b"RTSTZZ\x02\x00", 7) != b0 and len(set(b0)) > 200,
          "filler: different for each block, disc number and ID, and looks random")

    ps = [rm.Piece(0, 0x10, data=b"A" * 0x10), rm.Piece(0x11, 0x5, data=b"B" * 5), rm.Piece(0x40, 0, data=b""),
          rm.Piece(0x9000, 3, data=b"CCC", zeros=False)]
    runs = rm.plan(ps, 0x20000)
    kinds = [(a, b, k) for a, b, k, _ in runs]
    check(kinds == [(0, 0x10, "data"), (0x10, 0x11, "zero"), (0x11, 0x16, "data"), (0x16, 0x34, "zero"),
                    (0x34, 0x40, "fill"), (0x40, 0x5C, "zero"), (0x5C, 0x9000, "fill"), (0x9000, 0x9003, "data"),
                    (0x9003, 0x20000, "fill")],
          "layout: zeros to a 4-byte boundary plus 0x1C after each file (empty ones too), cut short by the next")
    check(rm.disc_size_for(0x100000000) == rm.SL_SIZE and rm.disc_size_for(rm.SL_SIZE) == rm.SL_SIZE
          and rm.disc_size_for(rm.SL_SIZE + 4) == rm.DL_SIZE and rm.disc_size_for(5, gamecube=True) == rm.GC_SIZE,
          "disc size: single layer unless the end line is past 0x118240000; GameCube 0x57058000")

    _root, dlf, rpf, lay = small_game(tmp)
    out = os.path.join(tmp, "a.rvm")
    n, kind, gc = undev.write_master(rpf, out, trim=True)
    m = open(out, "rb").read()
    check(n == len(m) and len(m) % rm.BLOCK == 0 and not gc and kind == ".rpf",
          "a trimmed master from an .rpf: whole 32 KiB blocks after the header")
    check(rm.check_header(m[:rm.HEADER]) is None and rm.disc_crc(m) == binascii.crc_hqx(m[rm.HEADER:], 0)
          and m[0x844] == 1 and m[0x846] == 0, "its header: FF FF 00 00, valid checksums, one disc, no password")
    src = undev.open_image(rpf)
    img = undev.open_image(out)
    files, _ = src.fst_files()
    same = all(img.read(0x840000 + o, ln)[0] == src.read_partition(o, ln) for o, ln, _n in files if ln)
    check(img.header == 0x8000 and same and img.read(0, 0x840000)[0] == src.read(0, 0x840000)[0],
          "undev serves it: the disc header, system area and every file read back as from the .rpf")
    out2 = os.path.join(tmp, "b.rvm")
    undev.write_master(dlf, out2, trim=True)
    check(open(out2, "rb").read() == m, "the same master from the .dlf")
    out3 = os.path.join(tmp, "c.rvm")
    undev.write_master(out, out3, trim=True)
    check(open(out3, "rb").read() == m, "mastering a master gives it back unchanged")

    # checking masters
    r = undev.verify_master(out)
    info = db.image_info(out)
    check(r["crc_ok"] and r["header"] is None and r["layout"].startswith("stops after the last file")
          and info.get("master_header") is None and info.get("master_crc") == r["computed"],
          "verify: a good master's disc matches its header's CRC-16")
    bad = os.path.join(tmp, "bad.rvm")
    d = bytearray(m)
    d[0x9000] ^= 1
    open(bad, "wb").write(d)
    r = undev.verify_master(bad)
    check(r["header"] is None and r["crc_ok"] is False and "damaged" in r["note"], "verify: one flipped bit in the "
          "disc is caught")
    d = bytearray(m)
    d[0x844] = 7
    open(bad, "wb").write(d)
    r = undev.verify_master(bad)
    info = db.image_info(bad)
    check(r["header"] and r["crc_ok"] is None and info["master_header"]
          and any("doesn't check out" in n for n in info["notes"]), "a changed header is caught when it's listed")

    # passwords, with a made-up table
    fake = list(range(256))
    random.Random(4).shuffle(fake)
    rvmcrypt.set_table(bytes(fake))
    try:
        p = os.path.join(tmp, "p.rvm")
        undev.write_master(rpf, p, password="Secret-42", trim=True)
        pm = open(p, "rb").read()
        check(pm[0x846] == 1 and pm[:0x846] == m[:0x846] and pm[0x847:0x8000] == m[0x847:0x8000]
              and pm[0x28000:] == m[0x28000:] and pm[0x8000:0x28000] != m[0x8000:0x28000],
              "with a password: only the flag and the disc's first 128 KiB differ")
        undev.RVM_PASSWORDS.clear()
        pimg = undev.open_image(p)
        check(pimg.unlocked_by == "padding" and pimg.read(0, 0x30000)[0] == img.read(0, 0x30000)[0],
              "undev opens it without the password")
        u = os.path.join(tmp, "p-unlocked.rvm")
        how, note = undev.save_unlocked(p, u)
        check(how == "padding" and note is None and open(u, "rb").read() == m,
              "the unlocked copy is the unprotected master byte for byte, and its checksum says so")
        r = undev.verify_master(p)
        check(r["crc_ok"] and r["protected"], "verify: a password-protected master checks out (its CRC-16 covers "
                                               "the unscrambled disc)")
        try:
            undev.save_unlocked(out, os.path.join(tmp, "x.rvm"))
            ok = False
        except ValueError:
            ok = True
        check(ok, "an unprotected master isn't 'unlocked'")
    finally:
        rvmcrypt.set_table(None)

    gpath = os.path.join(tmp, "gc.iso")
    gdata = gc_image(gpath, 0x60010)
    g = os.path.join(tmp, "gc.gcm")
    n, kind, gc = undev.write_master(gpath, g, trim=True)
    gm = open(g, "rb").read()
    check(gc and kind == "image" and gm[0x8000:0x8000 + len(gdata)] == gdata
          and gm[0x8000 + len(gdata):0x8000 + len(gdata) + 0x1C] == bytes(0x1C)
          and len(gm) == 0x8000 + 0x68000, "a GameCube image: the image, then zeros and filler, as a .gcm")
    gi = undev.open_image(g)
    check(gi.header == 0x8000 and gi.read(0, 6)[0] == b"GTSTZZ", "undev serves the .gcm")

    env = dict(os.environ, PYTHONPATH=HERE)
    cli = os.path.join(tmp, "cli.rvm")
    r = subprocess.run([sys.executable, os.path.join(HERE, "undev.py"), "master", rpf, cli, "--trim"],
                       capture_output=True, text=True, env=env, cwd=tmp)
    check(r.returncode == 0 and open(cli, "rb").read() == m, "undev.py master writes the same file")
    r = subprocess.run([sys.executable, os.path.join(HERE, "undev.py"), "unlock", out],
                       capture_output=True, text=True, env=env, cwd=tmp)
    check(r.returncode != 0 and "isn't a password-protected master" in (r.stderr + r.stdout),
          "undev.py unlock says when a master isn't protected")
    return m


# ----------------------------------------------------------------------------- against makervm.dll
def find_dlls(folder):
    mk = None
    for p in glob.glob(os.path.join(folder, "**", "makervm.dll"), recursive=True):
        mk = p
        break
    dlf = None
    for p in glob.glob(os.path.join(folder, "**", "DlfFile.dll"), recursive=True):
        dlf = open(p, "rb").read()
        break
    if dlf is None:
        from undevlib.ishield import Cabinet
        for hdr in sorted(glob.glob(os.path.join(folder, "**", "ND-Installer-*", "data1.hdr"), recursive=True)):
            c = Cabinet(hdr)
            for f in c.files:
                if f["name"].lower() == "dlffile.dll":
                    dlf = c.read(f)
                    break
            if dlf:
                break
    return (open(mk, "rb").read() if mk else None), dlf


class Makervm:
    """makervm.dll's Create and Read, run in Unicorn the way makervm.exe calls them."""

    def __init__(self, mk, dlf, work):
        import emu_win32
        self.mk, self.dlf, self.work, self.emu = mk, dlf, work, emu_win32

    def _boot(self):
        w = self.emu.Win32(self.work)
        de, _ = w.load(self.dlf, 0x20000000, "dlffile.dll")
        me, exp = w.load(self.mk, 0x10000000, "makervm.dll")
        w.call(de, (0x20000000, 1, 0))
        w.call(me, (0x10000000, 1, 0))
        return w, exp

    def create(self, name, blocks=None, password=None, mode=0, trim=False):
        w, exp = self._boot()
        out, reports = {}, []

        def write_cb(first, count, buf, ctx):
            data = bytes(w.uc.mem_read(buf, count * 0x8000))
            for i in range(count):
                out[first + i] = data[i * 0x8000:(i + 1) * 0x8000]
            return 1

        def report_cb(code, line, a, b, c, d, nm):
            reports.append((code, w.rstr(nm)))
            return 1
        wcb = w.stub("write", handler=write_cb, nargs=4)
        rcb = w.stub("report", handler=report_cb, nargs=7)
        path = w.cstr(("C:\\work\\" + name).encode("latin-1"))
        h, _ = w.call(exp["?RVM_CreateInitEx@@YAPAXPBDP6GHHG_J10@ZW4RVM_DLF_SEARCH@@0KH@Z"],
                      (path, rcb, 1, 0, 10, mode))
        if not h:
            raise RuntimeError("makervm: CreateInit failed %r" % reports)
        nb, _ = w.call(exp["RVM_GetBlockSize"], (h,))
        lo, hi = w.call(exp["RVM_GetRealDiscSize"], (h,))
        total = ((lo | hi << 32) >> 15) if trim else (blocks or nb)
        pw = w.cstr(password) if password is not None else 0
        rc, _ = w.call(exp["RVM_Create"], (h, wcb, 0, pw, total))
        if rc != 1:
            raise RuntimeError("makervm: Create failed")
        return b"".join(out[i] for i in range(total)), nb

    def decode(self, name, password):
        """makervm -d: the decoded master, header included."""
        w, exp = self._boot()
        out = {}

        def cb(typ, blk, nb, buf, ctx):
            out[blk] = bytes(w.uc.mem_read(buf, nb * 0x8000))
            return 1
        rcb = w.stub("read", handler=cb, nargs=5)
        path = w.cstr(("C:\\work\\" + name).encode("latin-1"))
        h, _ = w.call(exp["RVM_ReadInit"], (path, 10))
        if not h:
            raise RuntimeError("makervm: ReadInit failed")
        rc, _ = w.call(exp["RVM_Read"], (h, rcb, 0, w.cstr(password), 1))
        w.call(exp["RVM_ReadExit"], (h,))
        res = bytearray()
        for k in sorted(out):
            res[k * 0x8000:k * 0x8000 + len(out[k])] = out[k]
        return rc, bytes(res)


def makervm_checks(folder, tmp):
    import importlib.util
    if importlib.util.find_spec("unicorn") is None:
        print("  --  skipped running makervm.dll (pip install unicorn)")
        return
    mkb, dlfb = find_dlls(folder)
    if not mkb or not dlfb:
        print("  --  skipped running makervm.dll: %s not found in %s" % (
            "makervm.dll (Revolution SDK)" if not mkb else "DlfFile.dll (NDEV installer)", folder))
        return
    rvmcrypt.set_table(rvmcrypt.table_from_dll(glob.glob(os.path.join(folder, "**", "makervm.dll"),
                                                         recursive=True)[0]))
    work = os.path.join(tmp, "mk")
    os.makedirs(work)
    mv = Makervm(mkb, dlfb, work)
    _r, dlf, rpf, lay = small_game(work)

    def ours(src, **kw):
        p = os.path.join(work, "ours.rvm")
        undev.write_master(os.path.join(work, src), p, **kw)
        return open(p, "rb").read()

    theirs, nb = mv.create("game.dlf", trim=True)
    check(ours("game.dlf", trim=True) == theirs, "makervm.dll (in Unicorn) and undev write the same master from a .dlf "
                                                 "(-q, %d KiB)" % (len(theirs) >> 10))
    check(nb == (rm.SL_SIZE >> 15) + 1, "and the same full size: a single-layer disc plus the header")
    t2, _ = mv.create("game.rpf", trim=True)
    check(t2 == theirs and ours("game.rpf", trim=True) == theirs, "the same from the .rpf")
    tp, _ = mv.create("game.dlf", trim=True, password=b"Secret-42")
    op = ours("game.rpf", trim=True, password="Secret-42")
    check(op == tp, "the same with a password (makervm -e)")
    tj, _ = mv.create("game.dlf", trim=True, password="パスワード".encode("cp932"))
    check(ours("game.rpf", trim=True, password="パスワード") == tj, "the same with a Japanese password")
    tf, _ = mv.create("game.dlf", blocks=0x140)
    of = ours("game.dlf")
    check(of[0x8000:len(tf)] == tf[0x8000:], "untrimmed: the same disc blocks as far as makervm was run (0x13F)")
    check(len(of) == rm.HEADER + rm.SL_SIZE and rm.check_header(of) is None,
          "undev's untrimmed master is the whole single-layer disc (4.4 GiB) with a valid header")
    os.remove(os.path.join(work, "ours.rvm"))

    # other ID, disc number and number of discs; an empty file
    rcf = bytearray(open(os.path.join(work, "game.rcf"), "rb").read())
    rcf[0:4], rcf[6], rcf[0x45F] = b"RX9Z", 1, 3
    open(os.path.join(work, "two.rcf"), "wb").write(rcf)
    text = open(dlf, "r", newline="").read().replace('"game.rcf"', '"two.rcf"')
    text = text.replace('0x0000000000040000,', '0x000000000003a001,"empty.bin"\r\n0x0000000000040000,')
    open(os.path.join(work, "empty.bin"), "wb").close()
    open(os.path.join(work, "two.dlf"), "w", newline="").write(text)
    t3, _ = mv.create("two.dlf", trim=True)
    check(ours("two.dlf", trim=True) == t3 and t3[0x844] == 3,
          "the same with another ID, disc 2 of 3 and an empty file listed")
    # GameCube: a v1.00 .dlf, and makervm's GameCube mode
    gc_image(os.path.join(work, "gch.bin"), 0x2440)
    open(os.path.join(work, "b.bin"), "wb").write(b"B" * 0x1235)
    open(os.path.join(work, "gc.dlf"), "w", newline="\r\n").write(
        'v1.00\n0x0000000000000000,"gch.bin"\n0x0000000000010000,"b.bin"\n0x0000000000020000,""\n')
    tg, nbg = mv.create("gc.dlf", trim=True, mode=1)
    og = ours("gc.dlf", trim=True)
    check(og == tg and nbg == (rm.GC_SIZE >> 15) + 1, "the same GameCube master (v1.00 .dlf, GameCube size)")
    # dual layer: the .dlf's end line decides
    for end, size in ((0x117A00000, rm.SL_SIZE), (0x117A00004, rm.DL_SIZE), (0x1DB7C0000, rm.DL_SIZE)):
        t = open(dlf, "r", newline="").read().replace("0x00000000ff7c0000", "0x%016x" % end)
        open(os.path.join(work, "dl.dlf"), "w", newline="").write(t)
        _t, n = mv.create("dl.dlf", blocks=0x10)
        ps, e, _h, _g = rm.pieces_from_dlf(os.path.join(work, "dl.dlf"))
        assert n == (size >> 15) + 1 and rm.disc_size_for(e) == size, hex(end)
    check(True, "single or dual layer picked from the .dlf's end line, as makervm does")
    # makervm -d on undev's protected master vs undev's unlocked copy
    open(os.path.join(work, "p.rvm"), "wb").write(op)
    rc, dec = mv.decode("p.rvm", b"Secret-42")
    undev.RVM_PASSWORDS.clear()
    how, note = undev.save_unlocked(os.path.join(work, "p.rvm"), os.path.join(work, "p-unlocked.rvm"))
    mine = open(os.path.join(work, "p-unlocked.rvm"), "rb").read()
    check(rc == 1 and dec == mine == theirs and how == "padding" and note is None,
          "makervm -d's own decoder gives the same file as undev's unlocked copy (made without the password)")
    rvmcrypt.set_table(None)


def main():
    tmp = tempfile.mkdtemp(prefix="undev_master_")
    try:
        own_checks(tmp)
        if len(sys.argv) > 1:
            makervm_checks(sys.argv[1], tmp)
        else:
            print("  --  give your NDEV folder (with the SDK) to check against makervm.dll too")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("all master checks passed (%d)" % len(PASSED))


if __name__ == "__main__":
    main()

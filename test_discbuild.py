#!/usr/bin/env python3
"""Checks undevlib.discbuild with synthetic data only (no Nintendo files needed).

Builds a small game folder, writes .rpf and .dlf, reads both back through undev's
readers, unpacks and rebuilds (must be byte-identical), and checks the layout rules
that match Nintendo's NdevMakeDlf (upper-case name order, 32 KiB alignment, outer edge).
Run:  python3 test_discbuild.py
"""
import os, random, shutil, struct, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import undev
from undevlib import discbuild as db
from undevlib.ndevinfo import system_area_info


def fake_system_area():
    """Disc 0x40000..0x840000 laid out like the SDK's rvl.bin (contents are made up)."""
    sa = bytearray(db.SYS_SIZE)
    struct.pack_into(">II", sa, 0, 1, 0x40020 >> 2)                # one partition group entry
    struct.pack_into(">II", sa, 0x20, 0x838000 >> 2, 0)             # game partition at 0x838000
    p = 0x838000 - db.SYS_BASE
    struct.pack_into(">I", sa, p, 0x00010001)
    sa[p + 0x140:p + 0x140 + 26] = b"Root-CA00000002-XS00000006"
    struct.pack_into(">II", sa, p + 0x2A4, 0x208, 0x2C0 >> 2)       # TMD size / offset
    struct.pack_into(">IIIII", sa, p + 0x2AC, 0xC40, 0x4E0 >> 2, 0, 0x8000 >> 2, 0)
    t = p + 0x2C0
    sa[t + 0x140:t + 0x140 + 26] = b"Root-CA00000002-CP00000007"
    struct.pack_into(">QQ", sa, t + 0x184, 0x0000000100000035, 0x0001000030303030)
    return bytes(sa)


def fake_dol(size=0x3000):
    d = bytearray(size)
    struct.pack_into(">I", d, 0, 0x100)                 # text0 offset
    struct.pack_into(">I", d, 0x48, 0x80004000)         # text0 address
    struct.pack_into(">I", d, 0x90, size - 0x100)       # text0 size
    d[0x100:] = bytes(random.Random(7).randrange(256) for _ in range(size - 0x100))
    return bytes(d)


def make_folder(root):
    rnd = random.Random(1)
    sysd, files = os.path.join(root, "sys"), os.path.join(root, "files")
    os.makedirs(sysd); os.makedirs(os.path.join(files, "Snd")); os.makedirs(os.path.join(files, "a_dir"))
    boot = bytearray(0x440); boot[0:6] = b"RTSTZZ"; boot[0x20:0x2A] = b"Test title"
    app = bytearray(0x20 + 0x1800); app[0:10] = b"2008/10/02"
    struct.pack_into(">III", app, 0x10, 0x81200000, 0x1800, 0)
    for name, data in (("boot.bin", boot), ("bi2.bin", bytes(0x2000)), ("apploader.img", app),
                       ("main.dol", fake_dol())):
        with open(os.path.join(sysd, name), "wb") as f:
            f.write(data)
    contents = {"Snd/music.wav": 0x9001, "Snd/sfx.dat": 0x123, "a_dir/x.bin": 0x777,
                "aZ.txt": 5, "a_b.txt": 6, "ab.txt": 7, "empty.bin": 0, "Big.arc": 0x20003}
    for rel, n in contents.items():
        with open(os.path.join(files, *rel.split("/")), "wb") as f:
            f.write(bytes(rnd.randrange(256) for _ in range(n)))
    os.makedirs(os.path.join(root, "disc"))
    with open(os.path.join(root, "disc", "rvl.bin"), "wb") as f:
        f.write(fake_system_area())
    return contents


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    print("  ok  " + what)


def main():
    tmp = tempfile.mkdtemp(prefix="undev_discbuild_")
    try:
        root = os.path.join(tmp, "game")
        make_folder(root)
        src = db.load_game_folder(root)
        lay = db.make_layout(src, db.BuildSettings(keep_boot_id=True))
        rpf = os.path.join(tmp, "game.rpf")
        db.write_rpf(lay, rpf)
        img = undev.open_image(rpf)
        check(type(img).__name__ == "RpfImage", "the .rpf opens with undev's reader")
        files, (dol, fst, fsz) = img.fst_files()
        names = [n for _o, _l, n in files]
        check(names.index("a_b.txt") > names.index("aZ.txt") and names.index("a_b.txt") > names.index("ab.txt"),
              "FST names sorted by their upper-case form ('_' after letters), like NdevMakeDlf")
        check(img.verify()[0] == [], "every FST file is covered by the .rpf table")
        for off, ln, name in files:
            want = open(os.path.join(root, "files", *name.split("/")), "rb").read()
            got = img.read_partition(off, ln) if ln else b""
            assert got == want, name
            assert off % 4 == 0, name
        check(True, "all %d files read back intact and 4-byte aligned" % len(files))
        wav = next(o for o, _l, n in files if n == "Snd/music.wav")
        dat = next(o for o, _l, n in files if n == "Snd/sfx.dat")
        check(wav % 0x8000 == 0 and dat % 0x8000 == 0, "*.wav and *.dat start on 32 KiB boundaries")
        edge = 0x100000000 - db.RCF_SIZE - 0x20
        lo, ll, ln = max(files, key=lambda f: f[0])
        check(lo == ((edge - ll) // 0x8000) * 0x8000 and ln == "Snd/sfx.dat",
              "packed from the outer edge: the last file sits against the end of the user area")
        h = img.disc_header()
        check(h["game_id"] == "RTSTZZ" and h["hash_disabled"] and h["crypto_disabled"],
              "disc header: ID from boot.bin, hashing and encryption off")
        sa = system_area_info(img.read(db.SYS_BASE, db.SYS_SIZE)[0])
        check(sa["ios"] == 53 and sa["signed"] == "debug (dev)", "system area copied unchanged (ticket/TMD not touched)")

        dlf = os.path.join(tmp, "game.dlf")
        db.write_dlf(lay, dlf)
        text = open(dlf, "rb").read()
        check(text.startswith(b"v2.00\r\nRVL_CONFIG_FILE,\"game.rcf\"\r\n0x0000000000000000,\"game.dsf\"\r\n"),
              ".dlf header in Nintendo's format (CRLF, v2.00, RVL_CONFIG_FILE)")
        dimg = undev.open_image(dlf)
        rnd = random.Random(3)
        spots = [0, 0x40000, 0x840000] + [img.part_data + o for o, _l, _n in files] + \
                [rnd.randrange(0, img.size - 0x1000) for _ in range(200)]
        check(all(img.read(o, 0x1000) == dimg.read(o, 0x1000) for o in spots) and img.size == dimg.size,
              ".dlf serves exactly the same bytes as the .rpf")
        packed = os.path.join(tmp, "packed.rpf")
        db.write_rpf(db.layout_from_dlf(dlf), packed)
        check(open(packed, "rb").read() == open(rpf, "rb").read(), "packing the .dlf gives the same .rpf")

        out = os.path.join(tmp, "unpacked")
        db.unpack(img, out, name="game")
        again = os.path.join(tmp, "again.rpf")
        db.write_rpf(db.make_layout(db.load_game_folder(out), db.BuildSettings(keep_boot_id=True)), again)
        check(open(again, "rb").read() == open(rpf, "rb").read(), "unpack + rebuild is byte-identical")

        st = db.BuildSettings(game_name="RNEW", company="01", title="New title", outer=False, user_end=0x1DC000000)
        lay2 = db.make_layout(src, st)
        db.write_rpf(lay2, os.path.join(tmp, "inner.rpf"))
        img2 = undev.open_image(os.path.join(tmp, "inner.rpf"))
        h2 = img2.disc_header()
        f2 = img2.fst_files()[0]
        check(h2["game_id"] == "RNEW01" and h2["title"] == "New title" and img2.size == 0x1DC000000
              and min(o for o, _l, _n in f2 if _l) < 0x100000, "new ID/title, inner layout, dual-layer size")
        # game library: one folder, subfolders, skip tools and the games' own files
        from undevlib import library
        lib = os.path.join(tmp, "lib")
        os.makedirs(os.path.join(lib, "NDEV-20100303", "x"))
        os.makedirs(os.path.join(lib, "RVL_SDK-3_2", "y"))
        os.makedirs(os.path.join(lib, "a", "b"))
        shutil.copy(rpf, os.path.join(lib, "a", "b", "deep.rpf"))
        shutil.copy(rpf, os.path.join(lib, "NDEV-20100303", "x", "skip.rpf"))
        shutil.copy(rpf, os.path.join(lib, "RVL_SDK-3_2", "y", "skip.rpf"))
        open(os.path.join(lib, "master.RVM"), "wb").close()
        shutil.copytree(out, os.path.join(lib, "Unpacked"))
        open(os.path.join(lib, "Unpacked", "files", "decoy.rpf"), "wb").close()
        shutil.copytree(root, os.path.join(lib, "Extracted"))            # sys/ + files/, no .dlf
        games, note = library.scan(lib)
        got = sorted((g["kind"], g["rel"].replace(os.sep, "/")) for g in games)
        check(got == [(".dlf", "Unpacked/game.dlf"), (".rpf", "a/b/deep.rpf"), (".rvm", "master.RVM"),
                      ("folder", "Extracted/")] and note is None,
              "library: .rpf/.dlf/.rvm in subfolders, unbuilt game folders; skips NDEV, SDK and files/")
        d = library.details(next(g for g in games if g["kind"] == ".dlf"))
        check(d["game_id"] == "RTSTZZ" and d["files"] == 8, "library details read the .dlf's disc")
        check(library.find(lib, "DEEP.rpf") == [os.path.join(lib, "a", "b", "deep.rpf")],
              "library: a disc is found by name in a subfolder")
        print("all disc build checks passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Checks retail disc conversion with synthetic data only (no Nintendo files or keys).

Makes the test game from test_discbuild.py into a fake retail disc: a game partition with a
made-up "common key", title key, retail issuer names, hash blocks and AES-encrypted data,
as an .iso and as a split .wbfs. Converting it must give exactly the .rpf that building the
original game folder gives, both directly and through an extracted folder + .dlf.
Run:  python3 test_retail.py
"""
import os, random, shutil, struct, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from undevlib import aes, discbuild as db, library, retail
import test_discbuild as tdb

check = tdb.check
P = 0x80000                       # game partition (an update partition sits before it)


def fake_retail_iso(folder, path, common_key):
    """Lay the folder's game out (inner layout, like a retail disc) and encrypt it."""
    rnd = random.Random(5)
    src = db.load_game_folder(folder)
    st = db.BuildSettings(keep_boot_id=True, outer=False)
    lay = db.make_layout(src, st)
    end = max([o + s for o, s, _p in lay.files] + [len(lay.dsf)])
    data = bytearray(end + (-end % retail.DATA))
    data[0:len(lay.dsf)] = lay.dsf
    data[0x60] = data[0x61] = 0                         # retail: hashing and encryption on
    for off, size, p in lay.files:
        data[off:off + size] = open(p, "rb").read()
    title_key = bytes(rnd.randrange(256) for _ in range(16))
    gid = bytes(data[0:6])
    title_id = b"\0\1\0\0" + gid[:4]
    clusters = bytearray()
    for i in range(0, len(data), retail.DATA):
        hashes = bytes(rnd.randrange(256) for _ in range(retail.HASHES))
        clusters += hashes + aes.cbc_encrypt(title_key, hashes[0x3D0:0x3E0], bytes(data[i:i + retail.DATA]))
    disc = bytearray(P + 0x20000 + len(clusters))
    disc[0:0x440] = data[0:0x440]
    struct.pack_into(">II", disc, 0x40000, 2, 0x40020 >> 2)
    struct.pack_into(">IIII", disc, 0x40020, 0x50000 >> 2, 1, P >> 2, 0)
    struct.pack_into(">I", disc, P, 0x00010001)
    disc[P + 0x140:P + 0x15A] = b"Root-CA00000001-XS00000003"
    disc[P + 0x1BF:P + 0x1CF] = aes.cbc_encrypt(common_key, title_id + bytes(8), title_key)
    disc[P + 0x1DC:P + 0x1E4] = title_id
    struct.pack_into(">7I", disc, P + 0x2A4, 0x208, 0x2C0 >> 2, 0xA00, 0x4C0 >> 2, 0x8000 >> 2,
                     0x20000 >> 2, len(clusters) >> 2)
    t = P + 0x2C0
    disc[t + 0x140:t + 0x15A] = b"Root-CA00000001-CP00000004"
    struct.pack_into(">Q", disc, t + 0x184, 0x0000000100000038)      # IOS 56
    disc[t + 0x18C:t + 0x194] = title_id
    disc[P + 0x20000:] = clusters
    with open(path, "wb") as f:
        f.write(disc)
    return bytes(disc)


def dev_rvm_checks(tmp, game, iso, wrong_keys):
    """An encrypted dev disc as an .rvm (master header, dev-signed ticket, made-up dev key):
    the disc map shows its files once a key file decrypts it, and says what it needs if not."""
    import undev
    dev_key = bytes(range(0x30, 0x40))
    lay = db.make_layout(db.load_game_folder(game), db.BuildSettings(keep_boot_id=True, outer=False))
    disc = bytearray(fake_retail_iso(game, os.path.join(tmp, "dev.iso"), dev_key))
    disc[P + 0x140:P + 0x15A] = b"Root-CA00000002-XS00000006"           # dev-signed ticket
    rvm = os.path.join(tmp, "Dev Game.rvm")
    with open(rvm, "wb") as f:
        f.write(bytes(0x8000) + disc)                                  # master header first
    kdir = os.path.join(tmp, "ndev_keys")
    os.makedirs(kdir)
    kb = bytearray(0x400); kb[0x114:0x124] = dev_key
    open(os.path.join(kdir, "debug_common_key.bin"), "wb").write(kb)   # an NDEV's BootMii keys.bin, renamed
    img = undev.open_image(rvm)
    check(img.header == 0x8000, ".rvm: master header skipped")
    m = db.disc_map(img)
    check(not m.files and "encrypted" in m.note and "keys.bin" in m.note,
          "encrypted dev disc, no key: the map says what it needs (%s)" % m.note)
    m = db.disc_map(img, retail.key_files([wrong_keys]))
    check(not m.files and "none of the key files" in m.note, "a key file that doesn't decrypt it is refused")
    files = retail.key_files([wrong_keys, kdir])
    check([os.path.basename(p) for p in files] == ["otp.bin", "debug_common_key.bin"],
          "debug_common_key.bin is found as a key file")
    m = db.disc_map(img, files)
    check(m.files == 8 and m.key_file.endswith("debug_common_key.bin") and m.hashed and m.part == P + 0x20000,
          "with the dev key: %d files, decrypted with %s" % (m.files, os.path.basename(m.key_file or "")))
    raw = os.path.join(tmp, "raw_key")
    os.makedirs(raw)
    open(os.path.join(raw, "debug_common_key.bin"), "wb").write(dev_key)   # just the 16-byte key
    check(retail.keys_in(os.path.join(raw, "debug_common_key.bin")) == [dev_key]
          and retail.keys_in(os.path.join(kdir, "debug_common_key.bin")) == [dev_key]
          and db.disc_map(img, retail.key_files([raw])).files == 8,
          "debug_common_key.bin works as the 16-byte key or as a renamed keys.bin")
    bad = []
    for off, size, path in lay.files:
        k = min(5, max(0, size - 1))
        c, w = divmod(off + k, retail.DATA)
        hit = m.lookup(m.part + c * retail.CLUSTER + retail.HASHES + w)
        name = os.path.relpath(path, os.path.join(game, "files")).replace(os.sep, "/")
        if size and (not hit or hit[:3] != (name, "file", k)):
            bad.append((name, hit))
    check(not bad, "every file's disc offset maps back to it through the hash blocks %s" % (bad or ""))
    check(m.lookup(m.part + 0x10) == ("hashes", "hashes", 0) and m.lookup(m.part + 0x400)[0] == "boot.bin",
          "hash blocks and boot.bin are told apart")
    info = db.image_info(rvm)
    check(info["encryption"] and not info["retail"] and any("dev common key" in n for n in info["notes"]),
          "disc info notes that file names need the dev common key")


def make_wbfs(iso, path, split=300001):
    """A one-game .wbfs (512-byte sectors, 32 KiB blocks, blocks stored in reverse order,
    empty ones left out), split into .wbfs/.wbf1/... like a FAT32 copy."""
    hd_s, ws_s = 9, 15
    n = (143432 * 2) >> (ws_s - 15)
    info_len = 0x100 + 2 * n
    first = -(-((1 << hd_s) + info_len) // (1 << ws_s))
    secs = [i for i in range(-(-len(iso) // (1 << ws_s))) if any(iso[i << ws_s:(i + 1) << ws_s])]
    wlba = [0] * n
    for k, s in enumerate(reversed(secs)):
        wlba[s] = first + k
    out = bytearray((first + len(secs)) << ws_s)
    struct.pack_into(">4sIBB", out, 0, b"WBFS", len(out) >> hd_s, hd_s, ws_s)
    out[12] = 1
    out[1 << hd_s:(1 << hd_s) + 0x100] = iso[0:0x100]
    struct.pack_into(">%dH" % n, out, (1 << hd_s) + 0x100, *wlba)
    for s in secs:
        blk = iso[s << ws_s:(s + 1) << ws_s]
        out[wlba[s] << ws_s:(wlba[s] << ws_s) + len(blk)] = blk
    stem = os.path.splitext(path)[0]
    for i in range(0, len(out), split):
        with open(path if i == 0 else "%s.wbf%d" % (stem, i // split), "wb") as f:
            f.write(out[i:i + split])
    return len(secs)


def main():
    tmp = tempfile.mkdtemp(prefix="undev_retail_")
    try:
        names = []
        for pref in ("cryptography", "libcrypto"):
            try:
                names.append(aes.backend(pref)[0])
            except aes.AesUnavailable:
                pass
        if len(names) == 2:
            k, iv, d = os.urandom(16), os.urandom(16), os.urandom(0x7C00)
            a, b = aes.backend("cryptography")[1], aes.backend("libcrypto")[1]
            check(a(k, iv, d) == b(k, iv, d) and a(k, iv, a(k, iv, d, True)) == d,
                  "AES: the cryptography package and Python's own libcrypto agree")
        check(names, "AES available (%s)" % ", ".join(names))

        game = os.path.join(tmp, "game")
        tdb.make_folder(game)
        sa = db.system_area_from(os.path.join(game, "disc", "rvl.bin"))
        expected = os.path.join(tmp, "expected.rpf")
        db.write_rpf(db.make_layout(db.load_game_folder(game, system_area=sa), db.BuildSettings(keep_boot_id=True)),
                     expected)
        want = open(expected, "rb").read()

        lib = os.path.join(tmp, "lib")
        os.makedirs(os.path.join(lib, "sub"))
        ckey = bytes(range(16))
        iso_path = os.path.join(lib, "Retail Game.iso")
        iso = fake_retail_iso(game, iso_path, ckey)
        nblk = make_wbfs(iso, os.path.join(lib, "sub", "game.wbfs"))
        with open(os.path.join(lib, "installer.iso"), "wb") as f:
            f.write(os.urandom(0x9000))

        keys_a, keys_b, empty = (os.path.join(tmp, d) for d in ("keys_a", "keys_b", "empty"))
        for d in (keys_a, keys_b, empty):
            os.makedirs(d)
        otp = bytearray(0x80); otp[0x14:0x24] = bytes(16 * [0x42])
        open(os.path.join(keys_a, "otp.bin"), "wb").write(otp)                 # a wrong key
        kb = bytearray(0x400); kb[0x114:0x124] = ckey
        open(os.path.join(keys_b, "keys.bin"), "wb").write(kb)                # BootMii layout

        disc = retail.RetailDisc(iso_path)
        check(disc.retail and disc.signed == "retail" and disc.ios == 56 and disc.game_id == "RTSTZZ"
              and disc.partition == P and disc.encrypted,
              "retail disc: game partition found past the update partition, retail issuer, IOS 56")
        info = db.image_info(iso_path)
        check(info.get("retail") and info.get("signed") == "retail" and any("Convert" in n for n in info["notes"]),
              "image_info flags it as retail and suggests converting")
        try:
            disc.unlock(retail.key_files([empty]))
            check(False, "no key file is an error")
        except retail.RetailError as e:
            check("No key file found" in str(e) and "Dolphin" in str(e), "no key file: says where to put one, or Dolphin")
        try:
            disc.unlock(retail.key_files([keys_a]))
            check(False, "a wrong key is an error")
        except retail.RetailError as e:
            check("doesn't decrypt" in str(e) or "decrypts this disc" in str(e), "a wrong key is refused, by trying it")
        used = disc.unlock(retail.key_files([keys_a, keys_b]))
        check(used and used.endswith("keys.bin"), "the right key is found among several (BootMii keys.bin)")
        s = disc.summary()
        check(s["files"] == 8 and s["bytes"] > 0x20003, "summary: file count (%d) and size for the prompt" % s["files"])

        out = os.path.join(tmp, "out.rpf")
        retail.to_rpf(disc, out, sa)
        check(open(out, "rb").read() == want, ".iso -> .rpf is byte-identical to building the original folder")
        hdr = open(out, "rb").read(0x2000)
        check(b"RTSTZZ" in hdr, "the converted disc keeps the game's ID")

        folder = os.path.join(tmp, "conv")
        lay, dlf = retail.to_folder(disc, folder, sa)
        same = all(open(os.path.join(folder, "files", *r.split("/")), "rb").read() ==
                   open(os.path.join(game, "files", *r.split("/")), "rb").read()
                   for r in ("Snd/music.wav", "Snd/sfx.dat", "a_dir/x.bin", "aZ.txt", "Big.arc", "empty.bin"))
        check(same and os.path.exists(dlf), ".iso -> folder: the game's files come out unchanged, with a .dlf")
        packed = os.path.join(tmp, "from_dlf.rpf")
        db.write_rpf(db.layout_from_dlf(dlf), packed)
        check(open(packed, "rb").read() == want, ".iso -> folder + .dlf packs to the same .rpf")

        wb = os.path.join(lib, "sub", "game.wbfs")
        w = retail.WbfsImage(wb)
        check(len(w.files) > 1 and w.read(0, len(iso))[0] == iso,
              ".wbfs (split in %d files, %d blocks, reversed) reads back as the .iso" % (len(w.files), nblk))
        d2 = retail.RetailDisc(wb)
        d2.unlock([os.path.join(keys_b, "keys.bin")])
        out2 = os.path.join(tmp, "wbfs.rpf")
        retail.to_rpf(d2, out2, sa)
        check(open(out2, "rb").read() == want, ".wbfs -> .rpf is byte-identical too")

        games, _ = library.scan(lib)
        got = sorted(g["rel"].replace(os.sep, "/") for g in games)
        check(got == ["Retail Game.iso", "sub/game.wbfs"],
              "library lists Wii .iso and .wbfs, not other .iso files or .wbf1 parts")
        d = library.details(next(g for g in games if g["kind"] == ".wbfs"))
        check(d.get("retail") and d.get("game_id") == "RTSTZZ", "library details read the .wbfs header")

        ok = retail.pick_system_area(56, [("a", "new", 53), ("b", "old", 56)])
        check(ok[0] == "b" and retail.pick_system_area(30, [("a", "new", 53)])[0] == "a",
              "system area: the SDK whose IOS matches the game, else the newest")

        cli = os.path.join(tmp, "cli.rpf")
        r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "undev.py"), "convert", iso_path, cli,
                            "--key", os.path.join(keys_b, "keys.bin"),
                            "--system-area", os.path.join(game, "disc", "rvl.bin")],
                           capture_output=True, text=True)
        check(r.returncode == 0 and open(cli, "rb").read() == want, "undev.py convert writes the same .rpf")
        r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "undev.py"), "serve", iso_path],
                           capture_output=True, text=True)
        check(r.returncode != 0 and "retail-signed" in r.stderr and "convert" in r.stderr,
              "undev.py serve on a retail disc says to convert it")
        dev_rvm_checks(tmp, game, iso, keys_a)
        print("all retail conversion checks passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()

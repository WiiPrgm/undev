"""Password-protected master images (.rvm / .gcm made with makervm -e).

    python test_rvm_password.py [NDEV-FOLDER]

Without a folder: undev's reader is checked with a made-up scrambling table (open, wrong
password, right password, reads across the scrambled area's end, disc info, the library,
serving the disc ID through the drive emulator).
With your NDEV folder (holding the Revolution SDK): undev also finds the real table in the
SDK's makervm.dll, and, if the Unicorn emulator is installed (pip install unicorn), runs
makervm.dll's own code to check undev against it: its scrambling of random 256-byte units,
and its decoder (CRVMIf::Read) on a file that undev scrambled. Nothing of Nintendo's is part
of undev; makervm.dll is read from your SDK and its code only runs inside the emulator.
"""
import os, random, struct, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import undev as nt                                   # noqa: E402
import test_undev_mock as tm                         # noqa: E402
from undevlib import rvmcrypt, library               # noqa: E402
from undevlib.discbuild import image_info            # noqa: E402

ok_count = 0


def check(cond, what):
    global ok_count
    if not cond:
        raise AssertionError(what)
    ok_count += 1
    print("  ok  " + what)


def make_master(path, disc, password, table, ext_header=None):
    hdr = bytearray(ext_header or bytes(0x8000))
    hdr[rvmcrypt.FLAG] = 1
    d = bytearray(disc)
    d[:rvmcrypt.SIZE] = rvmcrypt.encrypt(bytes(d[:rvmcrypt.SIZE]), password, table)
    with open(path, "wb") as f:
        f.write(bytes(hdr) + bytes(d))


def wii_dev_disc(size=0x400000, seed=5):
    """A Wii dev disc laid out like Nintendo's tools make them: the disc header is the game
    partition's boot.bin (first 0x420 bytes), then zeros up to the partition table."""
    rnd = random.Random(seed)
    d = bytearray(rnd.getrandbits(8 * size).to_bytes(size, "little"))
    boot = bytearray(rnd.getrandbits(8 * 0x440).to_bytes(0x440, "little"))
    boot[0:6] = b"RABAZZ"
    boot[0x18:0x1C] = rvmcrypt.WII_MAGIC
    boot[0x20:0x60] = b"Padded sample".ljust(0x40, b"\0")
    boot[0x60], boot[0x61] = 1, 1                          # hashing and encryption off
    d[0:0x40000] = bytes(boot[:0x420]) + bytes(0x40000 - 0x420)
    d[0x40000:0x40028] = struct.pack(">II", 1, 0x40020 >> 2) + bytes(0x18) + struct.pack(">II", 0x50000 >> 2, 0)
    d[0x50000 + 0x2B8:0x50000 + 0x2BC] = struct.pack(">I", 0x20000 >> 2)
    d[0x70000:0x70440] = boot
    return bytes(d)


def format_checks(tmp, table, label):
    rvmcrypt.set_table(table)
    nt.RVM_PASSWORDS.clear()
    rnd = random.Random(3)
    data = bytes(rnd.getrandbits(8) for _ in range(0x3000))
    for start in (0, 0x100, 0x1F000):
        for pw in (b"", b"a", b"Secret-42", "パスワード".encode("cp932")):
            e = rvmcrypt.encrypt(data, pw, table, start)
            assert e != data and rvmcrypt.decrypt(e, pw, table, start) == data
    check(True, "%s: scrambling round-trips (any start, empty and Japanese passwords)" % label)

    path, disc = tm.big_disc(size=0x400000)
    os.unlink(path)
    rvm = os.path.join(tmp, "Protected.rvm")
    make_master(rvm, disc, b"Secret-42", table)
    try:
        nt.open_image(rvm)
        check(False, "no password must fail")
    except rvmcrypt.RvmLocked as e:
        check(e.reason == "password" and "makervm -e" in str(e), "%s: no password: says it's needed" % label)
    try:
        nt.open_image(rvm, password="nope")
        check(False, "a wrong password must fail")
    except rvmcrypt.RvmLocked as e:
        check(e.reason == "wrong", "%s: a wrong password is refused" % label)
    img = nt.open_image(rvm, password="Secret-42")
    check(img.header == 0x8000 and img.read(0, 0x400000)[0] == bytes(disc),
          "%s: the right password: the whole disc reads back as it was" % label)
    check(img.read(rvmcrypt.SIZE - 0x100, 0x200)[0] == bytes(disc[rvmcrypt.SIZE - 0x100:rvmcrypt.SIZE + 0x100]),
          "%s: a read across the end of the scrambled area" % label)

    info = image_info(rvm)
    check(info.get("locked") == "password" and "password-protected" in info["type"] and "error" in info,
          "%s: disc info before the password: locked, says why" % label)
    nt.remember_password(rvm, "Secret-42")
    info = image_info(rvm)
    check(info.get("game_id") == "RABAZZ" and any("opened with its password" in n for n in info.get("notes", [])),
          "%s: with the password remembered, disc info reads the game (RABAZZ)" % label)

    # a GameCube master, Japanese password (cp932, as makervm got it on a Japanese Windows)
    gcm = os.path.join(tmp, "Protected.gcm")
    gdisc = tm.gc_disc(size=0x80000)
    make_master(gcm, gdisc, "パスワード".encode("cp932"), table)
    check(library.disc_type(gcm) == "locked", "%s: the library lists a locked .gcm" % label)
    img = nt.open_image(gcm, password="パスワード")
    check(img.read(0, 6)[0] == b"GZZE01", "%s: .gcm with a Japanese password unlocks" % label)

    # without the password: the zero padding gives the pad away
    nt.RVM_PASSWORDS.clear()
    wdisc = wii_dev_disc()
    wrvm = os.path.join(tmp, "Padded.rvm")
    make_master(wrvm, wdisc, b"a long and secret password", table)
    img = nt.open_image(wrvm)
    check(img.unlocked_by == "padding" and img.read(0, len(wdisc))[0] == wdisc,
          "%s: a Wii master opens without its password, byte for byte (from its zero padding)" % label)
    pgcm = os.path.join(tmp, "Padded.gcm")
    make_master(pgcm, gdisc, b"another one", table)
    img = nt.open_image(pgcm)
    check(img.unlocked_by == "padding" and img.read(0, len(gdisc))[0] == bytes(gdisc),
          "%s: so does a GameCube master" % label)
    img = nt.open_image(wrvm, password="a long and secret password")
    check(img.unlocked_by == "password", "%s: a password that's given is still used first" % label)
    info = image_info(wrvm)
    check(info.get("game_id") == "RABAZZ" and any("without the password" in n for n in info.get("notes", [])),
          "%s: disc info says it was opened without the password" % label)
    # without makervm.dll: a Wii disc header is rebuilt from the game partition
    rvmcrypt.set_table(False)
    img = nt.open_image(wrvm)
    check(img.unlocked_by == "rebuilt" and img.read(0, len(wdisc))[0] == wdisc,
          "%s: without makervm.dll, the Wii disc header is rebuilt from the partition (here exactly)" % label)
    try:
        nt.open_image(pgcm)
        check(False, "a GameCube master without makervm.dll must fail")
    except rvmcrypt.RvmLocked as e:
        check(e.reason == "table" and "makervm.dll" in str(e),
              "%s: a GameCube master without makervm.dll says it needs it" % label)
    rvmcrypt.set_table(table)
    nt.remember_password(rvm, "Secret-42")

    # serving: the console reads the unscrambled disc ID
    fake = tm.FakeDIBridge()
    di = nt.DIBridge(fake)
    di.open()
    emu = nt.DriveEmulator(di, nt.open_image(rvm), loaded=True, out=lambda *a: None)
    emu.start()
    fake.console_reset(); tm.run_until_idle(emu)
    fake.console_command(tm.cmd(0xA8, 0, 0x20, 0x40)); tm.run_until_idle(emu)
    check(fake.take(0x20) == bytes(disc[:0x20]), "%s: served: the console reads the real disc ID" % label)
    found = sorted(os.path.basename(g["path"]) for g in library.scan(tmp)[0])
    check("Protected.rvm" in found and "Protected.gcm" in found, "%s: the library lists both" % label)
    return rvm


def makervm_checks(dll_path, table, tmp):
    """Run makervm.dll's own code (in Unicorn) against undev."""
    try:
        from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE
        from unicorn.x86_const import UC_X86_REG_ESP, UC_X86_REG_ECX, UC_X86_REG_EAX, UC_X86_REG_EIP
    except ImportError:
        print("  --  skipped running makervm.dll's code (pip install unicorn)")
        return
    import test_odem_diff as tod
    base = 0x10000000
    dll = open(dll_path, "rb").read()
    secs, size = tod.load_pe(dll, base)
    uc = Uc(UC_ARCH_X86, UC_MODE_32)
    uc.mem_map(base, (size + 0xFFF) & ~0xFFF)
    for va, b in secs:
        uc.mem_write(va, b)
    # find the unit functions and Read by their exports
    pe_off = struct.unpack_from("<I", dll, 0x3C)[0]
    exp_rva = struct.unpack_from("<I", dll, pe_off + 24 + 96)[0]
    w32 = lambda a, v: uc.mem_write(a, struct.pack("<I", v & 0xFFFFFFFF))     # noqa: E731
    r32 = lambda a: struct.unpack("<I", uc.mem_read(a, 4))[0]                 # noqa: E731
    nnames, fn_rva, nm_rva, ord_rva = (r32(base + exp_rva + o) for o in (0x18, 0x1C, 0x20, 0x24))
    exports = {}
    for i in range(nnames):
        nm = bytes(uc.mem_read(base + r32(base + nm_rva + 4 * i), 80)).split(b"\0")[0].decode()
        o = struct.unpack("<H", uc.mem_read(base + ord_rva + 2 * i, 2))[0]
        exports[nm] = base + r32(base + fn_rva + 4 * o)
    read_fn = exports["?Read@CRVMIf@@QAEHPAXP6GHW4RVM_TYPE@@KKPAE0@Z0PBDH@Z"]
    M = 0x00200000
    uc.mem_map(M, 0x00400000)
    uc.mem_map(0x70000000, 0x1000)
    uc.mem_map(0x7FFF0000, 0x1000)
    STACK, OBJ, FILE, PWA, CTX = M + 0x0F0000, M + 0x0F1000, M + 0x0F2000, M + 0x0F3000, M + 0x0F4000
    BUF, HDR, WORK = M + 0x100000, M + 0x200000, M + 0x210000
    CB, READFILE = 0x70000000, 0x70000010
    # its ReadFile import slot: find the IAT entry that names ReadFile
    imp_rva = struct.unpack_from("<I", dll, pe_off + 24 + 104)[0]
    k = 0
    while True:
        oft, _, _, name_rva, ft = (r32(base + imp_rva + 20 * k + 4 * j) for j in range(5))
        if not name_rva:
            break
        j = 0
        while True:
            hint = r32(base + (oft or ft) + 4 * j)
            if not hint:
                break
            if not hint & 0x80000000:
                nm = bytes(uc.mem_read(base + hint + 2, 40)).split(b"\0")[0]
                if nm == b"ReadFile":
                    w32(base + ft + 4 * j, READFILE)
            j += 1
        k += 1

    state = {}

    def hook(uc, addr, sz, _):
        esp = uc.reg_read(UC_X86_REG_ESP)
        ret = r32(esp)
        a = lambda n: r32(esp + 4 + 4 * n)                                     # noqa: E731
        if addr == READFILE:
            n = a(2)
            d = state["file"][state["pos"]:state["pos"] + n]
            state["pos"] += len(d)
            uc.mem_write(a(1), d)
            w32(a(3), len(d))
        else:
            blk, nb, buf = a(1), a(2), a(3)
            state["out"][blk * 0x8000:(blk + nb) * 0x8000] = uc.mem_read(buf, nb * 0x8000)
        uc.reg_write(UC_X86_REG_EAX, 1)
        uc.reg_write(UC_X86_REG_ESP, esp + 4 + 20)
        uc.reg_write(UC_X86_REG_EIP, ret)
    for x in (CB, READFILE):
        uc.hook_add(UC_HOOK_CODE, hook, None, begin=x, end=x)

    def native_decode(rvm_bytes, pw):
        state.update(file=rvm_bytes, pos=0, out=bytearray(len(rvm_bytes)))
        w32(OBJ + 0x14, 2); w32(OBJ + 0x18, BUF); w32(OBJ + 0x24, HDR); w32(OBJ + 0x2c, WORK); w32(OBJ + 0x6c, 0)
        w32(FILE, 0x1234); w32(FILE + 4, 0x80000000); w32(FILE + 8, len(rvm_bytes)); w32(FILE + 12, 0)
        uc.mem_write(PWA, pw + b"\0")
        esp = STACK
        for v in reversed((FILE, CB, CTX, PWA, 1)):
            esp -= 4
            w32(esp, v)
        esp -= 4
        w32(esp, 0x7FFF0000)
        uc.reg_write(UC_X86_REG_ESP, esp)
        uc.reg_write(UC_X86_REG_ECX, OBJ)
        uc.emu_start(read_fn, 0x7FFF0000, count=100_000_000)
        return uc.reg_read(UC_X86_REG_EAX), bytes(state["out"])

    rnd = random.Random(9)
    for pw in (b"Secret-42", b"", "パスワード".encode("cp932")):
        disc = bytes(rnd.getrandbits(8) for _ in range(0x50000))
        p = os.path.join(tmp, "n.rvm")
        make_master(p, disc, pw, table)
        rc, out = native_decode(open(p, "rb").read(), pw)
        assert rc == 1 and out[rvmcrypt.FLAG] == 0 and out[0x8000:] == disc, pw
    check(True, "makervm.dll's own decoder (run in Unicorn) unscrambles files undev scrambled, "
                "with three kinds of password")


def main():
    import shutil
    tmp = tempfile.mkdtemp(prefix="undev_rvm_")
    tm.install_usb_stub()
    try:
        rnd = random.Random(1)
        fake = list(range(256))
        rnd.shuffle(fake)
        format_checks(tmp, bytes(fake), "made-up table")
        folder = sys.argv[1] if len(sys.argv) > 1 else None
        if folder:
            rvmcrypt.set_table(None)
            from undevlib.ndevinfo import find_sdks
            sdks = find_sdks([folder, os.path.dirname(folder)])
            dll = next((os.path.join(r, "X86", "bin", "makervm.dll") for r in sdks
                        if os.path.isfile(os.path.join(r, "X86", "bin", "makervm.dll"))), None)
            table = rvmcrypt.find_table([folder])
            if not table or not dll:
                print("  --  no Revolution SDK with makervm.dll under %s: the real-table checks are skipped" % folder)
            else:
                check(True, "found makervm.dll's table in %s (it matches the expected SHA-256)" % os.path.relpath(dll, folder))
                sub = os.path.join(tmp, "real")
                os.makedirs(sub)
                rvm = format_checks(sub, table, "real table")
                env = dict(os.environ, REVOLUTION_SDK_ROOT=os.path.dirname(os.path.dirname(os.path.dirname(dll))))
                r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "undev.py"), "inspect", rvm,
                                    "--password", "Secret-42"], capture_output=True, text=True, env=env)
                check(r.returncode == 0 and "RABAZZ" in r.stdout and "unlocked with the password" in r.stdout,
                      "undev.py inspect --password unlocks it")
                r2 = subprocess.run([sys.executable, "-I", os.path.join(HERE, "undev.py"), "inspect",
                                     os.path.join(sub, "Padded.rvm")], capture_output=True, text=True, env=env)
                check(r2.returncode == 0 and "unlocked without the password" in r2.stdout,
                      "undev.py inspect opens a padded master with no password")
                r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "undev.py"), "inspect", rvm],
                                   capture_output=True, text=True, env=env)
                check(r.returncode != 0 and "--password" in r.stderr, "without --password, inspect says to give one")
                makervm_checks(dll, table, sub)
        print("all password-protected master checks passed (%d)" % ok_count)
    finally:
        rvmcrypt.set_table(None)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()

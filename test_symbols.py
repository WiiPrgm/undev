"""Function names in crash dumps (undevlib/symbols.py, undev.py symbolize / console --map).

python3 test_symbols.py

Reads made-up symbols in each format undev understands (a CodeWarrior .map with and without
the file-offset column, a GNU ld .map, an ELF built here), demangles CodeWarrior C++ names,
and names the addresses in a crash dump laid out the way the Revolution SDK's OS library
prints one (context dump, the faulting instruction, the stack trace), all at once and as
live output arriving in pieces. It also finds a .map next to a disc and one inside a
disc's file system, and runs undev.py symbolize. Needs no NDEV and no Nintendo files.
"""
import os
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import test_undev_mock as tm       # noqa: E402
tm.install_usb_stub()
import undev                       # noqa: E402
import test_discbuild as td        # noqa: E402
from undevlib import discbuild as db, symbols as S   # noqa: E402

PASSED = []


def check(cond, what):
    if not cond:
        print("FAIL " + what)
        sys.exit(1)
    PASSED.append(what)
    print("  ok  " + what)


CW_MAP = """Link map of __start

.init section layout
  Starting        Virtual  File
  address  Size   address  offset
  ---------------------------------
  00000000 000144 80004000 00000100  1 .init \tos.a __start.c
  00000000 0000ec 80004000 00000100  4 __start \tos.a __start.c

.text section layout
  Starting        Virtual  File
  address  Size   address  offset
  ---------------------------------
  00000000 0000a4 80006a00 00002b00  4 Draw__4GameFv \tgame.o
  000000a4 000030 80006aa4 00002ba4  4 main \tmain.o
  000000d4 000020 80006ad4 00002bd4  4 Update__Q23nw45SceneFfPCc \tscene.o
  UNUSED   000058 ........ OSInitFastCast os.a OSFastCast.c

.data section layout
  Starting        Virtual  File
  address  Size   address  offset
  ---------------------------------
  00000000 000100 80300000 00100000  4 gGame \tgame.o
"""

CW_MAP_OLD = """.text section layout
  Starting        Virtual
  address  Size   address
  -----------------------
  00000000 0000a4 80006a00  4 Draw__4GameFv \tgame.o
  000000a4 000030 80006aa4  4 main \tmain.o
"""

GNU_MAP = """Memory Configuration

Linker script and memory map

.init           0x80004000      0x100
 .init          0x80004000      0x100 /opt/devkitpro/crt0.o
                0x80004000                _start

.text           0x80006a00      0x200
 .text          0x80006a00       0xa4 game.o
                0x80006a00                drawFrame
 .text          0x80006aa4       0x30 main.o
                0x80006aa4                main
"""

CRASH = """OSPanic: something went wrong
------------------------- Context 0x80412340 -------------------------
r0   = 0x80006a10 (-2147456496)  r16  = 0x00000000 (             0)
r1   = 0x80412300 (-2143214848)  r17  = 0x00000000 (             0)
LR   = 0x80006ab0                   CR   = 0x24000088
SRR0 = 0x80006a20                   SRR1 = 0x0000b032
DSISR = 0x40000000                   DAR  = 0x00000000
Instruction at 0x80006a20 (read from SRR0) attempted to access invalid address 0x0 (read from DAR)

Address:      Back Chain    LR Save
0x80412300:   0x80412320    0x80006ac0
0x80412320:   0x80412340    0x80004040
0x80412340:   0xffffffff    0x00000000
"""


def make_elf(path):
    """A small big-endian 32-bit ELF with a .text section and a symbol table."""
    strtab = b"\0Draw__4GameFv\0main\0gData\0"
    shstr = b"\0.text\0.data\0.symtab\0.strtab\0.shstrtab\0"
    syms = b"\0" * 16
    syms += struct.pack(">IIIBBH", 1, 0x80006A00, 0xA4, 0x12, 0, 1)      # FUNC global, .text
    syms += struct.pack(">IIIBBH", 15, 0x80006AA4, 0x30, 0x12, 0, 1)
    syms += struct.pack(">IIIBBH", 20, 0x80300000, 0x100, 0x11, 0, 2)    # OBJECT, .data
    body = bytearray(0x34)
    off_sym = len(body); body += syms
    off_str = len(body); body += strtab
    off_shs = len(body); body += shstr
    while len(body) % 4:
        body += b"\0"
    shoff = len(body)
    secs = [(0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
            (1, 1, 6, 0x80006A00, 0, 0x100, 0, 0, 4, 0),          # .text: PROGBITS, AX
            (7, 1, 3, 0x80300000, 0, 0x100, 0, 0, 4, 0),          # .data
            (13, 2, 0, 0, off_sym, len(syms), 4, 1, 4, 16),       # .symtab -> .strtab
            (21, 3, 0, 0, off_str, len(strtab), 0, 0, 1, 0),
            (29, 3, 0, 0, off_shs, len(shstr), 0, 0, 1, 0)]
    for sh in secs:
        body += struct.pack(">IIIIIIIIII", *sh)
    body[0:16] = b"\x7fELF\x01\x02\x01" + b"\0" * 9
    struct.pack_into(">HHIIIIIHHHHHH", body, 16, 2, 20, 1, 0x80004000, 0, shoff, 0, 0x34, 0, 0, 40, len(secs), 5)
    open(path, "wb").write(body)


def main():
    tmp = tempfile.mkdtemp(prefix="undev_symbols_")
    try:
        names = {"Draw__4GameFv": "Game::Draw()", "__ct__4GameFi": "Game::Game(int)", "__dt__4GameFv": "Game::~Game()",
                 "Update__Q23nw45SceneFfPCc": "nw4::Scene::Update(float, const char*)",
                 "Get__4GameCFv": "Game::Get() const", "__as__3VecFRC3Vec": "Vec::operator=(const Vec&)",
                 "cb__FPFi_v": "cb(void (*)(int))", "fill__FA4_i": "fill(int[4])", "OSReport": "OSReport",
                 "__start": "__start", "weird__": "weird__"}
        check(all(S.demangle(k) == v for k, v in names.items()), "CodeWarrior C++ names: classes, namespaces, "
              "constructors, operators, const, pointers and function pointers; plain C names stay as they are")
        maps = {}
        for name, text in (("cw.map", CW_MAP), ("cw_old.map", CW_MAP_OLD), ("gnu.map", GNU_MAP)):
            p = os.path.join(tmp, name)
            open(p, "w").write(text)
            maps[name] = S.load(p)
        make_elf(os.path.join(tmp, "game.elf"))
        maps["game.elf"] = S.load(os.path.join(tmp, "game.elf"))
        cw = maps["cw.map"]
        check(cw.describe(0x80006A20) == "Game::Draw()+0x20 (game.o)" and cw.describe(0x80006AA4) == "main (main.o)"
              and cw.describe(0x80004040) == "__start+0x40 (os.a __start.c)" and cw.lookup(0x80006AF4) is None
              and cw.describe(0x80300010, functions_only=True) is None and cw.describe(0x80300010) == "gGame+0x10 (game.o)",
              "a CodeWarrior map: functions with their objects, nothing past the last one, data kept apart")
        check(maps["cw_old.map"].describe(0x80006AB0) == "main+0xc (main.o)", "an older CodeWarrior map (no "
                                                                               "file-offset column)")
        check(maps["gnu.map"].describe(0x80006A20) == "drawFrame+0x20 (game.o)"
              and maps["gnu.map"].describe(0x80004010) == "_start+0x10 (crt0.o)", "a GNU ld map (devkitPPC)")
        e = maps["game.elf"]
        check(e.describe(0x80006A20) == "Game::Draw()+0x20" and e.describe(0x80006AD0) == "main+0x2c"
              and e.describe(0x80300004, functions_only=True) is None, "an ELF's symbol table")

        out = S.annotate(CRASH, cw)
        lines = out.splitlines()
        want = {"LR   = 0x80006ab0": "LR: main+0xc (main.o)",
                "SRR0 = 0x80006a20": "SRR0: Game::Draw()+0x20 (game.o)",
                "Instruction at 0x80006a20": "at: Game::Draw()+0x20 (game.o)",
                "0x80412300:   0x80412320    0x80006ac0": "<- main+0x1c (main.o)",
                "0x80412320:   0x80412340    0x80004040": "<- __start+0x40 (os.a __start.c)",
                "r0   = 0x80006a10": "r0: Game::Draw()+0x10 (game.o)"}
        ok = all(any(l.startswith(k) and v in l for l in lines) for k, v in want.items())
        quiet = [l for l in lines if l.startswith(("r1 ", "DSISR", "0x80412340:", "Address:", "-----"))]
        check(ok and all("<-" not in l for l in quiet),
              "a crash dump in the SDK's layout: LR, SRR0, the faulting instruction, each stack frame and a register "
              "holding a function get names; data pointers and the rest stay as they were")
        a = S.Annotator(cw)
        live = "".join(a.feed(CRASH[i:i + 7], separate=True) for i in range(0, len(CRASH), 7))
        check(live.replace("\n        <- ", "   <- ") == out and live.startswith(CRASH[:7]),
              "live output arriving in pieces: text passes straight through, names follow each finished line")

        # finding symbols for a disc
        root = os.path.join(tmp, "game")
        td.make_folder(root)
        open(os.path.join(root, "files", "game.map"), "w").write(CW_MAP)
        lay = db.make_layout(db.load_game_folder(root), db.BuildSettings(keep_boot_id=True, outer=False))
        rpf = os.path.join(tmp, "disc", "Game.rpf")
        os.makedirs(os.path.dirname(rpf))
        db.write_rpf(lay, rpf)
        syms, where = undev.symbols_for_disc(rpf)
        check(syms is not None and "game.map (on the disc)" in where and syms.describe(0x80006A20).startswith(
            "Game::Draw()"), "a .map inside the disc's file system is found")
        shutil.copy(os.path.join(tmp, "gnu.map"), os.path.join(tmp, "disc", "Game.map"))
        syms, where = undev.symbols_for_disc(rpf)
        check(where.endswith("Game.map") and syms.describe(0x80006A20).startswith("drawFrame"),
              "a .map next to the disc, with the disc's name, comes first")

        crash = os.path.join(tmp, "crash.txt")
        open(crash, "w").write(CRASH)
        env = dict(os.environ, PYTHONPATH=HERE)
        r = subprocess.run([sys.executable, os.path.join(HERE, "undev.py"), "symbolize", crash, "--map",
                            os.path.join(tmp, "cw.map")], capture_output=True, text=True, env=env, cwd=tmp, timeout=60)
        check(r.returncode == 0 and r.stdout == out, "undev.py symbolize crash.txt --map game.map")
        r = subprocess.run([sys.executable, os.path.join(HERE, "undev.py"), "symbolize", crash, "--disc", rpf],
                           capture_output=True, text=True, env=env, cwd=tmp, timeout=60)
        check(r.returncode == 0 and "drawFrame+0x20" in r.stdout, "undev.py symbolize --disc finds them itself")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("all symbol checks passed (%d)" % len(PASSED))


if __name__ == "__main__":
    main()

# undev

An open host-side tool for the Nintendo NDEV (Wii development unit). It replaces
Nintendo's Windows-only drivers, ODEM disc emulator and disc tools with Python and
libusb, so the NDEV can be driven from Windows or Linux.

**Status:** tested on Windows 10. undev boots the NDEV and runs a game from a `.rpf`.
Linux support is written but not yet tested on hardware. Everything comes from reverse
engineering Nintendo's NDEV software package.

The NDEV boots with two of its three USB ports connected: **DI TO USB** (disc drive)
and **Mr. EXI** (EXI FPGA and reset). **EXI TO USB** is optional; it carries debug
output.

## The window

`python undev.py` (no command) opens undev's window. On start it boots the NDEV; if the
NDEV is still off it keeps looking for 30 seconds, and the **Connect** button in the
sidebar does the same later.

| Page | What it does |
| --- | --- |
| NDEV | The three USB chips, both FPGAs, serial number, hardware revision; Boot, Reload FPGAs, Reset console |
| Game library | Every .rpf, .rvm, .dlf, Wii .iso/.wbfs and GameCube .iso/.gcm in the games folder and its subfolders, with title, game ID, signing and IOS, when it was last served, and a filter; serve, unpack, build or show a game. Extracted games without a .dlf yet are listed so they can be built, and retail discs offer to convert (see Retail discs) |
| Disc drive | Serve a disc from the library (or any file with Browse…, including .iso/.gcm/.wbfs); live reads, read speed and the file being read; drive controls: eject/load, change disc, disc errors, pause, real drive speed (see below) |
| Disc access monitor | Every read, seek and audio-stream block while a disc is served: the file it's in, the offset in that file, how long it took, whether it came from the read-ahead cache, and the error if it failed; a per-file summary (reads, data, first and last read); a map of where on the disc the reads go; a filter; Export CSV… (see below) |
| Debug output | The console's OSReport text, through EXI TO USB or a serial port (experimental, see below) |
| Make DLF / RPF | Build a disc from a game folder, unpack an .rpf into an editable folder, pack a .dlf into an .rpf |
| NDEV software | What undev reads from the NDEV folder: package and change log, driver versions, firmware, the NDEV tools' versions and default settings (read from inside the installer), the Revolution SDK, and an installed copy's settings on Windows |
| Settings | Folders, key files (Wii and dev common key, read from your own files), DI FPGA bitstream, boot on start, reset after loading |
| Log | Everything undev did |

The sidebar also has a **proposed** page (network hub). It's a mockup with sample data, so you can approve or reject
the idea; `--no-mockups` or Settings hides it.

Options: `--no-connect` (don't boot on start), `--no-elevate` (Windows: don't ask for
administrator rights), `--no-mockups`.

### Simple window

`python undev.py simple` (or double-click `undev-simple.pyw` on Windows) opens a
smaller window with only what Nintendo's ODEM offers, and no game library: nothing is
scanned. It boots the NDEV on start like the full window, then:

- **Open…** picks a disc (.rpf, .dlf, .rvm, .gcm, .iso, .wbfs); the last ten are in the
  list next to it. Opening a disc while one is loaded changes it like a real disc change.
- **Load** puts the disc in the drive (starts the emulator); **Stop** takes it out.
- The status shows ODEM's words: READY, EJECT, LOADING, REMOVING, PAUSE.
- **Eject**, **Pause**, **Reset** (hardware reset) and **Console reset**, as in ODEM.
- **Retry error emulation**, **Fatal error emulation** and **Transfer-rate emulation**.
- The log, with **Clear** and **Save…**.

It shares the full window's settings (NDEV folder, DI FPGA bitstream) and drive code,
so streaming audio and GameCube discs work the same. Retail discs need converting in the
full window or with `undev.py convert` first. Console reset does what ODEM's does (holds
bit 5 of Mr. EXI's control register low for 0.3 s; `undev.py reset --console` too); it
hasn't been tried with undev on hardware yet.

## Requirements

- Python 3.8+
- `pip install pyusb libusb-package PySide6` (libusb-package supplies the libusb
  library; PySide6 is only needed for the window)
- Your own copy of Nintendo's NDEV package (NDEV-20100303). undev reads the firmware
  out of its driver files and checks it against known checksums. **No Nintendo files
  are part of undev**; keep them out of the repository.
- Optional: the Revolution SDK, for its `rvl.bin` when building discs (see below).
- Only for converting retail discs: the Wii common key from your own files (see Retail
  discs). AES comes from the `cryptography` package if it's installed, otherwise from the
  OpenSSL library Python already ships with, so nothing extra is needed.

## Folder layout

Keep everything in one folder:

```
undev\
  undev.py
  undevlib\  undevgui\
  NDEV-20100303\      <- your copy of Nintendo's NDEV package (firmware comes from here)
  RVL_SDK-...\        <- optional: the Revolution SDK
  game.rpf            <- your disc images
```

- **Firmware:** undev searches its own folder (and `NDEV-*` folders inside it), then the
  folder above it. `--drivers FOLDER`, `UNDEV_DRIVERS` or Settings point elsewhere.
- **Games:** one games folder, undev's own folder unless you pick another (Game library →
  Change folder…, Settings, `--games` or `UNDEV_GAMES`). undev looks through its subfolders
  too, skipping Nintendo's NDEV package and SDK and the `sys/`, `files/` and `disc/` folders
  inside unpacked games. `serve game.rpf` finds the disc by name anywhere in there; a full
  path always works.
- **SDK:** `REVOLUTION_SDK_ROOT`, or an `*SDK*` folder next to undev.py.

## Setup

- **Windows:** nothing to install. undev uses Windows' built-in WinUSB driver. Windows
  drops a hand-assigned WinUSB driver every time a USB chip reconnects (at power-on, and
  again after its program loads), so undev puts it back each time; that needs
  administrator rights, so the window (and `init`) asks for them once when it starts.
  `python undev.py setup` assigns WinUSB without loading anything; `setup --remove`
  undoes it.
- **Linux:** `sudo python3 undev.py setup` installs a udev rule
  (`/etc/udev/rules.d/99-undev-ndev.rules`) so undev runs without root.
- **macOS:** nothing to do.

## Commands

```
python undev.py init                        boot the NDEV
python undev.py serve game.rpf --reset      emulate the disc drive (.rpf .dlf .rvm .gcm .iso .wbfs)
    [--swap disc2.rpf] [--real-speed]       keys while serving: E eject/load, S change disc, P pause,
                                            R/F/N retry/fatal/no disc errors, T real speed, H help
python undev.py list | info | reset
python undev.py inspect game.rpf --verify
python undev.py build FOLDER out.rpf        make a disc from sys/ + files/ (or out.dlf)
python undev.py unpack game.rpf FOLDER      editable game folder, plus a .dlf that serves it
python undev.py pack game.dlf out.rpf       one file from a .dlf set
python undev.py convert game.iso [--dlf]    retail disc (.iso, .wbfs) -> dev .rpf, or a folder + .dlf
python undev.py ndev-info                   what undev reads from the NDEV folder and SDK
python undev.py console                     the console's debug output (OSReport)
python undev.py games                       the discs in the games folder and its subfolders
```

`build` options: `--id`, `--title`, `--dual-layer`, `--inner`, `--absolute` (.dlf paths
for Nintendo's ODEM), `--system-area FILE` (an SDK rvl.bin, .rpf or .rcf).

## Disc formats

Nintendo's pipeline is `.ddf` (settings) → `NdevMakeDlf` → `.dlf` + `.dsf` + `.rcf`,
served by ODEM; `rdpack` packs that into one `.rpf`; `makemaster` turns it into an
`.rvm` for RVT-R discs. undev's builder follows the same rules, and rebuilding
Nintendo's own `.rpf` files with it gives **byte-identical** output.

- **`.rcf`**: raw disc bytes 0 – 0x840000: a disc header (game ID, title, hashing and
  encryption turned off) followed by the SDK's `rvl.bin` (partition table, update
  partition, and the game partition's header).
- **`.dsf`**: the start of the game partition: boot.bin, bi2, apploader, DOL, FST.
- **`.dlf`**: text (CRLF): `v2.00`, `RVL_CONFIG_FILE,"x.rcf"`, then
  `0x<16 hex digits>,"file"` lines (offsets in the partition's data; the `.dsf` at 0),
  and a last `0x<end>,""` line. undev writes relative paths unless asked for absolute.
- **`.rpf`**: all of the above in one file. Header (little-endian): magic `0xE0F92B6A`,
  table offset `0x20`, `0x20`, entry count N, data base `0x20 + 24 × N`; entries
  `{u64 partition offset, u64 data offset, u64 length}`; the `.rcf` bytes, then the
  `.dsf`, then each file, back to back. The last entry is an end marker
  (`end, data size, 0x840000 + end`).
- **Layout rules:** files in FST order (names sorted by their upper-case form, so `_`
  comes after letters), each on a 4-byte boundary or a 32 KiB one for `[LbaAlign]`
  patterns (`*.adp *.wav *.pcm *.dat *.hvqm`), packed backwards from the outer edge so
  the last one ends 0x20 before `FSTuserEnd` (0x100000000 single layer, 0x1DC000000
  dual). boot.bin's 0x430 = `FSTEndAddress − FST size rounded up to 0x20`; 0x434/0x438
  hold the system area's size rounded to 32 KiB and where it would sit at the end of
  the user area.
- **`.rvm`/`.gcm`**: master images; served after their 0x8000-byte header, like ODEM.
  undev checks where the disc header actually is, so a raw `.gcm` (what Dolphin and
  most dumpers write) is served from its first byte instead.
- **Password-protected `.rvm`/`.gcm`** (made with `makervm -e <password>`): undev serves
  them like any other, usually without the password. ODEM can't: it sends the scrambled
  bytes. makervm scrambles only the first 128 KiB of the disc, in 256-byte units, with a
  256-byte XOR pad made from the password and a table inside the SDK's makervm.dll. The
  pad is the same for every unit, and that area nearly always has a unit of zero padding
  (on a Wii disc, everything after the 0x440-byte disc header is zeros), so undev works
  the pad out from it and checks that it turns the start into a disc header. Without
  makervm.dll, a Wii disc header is rebuilt from the game partition's boot.bin (the
  partition isn't scrambled). Only if both fail does undev ask for the password (the window
  prompts; on the command line `serve` and `inspect` take `--password`; passwords are kept
  for the session only, never saved). The table is read from makervm.dll in your
  Revolution SDK (next to undev, in the NDEV folder, or wherever `REVOLUTION_SDK_ROOT`
  points), so nothing of Nintendo's is part of undev; disc info says how a master was
  opened.

### GameCube discs

The NDEV plays GameCube discs: its System Menu reads the disc ID, sees the GameCube
magic, sets up streaming audio if the disc asks for it, and boots the BC title, which
starts MIOS from the console's NAND (the official `NdevMakeDlf` has a `Mode=GC` for
this too). undev serves GameCube `.iso` and `.gcm` images as they are, lists them in the
library, and shows whether a disc uses audio streaming.

### Streaming audio

GameCube games (and a few Wii games) can stream music straight off the disc. undev
does what ODEM does: on the console's AudioStream command it reads the stream 32 KiB at
a time, decodes the disc's ADPCM to 16-bit stereo PCM and writes it to the DI bridge's
audio FIFO, keeping the buffer topped up to the size the console set (AudioBufferConfig)
and moving on to the next stream when one ends, or stopping if the console said "stop at
the end". RequestAudioStatus reports what ODEM reports (playing, current address, the
next stream's start and length, and 0x311 / 0x563 after a stream stops on a disc error or
the end of the disc). Eject, disc errors and pause apply to streams as they do to reads.
ODEM's quirks are kept, with one exception: undev doesn't let the buffer grow without end
if the console's FIFO reports more data than the buffer size (ODEM's unsigned arithmetic
would). The Disc drive page shows "streaming audio" while a stream plays.

### Signing

No re-signing is ever needed for these formats. The SDK's `rvl.bin` already carries a
dev-signed ticket and TMD with a generic title ID (`00010000-0000`), and Nintendo's
tools copy it unchanged into every disc; only the disc header and the partition's
contents change, and with hashing off nothing covers those. The IOS a game runs under
comes from that TMD (SDK 3.2's names IOS 53). `.rvm` files from `makemaster` are
already dev-signed (and encrypted) for development hardware, so they're served as they
are. undev shows a disc's signing in the library and on the Disc drive page.
Password-protected `.rvm` files (`makemaster -p`) aren't supported.

### Retail discs

A retail disc (.iso, or .wbfs from a USB loader, split .wbf1… parts included) is signed
for retail consoles and encrypted with Nintendo's retail common key, so the NDEV can't
boot it. When you serve one, undev offers to **rebuild it as a dev disc** instead: it
decrypts the game partition, takes out the game's files and lays them on the dev-signed
system area from your SDK, exactly like building any game folder. Nothing is re-signed,
and the original image isn't changed. Choose:

- **.rpf**: one file, written straight from the image (nothing extracted), or
- **folder + .dlf**: the game's `sys/` and `files/` to change or add to, plus a .dlf.

undev picks the SDK whose `rvl.bin` boots the same IOS as the game, else the newest, and
says when they differ (most games still run). Dual-layer games get a dual-layer layout.

The common key isn't part of undev. It's read from your own **keys.bin** (BootMii NAND
backup), **otp.bin**, or a 16-byte **common-key.bin**, found next to the disc, in the
games folder or undev's folder, or set in Settings / `--key`. A key is only used if it
actually decrypts the disc. Without one, Dolphin can extract the disc instead (Properties,
Filesystem, Extract Entire Disc) into the games folder; the library then lists it as a
game folder ready to build. Other formats (.rvz, .wia, .ciso): convert them to .iso in
Dolphin first.

## Drive controls

For testing how a game handles the disc, the Disc drive page (and keys in `serve`) do
what Nintendo's ODEM does, with its timings and error codes. Every drive error undev
returns to the console is logged by name, e.g. `drive error 052100 (Read at 0x1F0000000,
0x8000 bytes): logical block address out of range`, with repeats collapsed.

- **Eject / Load**: the cover takes 2 seconds to open or close. While it's open, reads
  fail with *medium not present*; ejecting during a read stops it with *operator medium
  removal request*. After it closes, reads fail with *medium may have changed* until the
  console resets the drive and reads the disc ID again, as a real drive behaves.
- **Change disc**: ejects, puts another disc in and closes the cover (two-disc games,
  wrong-disc screens). On the command line, list the other discs with `--swap` and press S.
- **Disc errors**: *Retry* fails every read with *unrecovered read error* (the kind a
  game retries); *Fatal* fails reads and seeks with *motor stopped* (the "can't read the
  disc" error). Off again when serving stops.
- **Pause reads**: the console's reads wait until it's switched off (a stalled drive).
- **Real drive speed**: reads take as long as on a real drive: 3 MiB/s plus seek time
  (about 40 ms per GB the head travels, 186 ms across a single-layer disc), ODEM's
  transfer-rate model. It only slows undev down if undev is faster than that: the Data
  sent tile shows undev's own read speed. As in ODEM, the head position is only tracked
  while this is on.

### Read-ahead cache

undev keeps ODEM's read-ahead cache: a 1 MiB ring of 32 KiB disc blocks. A read takes
what the ring already holds and reads the rest from the disc image a block at a time;
while the console is idle after a read that stopped part-way through a block, the drive
reads ahead until the ring is full. Like ODEM:

- Data sent from the cache isn't held by **Pause** and isn't failed by an open cover; those
  only apply when the drive has to read the disc. **Retry** errors empty the cache, so every
  read still fails.
- A read that ends exactly at the end of the cached data doesn't start a read-ahead (an
  ODEM quirk: Wii games mostly read whole 32 KiB clusters, so they rarely trigger it).
- A drive reset, the Offset command and a disc change empty it.

The Disc access monitor shows which reads came from the cache.

### Disc access monitor

While a disc is served, the monitor page lists every read as the console makes it, with
the file it falls in (or boot.bin, the apploader, main.dol, the FST, the disc header…),
the offset inside that file, how long it took, and whether it came from the cache. The
Files tab adds it up per file (sortable), the map shows where on the disc the reads go
(long empty stretches are left out, so a dev disc's system area and its files both show;
hover for the file at a spot), and Export CSV… saves the whole list. It starts afresh each
time a disc is served; Freeze view stops the display without losing reads.

File names work on .rpf, .dlf, GameCube discs and on .rvm and .iso dev discs, hashed or
not. A dev disc whose game partition is encrypted (makedevpart can make one, and an .rvm
built from it stays encrypted) serves as it is, since the console decrypts it, but its file
names need the dev common key. undev reads it from your own files, never from the repo:
`debug_common_key.bin`, either the 16-byte key or keys.bin from a BootMii backup of your
NDEV's NAND renamed (undev tells them apart by size), next to the disc, in the games folder
or in undev's folder, or chosen under Settings → Dev common key. It only decrypts the few
blocks that hold the file table, when a disc is opened. A key is only used if it actually
decrypts the disc, so a Wii's keys.bin and an NDEV's can sit side by side.

## Debug output (experimental)

How a dev console prints, from Nintendo's SDK (`euart.a`, `uterm`):

- `OSReport` → `vprintf` → `WriteUARTN` in the **EUART** library, which talks to
  **EXI channel 0, device 1** (an EXI FPGA function): `0xB0000000` ← `0xF2`, `0xF3` at
  init; `0x30000100` reads the 32-byte TX FIFO's fill level (top byte); when it's empty,
  `0xB0000100` is followed by up to 32 one-byte transfers (`char << 24`). `\n` is sent as
  `\r`.
- Nintendo read it as a plain serial port: `uterm com X` opens the NDEV's serial-out COM
  port at **115200 8N1**.
- Nintendo's PC library has no USB path for it: EXI TO USB only offers mailbox, shared
  memory, registers and flash (HIO2's docs say EXI0 was never made to work).

EXI TO USB's program connects to USB only when its port A bit 5 goes low (or the host
writes XRAM `0xE1FF`), which never happens on its own; that's why it stayed "not
running". Like the other two chips it sets up UART0 at 115200 8N1 and keeps the first
128 received bytes at `0xE000`, which nothing reads. undev patches it in RAM before
starting it (`init --no-exi-patch` or Settings turns this off; a power cycle undoes it):

- `0x0150`: `MOV C,PA5; CPL C` → `SETB C; NOP; NOP` (connect on the first pass of the
  main loop, as if bit 5 had gone low);
- `0x0D33`: the UART interrupt stores every byte in a 256-byte ring at `0x3E00` and
  publishes its write index at `0x3F00`; undev polls both with vendor request `0x0B`.

Whether the console's serial line actually reaches EXI TO USB's UART depends on the I/O
board's wiring, which hasn't been checked yet. To find out on hardware:

1. Boot the NDEV with undev (EXI TO USB should report "patched for debug output").
2. Start a game, then open **Debug output** and click **Start** (`undev.py console`).
3. Nothing? **Check chips** (`console --peek`) shows what each chip's UART received, and
   `console --regs` dumps the EXI bridges' FPGA registers to spot one that changes while
   the game prints.
4. Either way, a USB-serial adapter on the NDEV's serial port works: pick its COM port on
   the Debug output page (`console --serial COM3`; needs `pip install pyserial`).

## Tests

`python3 test_undev_mock.py` runs the drive emulator against a simulated DI bridge,
including eject/load, disc changes, disc errors, pause, real drive speed and streaming
audio (the decoder against an independent reference and a test tone, and the whole
AudioStream / RequestAudioStatus / AudioBufferConfig flow), the read-ahead cache
(including 1,500 random reads checked byte for byte), GameCube images and the disc map.
`python3 test_discbuild.py` builds, packs, unpacks and reads discs made from synthetic
data. `python3 test_retail.py` turns that game into a fake retail disc (made-up key,
encrypted partition, as an .iso and a split .wbfs) and checks that converting it gives the
same .rpf byte for byte. None of these need the NDEV or any Nintendo files. `python3 test_exi_console.py` runs
EXI TO USB's patched UART code in a small 8051 emulator and reads it back the way undev
does on hardware; it needs your NDEV folder (for the original program).

`python3 test_odem_diff.py NDEV-FOLDER` checks undev's reads against ODEM.exe itself: it
runs ODEM's read command, data pump and read-ahead (its own machine code, in the Unicorn
x86 emulator; `pip install unicorn`) next to undev's, on random sequences of reads, idle
time, disc errors, cover changes, transfer-rate changes and Offset commands, and compares
after every step the bytes sent and how they were split, the errors, the drive state, the
head position and the cache (its range, ring positions, read-ahead flag and contents).
ODEM.exe is read from your NDEV folder's installer; nothing of Nintendo's is part of
undev. `--steps` and `--seeds` make it run longer.

`python3 test_rvm_password.py [NDEV-FOLDER]` checks password-protected masters: with a
made-up table on its own, and, given the folder with your Revolution SDK, with the real
table from makervm.dll, plus running makervm.dll's own decoder (in Unicorn) on files undev
scrambled.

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
| NDEV | The three USB chips, both FPGAs, serial number; Boot, Reload FPGAs, Reset console |
| Disc drive | Pick a disc image (.rpf, .dlf, .rvm, .gcm, .iso, or an unpacked game folder), see its ID, title, signing and IOS, serve it; live reads and the file being read |
| Make DLF / RPF | Build a disc from a game folder, unpack an .rpf into an editable folder, pack a .dlf into an .rpf |
| NDEV software | What undev reads from the NDEV folder: package and change log, driver versions, firmware, the NDEV tools' versions and default settings (read from inside the installer), the Revolution SDK, and an installed copy's settings on Windows |
| Settings | Folders, DI FPGA bitstream, boot on start, reset after loading |
| Log | Everything undev did |

The sidebar also has **proposed** pages (game library, disc access monitor, debug
output, network hub). They're mockups with sample data, so you can approve or reject
the ideas; `--no-mockups` or Settings hides them.

Options: `--no-connect` (don't boot on start), `--no-elevate` (Windows: don't ask for
administrator rights), `--no-mockups`.

## Requirements

- Python 3.8+
- `pip install pyusb libusb-package PySide6` (libusb-package supplies the libusb
  library; PySide6 is only needed for the window)
- Your own copy of Nintendo's NDEV package (NDEV-20100303). undev reads the firmware
  out of its driver files and checks it against known checksums. **No Nintendo files
  are part of undev**; keep them out of the repository.
- Optional: the Revolution SDK, for its `rvl.bin` when building discs (see below).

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
- **Games:** `serve game.rpf` looks in the current folder, then `--games FOLDER` /
  `UNDEV_GAMES` / Settings, then undev's folder. A full path always works.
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
python undev.py serve game.rpf --reset      emulate the disc drive (.rpf .dlf .rvm .gcm .iso)
python undev.py list | info | reset
python undev.py inspect game.rpf --verify
python undev.py build FOLDER out.rpf        make a disc from sys/ + files/ (or out.dlf)
python undev.py unpack game.rpf FOLDER      editable game folder, plus a .dlf that serves it
python undev.py pack game.dlf out.rpf       one file from a .dlf set
python undev.py ndev-info                   what undev reads from the NDEV folder and SDK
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

### Signing

No re-signing is ever needed for these formats. The SDK's `rvl.bin` already carries a
dev-signed ticket and TMD with a generic title ID (`00010000-0000`), and Nintendo's
tools copy it unchanged into every disc; only the disc header and the partition's
contents change, and with hashing off nothing covers those. The IOS a game runs under
comes from that TMD (SDK 3.2's names IOS 53). `.rvm` files from `makemaster` are
already dev-signed (and encrypted) for development hardware, so they're served as they
are. undev shows a disc's signing on the Disc drive page; a **retail-signed** image
almost certainly has to be converted to debug first (for example with rvthtool), which
undev doesn't do. Password-protected `.rvm` files (`makemaster -p`) aren't supported.

## Tests

`python3 test_undev_mock.py` runs the drive emulator against a simulated DI bridge.
`python3 test_discbuild.py` builds, packs, unpacks and reads discs made from synthetic
data. Neither needs the NDEV or any Nintendo files.

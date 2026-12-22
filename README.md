# undev

An open host-side tool for the Nintendo NDEV (Wii development unit). It replaces
Nintendo's Windows-only drivers and ODEM disc emulator with Python and libusb, so
the NDEV can be driven from Linux (and, with WinUSB, from Windows).

**Status:** tested on Windows 10. `init` boots the NDEV and `serve` runs a game from
a `.rpf`. Linux support is written but not yet tested on hardware. Everything comes
from reverse engineering Nintendo's NDEV software package.

The NDEV boots with two of its three USB ports connected: **DI TO USB** (disc drive)
and **Mr. EXI** (EXI FPGA and reset). **EXI TO USB** is optional; it carries debug
output.

## What it does

- `init`: uploads the USB chip programs and FPGA bitstreams after the NDEV powers on
- `list` / `info`: shows the three USB functions, serial numbers and FPGA versions
- `reset`: hard-resets the console
- `serve`: emulates the disc drive from
  - a raw disc image (`--header` skips bytes at the start, e.g. `0x8000`)
  - a `.rpf` packed development disc (detected automatically)
- `inspect`: describes a disc source without the NDEV (`--verify`, `--entries` for `.rpf`)
- `extract`: writes the firmware files out of the driver package

## Requirements

- Python 3.8+
- `pip install pyusb libusb-package` (libusb-package supplies the libusb library, so
  there's nothing else to download)
- Your own copy of Nintendo's NDEV driver package. undev reads the firmware out of
  `ND-Drivers-Win64-090710` / `ND-Drivers-070625` and checks it against known
  checksums. **No Nintendo files are part of undev**; keep them out of the repository.

## Folder layout

Keep everything in one folder:

```
undev\
  undev.py
  NDEV-20100303\      <- your copy of Nintendo's NDEV package (firmware comes from here)
  Barbie9.rpf         <- your disc images
```

- **Firmware:** undev searches its own folder (and `NDEV-*` folders inside it), then the
  folder above it. Use `--drivers FOLDER` or the `UNDEV_DRIVERS` environment variable
  to point somewhere else.
- **Games:** `serve Barbie9.rpf` looks in the current folder, then in
  `--games FOLDER` / `UNDEV_GAMES` if set, then in undev's folder. A full path always
  works. If the image isn't found, undev lists the disc images it did find.

On Windows, `setx UNDEV_GAMES "D:\Wii\images"` sets a games folder permanently (open a
new window afterwards).

## Setup

- **Windows:** nothing to install. undev uses Windows' own built-in WinUSB driver,
  and nothing is downloaded.
  - `init` asks for administrator rights once and continues in a new window. Windows
    drops a hand-assigned WinUSB driver every time a USB chip reconnects (at power-on,
    and again after its program loads), so `init` reattaches it each time.
  - `python undev.py setup` assigns WinUSB without loading anything, which other
    commands need if you run them before `init`. If automatic assignment doesn't take,
    it opens Windows' Update Driver wizard and prints the clicks (Universal Serial Bus
    devices → WinUsb Device).
  - `python undev.py setup --remove` puts the devices back to having no driver.
- **Linux:** `sudo python3 undev.py setup` installs a udev rule
  (`/etc/udev/rules.d/99-undev-ndev.rules`) so undev runs without root.
  `--remove` deletes it.
- **macOS:** nothing to do.

## Typical session

```
python undev.py init
python undev.py info
python undev.py inspect game.rpf --verify
python undev.py serve game.rpf --reset -v
```


## The .rpf format

A sparse copy of an unencrypted, unhashed Wii development disc. All header and
table fields are little-endian.

| Offset | Size | Field |
|---|---|---|
| `0x00` | 4 | magic `0xE0F92B6A` |
| `0x08` | 4 | table offset (`0x20`) |
| `0x10` | 4 | `0x20` in every sample; meaning unknown |
| `0x14` | 4 | entry count N, including a final end marker |
| `0x18` | 4 | data base = table offset + 24 × N |
| `0x20` | 24 × N | entries `{u64 partition offset, u64 data offset, u64 length}` |
| base | | raw disc bytes from 0 up to entry 0's data offset (disc header, partition table, update partition, game partition header) |
| | | each entry's data, back to back in table order |

- Entry 0 is the game partition's system area (boot.bin, bi2, apploader, DOL, FST).
- There is one entry per FST file.
- Data offsets are relative to the data base.
- The end marker's address is `0xFF7C0000`, so partition data start + address = 4 GiB.
- Partition data sits contiguously on the emulated disc, because the disc header
  turns off hashing and encryption (confirmed on hardware).

## Tests

`python3 test_undev_mock.py` runs the drive emulator against a simulated DI bridge,
including a synthetic `.rpf`. It checks the protocol and the file format, not the
hardware.

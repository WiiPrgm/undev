#!/usr/bin/env python3
"""
undev - open host-side tool for the Nintendo NDEV (Wii/RVL development unit).

Re-implements, in Python + libusb, what Nintendo's NDEV software does on Windows:

  * FX2 firmware download + Xilinx FPGA configuration (boots the NDEV)
  * FPGA register protocol over bulk EP2 (OUT) / EP4 (IN), 0xBEEF terminated
  * Optical-disc-drive emulation from a disc image (what ODEM.exe does)
  * Console reset through the "Mr. EXI" EXI-to-USB bridge
  * Building, packing and unpacking development discs (.dlf/.rpf, like NdevMakeDlf
    and rdpack; byte-identical to Nintendo's output) - see undevlib/discbuild.py

Tested on Windows 10 (boots the NDEV, serves an .rpf). Everything comes from reverse
engineering Nintendo's NDEV package; none of Nintendo's files are part of undev.

Requirements:  Python 3.8+,  pip install pyusb libusb-package  (+ PySide6 for the window)

Running undev.py with no command opens the window (undevgui/). Commands:
  python undev.py                          the window: boots the NDEV, serves discs, builds .dlf/.rpf
  python undev.py simple                   the simple window: ODEM's controls only, you pick the disc
  python undev.py init                     boot the NDEV (load USB chip programs and FPGAs)
  python undev.py serve game.rpf --reset   emulate the disc drive (.rpf, .dlf, .rvm, .gcm, .iso)
      [--swap disc2.rpf] [--real-speed]    while serving: E eject/load, S change disc, P pause,
                                           R/F/N retry/fatal/no disc errors, T real speed, H help
  python undev.py list | info | reset [--console]
  python undev.py inspect game.rpf [--verify] [--password PW]
  python undev.py build FOLDER out.rpf|out.dlf   make a disc from sys/ + files/ (no re-signing)
  python undev.py unpack game.rpf FOLDER         editable game folder (+ a .dlf that serves it)
  python undev.py pack game.dlf out.rpf          like Nintendo's rdpack -d
  python undev.py master game.rpf [out.rvm] [--password PW] [--trim]   RVT-R master, like makervm
  python undev.py unlock game.rvm [out.rvm]      copy of a password-protected master without the password
  python3 undev.py hub [--password PW]           share this NDEV on the network (on a Raspberry Pi)
  python undev.py find                           the hubs on the network
  python undev.py remote [HOST] status|games|serve NAME|serve-local FILE|send FILE|eject|reset|...
  python undev.py convert game.iso [--dlf]       retail disc (.iso, .wbfs) -> dev .rpf (or folder + .dlf)
  python undev.py ndev-info                      what undev reads from the NDEV folder and SDK
  python undev.py console [--serial COM3]        the console's debug output (OSReport)
      [--map game.map]                           ... with function names in crash dumps
  python undev.py symbolize crash.txt --map game.map   function names for a saved crash dump
  python undev.py games                          the discs in the games folder (and subfolders)
  python undev.py setup [--remove]               Windows: WinUSB; Linux: udev rule

Nintendo's NDEV folder (NDEV-20100303) goes next to undev.py (or in the folder above);
--drivers / UNDEV_DRIVERS point elsewhere. Disc images are looked up in the current
folder, --games / UNDEV_GAMES, then undev's folder.
"""

import argparse
import array
import bisect
import collections
import hashlib
import os
import struct
import sys
import time

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:     # for undevlib/ and undevgui/
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# --------------------------------------------------------------------------
# Constants recovered from the drivers
# --------------------------------------------------------------------------
NINTENDO_VID = 0x057E
PID_EXI = 0x0301          # "EXI To USB Device" (two of these per NDEV)
PID_DI = 0x0302           # "DI To USB Device"  (one per NDEV)

# Bulk endpoints (from the FX2 firmware's configuration descriptor)
EP_CMD_OUT = 0x02         # register/memory request packets
EP_RESP_IN = 0x84         # register/memory read responses
EP_DIFIFO_OUT = 0x06      # DI device: disc data / command results to the console
EP_AIFIFO_OUT = 0x08      # DI device: streaming-audio FIFO

# Vendor requests on EP0
REQ_FX2_ANCHOR = 0xA0     # Cypress EZ-USB FX2 built-in RAM load (wValue = address)
REQ_EEPROM_READ = 0x02    # wValue = (flag << 8) | i2c_addr, wIndex = offset, <=16 bytes
REQ_EEPROM_WRITE = 0x03
REQ_FPGA = 0x05           # wValue selects sub-function (FPGA_*)
REQ_SYSVER = 0x01         # EXI lib: 4-byte firmware/system version
REQ_MEM_WRITE = 0x0A      # FX2 memory write, wIndex = address
REQ_MEM_READ = 0x0B       # FX2 memory read,  wIndex = address

FPGA_BEGIN = 1            # IN 1 byte, non-zero = ready to receive bitstream
FPGA_END = 2              # IN 1 byte, non-zero = DONE (configured OK)
FPGA_DATA = 3             # OUT, bitstream in 64-byte chunks
FPGA_STATUS = 4           # IN 1 byte, 0 = FPGA not configured
FPGA_RESET = 5            # IN 1 byte, resets FPGA logic (LibDiToUsb Open, then 500 ms)

FX2_CPUCS = 0xE600

# DI FPGA registers (16-bit, byte addressed)
DI_CMD = 0x00             # 0x00-0x0A: 12-byte DI command block, in bus order
DI_STATUS = 0x0C          # event bits, active LOW; write 1 to acknowledge
DI_CONTROL = 0x0E         # drive lines (cover, error, transfer complete ...)
DI_FIFO_CTL = 0x10        # bit0 enable(active low), bits2-3 reset pulse, bit6 = ready
AI_FIFO_CTL = 0x12        # bit0 enable(active low), bit2 reset pulse
AI_FIFO_COUNT = 0x14      # x8 bytes
DI_USB_MODE = 0x16        # 0x0F high-speed / 0x01 full-speed
DI_WDATA_LEN = 0x18       # console->drive data length in 32-byte units
DI_FPGA_VER = 0x1E        # what ODEM logs as "Hardware Revision"
DI_WDATA_MEM = 0x10000000 # FPGA buffer holding data the console wrote

# EXI ("Mr. EXI") FPGA registers
EXI_CTRL = 0x00           # bit7 = CPU hard reset, bit6 = 2nd reset line, bit5 = console reset (all active low)
EXI_RXD = 0x04            # 32-bit mail from console (2 words)
EXI_TXD = 0x08            # 32-bit mail to console   (2 words)
EXI_FPGA_VER = 0x0C
EXI_USB_MODE = 0x10
EXI_SHMEM = 0x10000       # shared RAM window (byte offset added)

# DI drive error codes (24-bit sense codes, as reported by RequestError 0xE0)
E_OK = 0x000000
E_MOTOR_STOPPED = 0x020400
E_DISC_ID_NOT_READ = 0x020401
E_MEDIUM_NOT_PRESENT = 0x023A00
E_NO_SEEK_COMPLETE = 0x030200
E_UNRECOVERED_READ = 0x031100
E_TRANSFER_PROTOCOL = 0x040800
E_INVALID_COMMAND = 0x052000
E_AUDIO_BUFFER_NOT_SET = 0x052001
E_LBA_OUT_OF_RANGE = 0x052100
E_INVALID_FIELD = 0x052400
E_INVALID_AUDIO_CMD = 0x052401
E_AUDIO_CFG_PERIOD = 0x052402
E_END_OF_USER_AREA = 0x056300
E_MEDIUM_CHANGED = 0x062800
E_MEDIUM_REMOVAL_REQ = 0x0B5A01

# Drive status byte (first byte of the RequestError reply)
ST_READY, ST_COVER_OPEN, ST_DISC_CHANGED, ST_NO_DISC, ST_MOTOR_STOPPED, ST_ID_NOT_READ = range(6)

# What each error means, for the log: (name, likely cause). ODEM logs every error it
# returns to the console by name; these are its names with the spelling fixed.
E_NAMES = {
    E_MOTOR_STOPPED: ("motor stopped", "the console stopped the motor, or fatal disc errors are on"),
    E_DISC_ID_NOT_READ: ("disc ID not read", "a read came before the console read the disc ID"),
    E_MEDIUM_NOT_PRESENT: ("medium not present", "the cover is open or no disc is loaded"),
    E_NO_SEEK_COMPLETE: ("no seek complete", None),
    E_UNRECOVERED_READ: ("unrecovered read error", "retry disc errors are on"),
    E_TRANSFER_PROTOCOL: ("transfer protocol error", None),
    E_INVALID_COMMAND: ("invalid command", "a drive command undev doesn't support"),
    E_AUDIO_BUFFER_NOT_SET: ("audio buffer not set", None),
    E_LBA_OUT_OF_RANGE: ("logical block address out of range", "it starts past the end of the disc image"),
    E_INVALID_FIELD: ("invalid field in command", "the command's parameters are malformed"),
    E_INVALID_AUDIO_CMD: ("invalid audio command", None),
    E_AUDIO_CFG_PERIOD: ("audio buffer configuration out of permitted period", None),
    E_END_OF_USER_AREA: ("end of user area", "the read runs past the end of the disc image"),
    E_MEDIUM_CHANGED: ("medium may have changed", "the cover was closed; the console resets the drive next"),
    E_MEDIUM_REMOVAL_REQ: ("operator medium removal request", "the cover was opened during a read"),
}
DI_OPS = {0x12: "Inquiry", 0xA8: "Read", 0xAB: "Seek", 0xE0: "RequestError", 0xE1: "AudioStream",
          0xE2: "RequestAudioStatus", 0xE3: "StopMotor", 0xE4: "AudioBufferConfig", 0xD9: "Offset",
          0xDB: "RequestDiscStatus", 0xDC: "RequestRetryNumber", 0xDD: "SetMaximumRotation",
          0xDF: "SerMeasControl", 0xDA: "ReadDiscInformation", 0xD2: "StopLaser", 0xA4: "ReportKey",
          0xAD: "ReadDVDStructure", 0xD0: "ReadDVD", 0xD1: "ReadDVDConfiguration", 0xF0: "TestCommand"}

# ODEM's timings: the cover takes 2 s to open or close, and its transfer-rate emulation
# makes a read take (seek distance x K_SEEK) + (length x K_RATE) seconds: 3 MiB/s, and
# about 40 ms per GB of head travel (186 ms across a single-layer disc).
COVER_SECONDS = 2.0
K_SEEK = 3.9630747855977815e-11
K_RATE = 3.178914388020833e-07
ERROR_MODES = (None, "retry", "fatal")


# --------------------------------------------------------------------------
# Firmware / bitstream images, taken straight out of the user's driver files
# --------------------------------------------------------------------------
_BLOBS = {
    # name: [(relative path, file offset, length, md5), ...]  first match wins
    "di_fx2": [
        ("ND-Drivers-Win64-090710/DITOUSB2.dll", 0x205B0, 0x1FB7, "38235acc3697dd7b651f894fb0dcfa41"),
        ("ND-Drivers-070625/DITOUSB.sys", 0x27190, 0x1FB7, "38235acc3697dd7b651f894fb0dcfa41"),
    ],
    "di_fpga_2009": [
        ("ND-Drivers-Win64-090710/DITOUSB2.dll", 0x00620, 0x1FF88, "705479e88ab6cdcef58814242f0306d6"),
    ],
    "di_fpga_2007": [
        ("ND-Drivers-070625/DITOUSB.sys", 0x07200, 0x1FF88, "e8f5a166ee6c89385831571cf5e97991"),
    ],
    "exi_fx2_type1": [  # "EXI TO USB"  (boots with bcdDevice 0x01xx)
        ("ND-Drivers-Win64-090710/EXITOUSB2.dll", 0x205B0, 0x1FB7, "30e678369b1cbca7dc283b2debe061b9"),
        ("ND-Drivers-070625/EXITOUSB.sys", 0x28E50, 0x1FB7, "30e678369b1cbca7dc283b2debe061b9"),
    ],
    "exi_fx2_type2": [  # "Mr. EXI"     (boots with bcdDevice 0x02xx)
        ("ND-Drivers-Win64-090710/EXITOUSB2.dll", 0x22570, 0x1FB7, "92d0106329e2337458a09abd77c85078"),
        ("ND-Drivers-070625/EXITOUSB.sys", 0x26E90, 0x1FB7, "92d0106329e2337458a09abd77c85078"),
    ],
    "exi_fpga": [
        ("ND-Drivers-Win64-090710/EXITOUSB2.dll", 0x00620, 0x1FF88, "e35695b0d048fda3b17c7837206d27e2"),
        ("ND-Drivers-070625/EXITOUSB.sys", 0x06F00, 0x1FF88, "e35695b0d048fda3b17c7837206d27e2"),
    ],
}


def _release(dev):
    """Close pyusb's handle on a device (WinUSB allows only one at a time)."""
    try:
        _usb().util.dispose_resources(dev)
    except Exception:
        pass


UNDEV_VERSION = "2026-12-24.4"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
GAME_EXTS = (".rpf", ".dlf", ".rvm", ".gcm", ".iso", ".wbfs")


def find_game(name, games_dir=None):
    """Resolve a disc image name: as given (relative to the current folder), then in the
    games folder (--games / UNDEV_GAMES, else undev.py's folder) and its subfolders."""
    if os.path.exists(name):
        return name
    places = [d for d in (games_dir, SCRIPT_DIR) if d]
    for d in places:
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    from undevlib import library
    hits, listed = [], []
    for d in places:
        games, _note = library.scan(d)
        listed += [g["rel"] for g in games if g["kind"] != "folder"]
        hits += [g["path"] for g in games if os.path.basename(g["path"]).lower() == os.path.basename(name).lower()]
    hits = list(dict.fromkeys(os.path.normpath(h) for h in hits))
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        sys.exit("several discs are called %r:\n  %s\n  (use the full path)" % (name, "\n  ".join(hits)))
    msg = "can't find disc image %r.\n  looked in: %s (and its subfolders)" % (
        name, ", ".join([os.getcwd()] + places))
    if listed:
        msg += "\n  discs there: " + ", ".join(listed[:12]) + (" …" if len(listed) > 12 else "")
    msg += "\n  (use a full path, or --games FOLDER; 'undev.py games' lists them)"
    sys.exit(msg)


class FirmwareStore:
    """Loads the FX2 firmware and FPGA bitstreams from the driver package."""

    def __init__(self, drivers_dir, di_fpga="2009"):
        # drivers_dir: one folder, or a list searched in order
        dirs = [drivers_dir] if isinstance(drivers_dir, str) else list(drivers_dir)
        drivers_dir = dirs[0]
        self.root = drivers_dir
        self.di_fpga = di_fpga
        self._cache = {}
        self.sources = {}        # name -> (file it came from, md5), for display
        # The driver folders may sit directly in drivers_dir or one level down
        # (e.g. <dir>/NDEV-20100303/ND-Drivers-...); newest package first.
        self.roots = []
        for base in dirs:
            if base in self.roots:
                continue
            self.roots.append(base)
            try:
                subs = sorted((d for d in os.listdir(base) if d.upper().startswith("NDEV")),
                              reverse=True)
                self.roots += [os.path.join(base, d) for d in subs
                               if os.path.isdir(os.path.join(base, d))]
            except OSError:
                pass

    def check(self):
        """Raise RuntimeError with a plain explanation if the firmware can't be found."""
        try:
            for name in ("di_fx2", "exi_fx2_type1", "exi_fx2_type2", "di_fpga", "exi_fpga"):
                self.get(name)
        except RuntimeError as e:
            raise RuntimeError(
                "can't find the NDEV firmware in Nintendo's driver files.\n"
                "  undev looked in:\n    " + "\n    ".join(self.roots) + "\n"
                "  Put Nintendo's NDEV folder (e.g. NDEV-20100303) in the same folder as\n"
                "  undev.py, or run with  --drivers \"C:\\path\\to\\folder\"\n"
                "  (details: %s)" % str(e).replace("\n", " "))

    def get(self, name):
        if name == "di_fpga":
            name = "di_fpga_" + self.di_fpga
        if name in self._cache:
            return self._cache[name]
        errors = []
        candidates = [(os.path.join(r, *rel.split("/")), off, length, md5)
                      for rel, off, length, md5 in _BLOBS[name] for r in self.roots]
        for path, off, length, md5 in candidates:
            if not os.path.exists(path):
                continue
            try:
                with open(path, "rb") as f:
                    f.seek(off)
                    data = f.read(length)
            except OSError as e:
                errors.append("%s: %s" % (path, e))
                continue
            if hashlib.md5(data).hexdigest() != md5:
                errors.append("%s: checksum mismatch" % path)
                continue
            self._cache[name] = data
            self.sources[name] = (path, md5)
            return data
        if not errors:
            errors = ["no driver files found under: " + ", ".join(self.roots)]
        raise RuntimeError("cannot load %s from driver package:\n  " % name + "\n  ".join(errors))

    def extract_all(self, out_dir):
        os.makedirs(out_dir, exist_ok=True)
        for name in _BLOBS:
            data = self.get(name)
            path = os.path.join(out_dir, name + (".bit" if "fpga" in name else ".bin"))
            with open(path, "wb") as f:
                f.write(data)
            print("%-16s %6d bytes  -> %s" % (name, len(data), path))


# --------------------------------------------------------------------------
# Low level USB helpers
# --------------------------------------------------------------------------
_BACKEND = None
_BACKEND_DONE = False


def _usb():
    try:
        import usb.core
        import usb.util
    except ImportError:
        sys.exit("pyusb is required:  pip install pyusb libusb-package")
    return usb


def _backend():
    """libusb backend: the DLL bundled by 'libusb-package' if installed, else
    whatever libusb pyusb finds on the system (None = pyusb's default)."""
    global _BACKEND, _BACKEND_DONE
    if not _BACKEND_DONE:
        _BACKEND_DONE = True
        try:
            import libusb_package
            _BACKEND = libusb_package.get_libusb1_backend()
        except Exception:
            _BACKEND = None
    return _BACKEND


def crc16_arc(data, crc=0):
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


class FX2Device:
    """One NDEV USB function (Cypress FX2 + Xilinx XC3S200 behind it)."""

    TIMEOUT = 10000  # ms, same as the UMDF driver's pipe timeout

    def __init__(self, dev):
        self.dev = dev
        self.max_packet = 64
        self._claimed = False

    # identity -------------------------------------------------------------
    @property
    def pid(self):
        return self.dev.idProduct

    @property
    def bcd(self):
        return self.dev.bcdDevice

    @property
    def firmware_running(self):
        # The drivers download firmware when the low byte of bcdDevice is 0;
        # after re-enumeration Nintendo's program reports 0x0101 / 0x0201.
        # undev on Windows keeps the original bcdDevice (see keep_usb_ids), so
        # when the low byte is 0 we ask the chip: the FX2 boot loader stalls
        # vendor request 1, Nintendo's program answers it.
        if (self.bcd & 0xFF) != 0:
            return True
        if getattr(self, "_running", None) is None:
            try:
                self.dev.ctrl_transfer(0xC0, REQ_SYSVER, 0, 0, 4, 1000)
                self._running = True
            except Exception as e:
                self._running = False
                self.probe_error = str(e)
            finally:
                # WinUSB allows one open handle per device: don't keep this one,
                # or the next lookup of the same chip can't talk to it.
                if not self._claimed:
                    _release(self.dev)
        return self._running

    @property
    def exi_type(self):
        """1 = 'EXI TO USB', 2 = 'Mr. EXI' (only meaningful for PID 0x0301)."""
        return 2 if (self.bcd & 0xFF00) == 0x0200 else 1

    def describe(self):
        kind = "DI " if self.pid == PID_DI else "EXI%d" % self.exi_type
        state = "firmware running" if self.firmware_running else "no firmware"
        return "%s bus %s addr %s bcdDevice=%04X (%s)" % (
            kind, self.dev.bus, self.dev.address, self.bcd, state)

    # setup --------------------------------------------------------------
    def open(self):
        if self._claimed:
            return
        usb = _usb()
        try:
            if self.dev.is_kernel_driver_active(0):
                self.dev.detach_kernel_driver(0)
        except (NotImplementedError, usb.core.USBError):
            pass
        try:
            self.dev.set_configuration()
        except usb.core.USBError:
            pass  # already configured
        usb.util.claim_interface(self.dev, 0)
        self._claimed = True
        try:
            cfg = self.dev.get_active_configuration()
            eps = [ep.wMaxPacketSize for ep in cfg[(0, 0)]]
            self.max_packet = max(eps) if eps else 64
        except Exception:
            self.max_packet = 64

    def close(self):
        if self._claimed:
            _usb().util.release_interface(self.dev, 0)
            self._claimed = False
        _usb().util.dispose_resources(self.dev)

    # EP0 vendor requests -----------------------------------------------
    def vin(self, req, value, index, length):
        return bytes(self.dev.ctrl_transfer(0xC0, req, value, index, length, self.TIMEOUT))

    def vout(self, req, value, index, data):
        return self.dev.ctrl_transfer(0x40, req, value, index, bytes(data), self.TIMEOUT)

    FX2_CHUNK = 0x400   # Nintendo's driver used 0x800; smaller is gentler on host stacks

    def load_fx2_firmware(self, image, extra=()):
        """Cypress 'anchor' load: hold 8051 in reset, write RAM, read it back, release.
        extra: [(address, bytes)] written after the image, before the CPU starts.
        Raises RuntimeError if the read-back doesn't match (the CPU is left held)."""
        self.vout(REQ_FX2_ANCHOR, FX2_CPUCS, 0, b"\x01")
        for off in range(0, len(image), self.FX2_CHUNK):
            chunk = image[off:off + self.FX2_CHUNK]
            n = self.vout(REQ_FX2_ANCHOR, off, 0, chunk)
            if n is not None and n != len(chunk):
                raise RuntimeError("short write at %04X: %s of %d bytes" % (off, n, len(chunk)))
        for off in range(0, len(image), self.FX2_CHUNK):
            chunk = image[off:off + self.FX2_CHUNK]
            back = self.vin(REQ_FX2_ANCHOR, off, 0, len(chunk))
            if back != chunk:
                bad = next((i for i in range(min(len(back), len(chunk))) if back[i] != chunk[i]),
                           min(len(back), len(chunk)))
                raise RuntimeError("RAM read-back mismatch at %04X (got %d bytes)" % (off + bad, len(back)))
        for addr, data in extra:
            self.vout(REQ_FX2_ANCHOR, addr, 0, data)
        self.vout(REQ_FX2_ANCHOR, FX2_CPUCS, 0, b"\x00")
        # the FX2 now disconnects and re-enumerates with the new descriptors

    def fpga_configured(self):
        return self.vin(REQ_FPGA, FPGA_STATUS, 0, 1)[0] != 0

    def configure_fpga(self, bitstream):
        if self.vin(REQ_FPGA, FPGA_BEGIN, 0, 1)[0] == 0:
            raise RuntimeError("FPGA refused to enter configuration mode")
        for off in range(0, len(bitstream), 64):
            self.vout(REQ_FPGA, FPGA_DATA, 0, bitstream[off:off + 64])
        if self.vin(REQ_FPGA, FPGA_END, 0, 1)[0] == 0:
            raise RuntimeError("FPGA did not report DONE after configuration")

    def reset_fpga_logic(self):
        self.vin(REQ_FPGA, FPGA_RESET, 0, 1)

    def eeprom_read(self, offset, length, i2c_addr=0xA2, flag=1):
        out = b""
        while length > 0:
            n = min(16, length)
            out += self.vin(REQ_EEPROM_READ, (flag << 8) | i2c_addr, offset, n)
            offset += n
            length -= n
        return out

    def serial_number(self):
        """Serial stored at EEPROM 0xA2:0x1FF0 (16 bytes) with a CRC-16/ARC check."""
        blk = self.eeprom_read(0x1FF0, 16)
        crc = crc16_arc(blk[:12] + b"\xff\xff\xff\xff")
        if crc != struct.unpack_from("<H", blk, 12)[0]:
            return None
        return struct.unpack_from(">I", blk, 0)[0]

    # FPGA register protocol (bulk) ---------------------------------------
    @staticmethod
    def _header(addr, count, write):
        a = (addr | 0x80000000) if write else (addr & 0x7FFFFFFF)
        return struct.pack("<4H", (a >> 16) & 0xFFFF, a & 0xFFFF,
                           (count >> 16) & 0xFFFF, count & 0xFFFF)

    def _read_exact(self, ep, n):
        buf = b""
        while len(buf) < n:
            chunk = bytes(self.dev.read(ep, n - len(buf), self.TIMEOUT))
            if not chunk:
                break
            buf += chunk
        if len(buf) < n:
            raise IOError("short read on EP%02X: %d of %d bytes" % (ep, len(buf), n))
        return buf

    def reg_write(self, addr, words):
        if isinstance(words, int):
            words = [words]
        pkt = self._header(addr, len(words), True)
        pkt += struct.pack("<%dH" % len(words), *[w & 0xFFFF for w in words])
        pkt += b"\xEF\xBE"
        self.dev.write(EP_CMD_OUT, pkt, self.TIMEOUT)

    def reg_read_raw(self, addr, count, pad_words=0):
        self.dev.write(EP_CMD_OUT, self._header(addr, count + pad_words, False) + b"\xEF\xBE",
                       self.TIMEOUT)
        resp = self._read_exact(EP_RESP_IN, (count + pad_words) * 2 + 10)
        return resp[8:8 + count * 2]

    def reg_read(self, addr, count=1):
        raw = self.reg_read_raw(addr, count)
        return list(struct.unpack("<%dH" % count, raw))

    def reg_read1(self, addr):
        return self.reg_read(addr, 1)[0]

    def reg_modify(self, addr, set_bits=0, clear_bits=0):
        v = self.reg_read1(addr)
        v = (v | set_bits) & ~clear_bits & 0xFFFF
        self.reg_write(addr, v)
        return v

    def set_usb_mode_register(self, reg):
        self.reg_write(reg, 0x0F if self.max_packet > 64 else 0x01)


# --------------------------------------------------------------------------
# DI bridge (PID 0x0302)
# --------------------------------------------------------------------------
class DIBridge(FX2Device):

    def open(self, reset_logic=True):
        super().open()
        if reset_logic:                       # LibDiToUsb Open(): ResetFPGA + 500 ms
            self.reset_fpga_logic()
            time.sleep(0.5)
        self.set_usb_mode_register(DI_USB_MODE)
        self.fpga_version = self.reg_read1(DI_FPGA_VER)

    # status / control
    def ack_status(self, bits):                 # SetDIStatus(x): writes x to reg 0x0C
        self.reg_write(DI_STATUS, bits)

    def set_control(self, value):               # SetDIControl
        self.reg_write(DI_CONTROL, value)

    def control_ex(self, set_bits=0, clear_bits=0):   # SetDIControlEx
        return self.reg_modify(DI_CONTROL, set_bits, clear_bits)

    # FIFOs
    def di_fifo_clear(self):
        v = self.reg_read1(DI_FIFO_CTL)
        self.reg_write(DI_FIFO_CTL, v & ~0x0C)
        self.reg_write(DI_FIFO_CTL, (v & ~0x0C) | 0x0C)

    def di_fifo_enable(self, enable):
        self.reg_modify(DI_FIFO_CTL, 0 if enable else 1, 1 if enable else 0)

    def ai_fifo_clear(self):
        v = self.reg_read1(AI_FIFO_CTL)
        self.reg_write(AI_FIFO_CTL, v & ~0x04)
        self.reg_write(AI_FIFO_CTL, (v & ~0x04) | 0x04)

    def ai_fifo_enable(self, enable):
        self.reg_modify(AI_FIFO_CTL, 0 if enable else 1, 1 if enable else 0)

    def write_di_fifo(self, data):
        if data:
            self.dev.write(EP_DIFIFO_OUT, bytes(data), self.TIMEOUT)

    def write_ai_fifo(self, data):
        if data:
            self.dev.write(EP_AIFIFO_OUT, bytes(data), self.TIMEOUT)

    def snapshot(self):
        """Read registers 0x00-0x1E in one transaction (what ODEM polls)."""
        raw = self.reg_read_raw(0x00, 16)
        words = struct.unpack("<16H", raw)
        return raw[:12], words

    def read_write_data(self, length):
        """Fetch data the console sent with a drive-bound command (ReadWriteResponse)."""
        self.reg_write(DI_WDATA_LEN, length // 32)
        saved = self.reg_read1(DI_FIFO_CTL)
        self.reg_write(DI_FIFO_CTL, (saved & ~0x02) | 0x01)
        self.control_ex(0, 0x80)
        data = self.reg_read_raw(DI_WDATA_MEM, (length & ~0x1F) // 2)
        self.reg_write(DI_FIFO_CTL, saved)
        return data

    def legacy_response_end(self):
        """DiCommandResponseEnd as done by the 32-bit DITOUSB.sys (FPGA rev < 3)."""
        v = self.reg_read1(DI_FIFO_CTL)
        self.reg_write(DI_FIFO_CTL, v & ~0x0C)
        self.reg_write(DI_FIFO_CTL, (v & ~0x0C) | 0x0C)
        self.reg_write(DI_STATUS, 0x20)
        self.control_ex(0, 0x80)


# --------------------------------------------------------------------------
# EXI bridge (PID 0x0301)
# --------------------------------------------------------------------------
class ExiBridge(FX2Device):

    def open(self):
        super().open()
        self.set_usb_mode_register(EXI_USB_MODE)

    def pulse_line(self, mask, hold=0.05):
        """Drive an active-low line in EXI_CTRL low, then release it."""
        v = self.reg_read1(EXI_CTRL)
        self.reg_write(EXI_CTRL, v & ~mask)
        time.sleep(hold)
        self.reg_write(EXI_CTRL, v | mask)

    def reset_cpu(self):
        self.pulse_line(0x80)     # what ODEM.exe -r / "Reset" does

    def console_reset(self):
        self.pulse_line(0x20, 0.3)   # ODEM's "Console reset": bit 5 low for 300 ms

    # shared memory + mailbox (debugger channel) --------------------------
    def shmem_read(self, offset, nbytes):
        words = (nbytes + 1) // 2
        n = words * 2 + 10
        pad = 4 if (n > self.max_packet and 2 <= n % self.max_packet <= 6) else 0
        return self.reg_read_raw(EXI_SHMEM + offset, words, pad)[:nbytes]

    def shmem_write(self, offset, data):
        if len(data) & 1:
            data += b"\x00"
        self.reg_write(EXI_SHMEM + offset, list(struct.unpack("<%dH" % (len(data) // 2), data)))

    def get_rxd(self):
        lo, hi = self.reg_read(EXI_RXD, 2)
        return lo | (hi << 16)

    def set_txd(self, value):
        self.reg_write(EXI_TXD, [value & 0xFFFF, (value >> 16) & 0xFFFF])


class Exi2Mailbox:
    """Host side of the EXI2 'ODEMU' mailbox used by DebuggerDriver.o (console)."""

    def __init__(self, exi):
        self.exi = exi
        self.counter = 0

    def console_has_mail(self):
        return (self.exi.reg_read1(EXI_CTRL) & 0x04) == 0     # inferred

    def send(self, data):
        for off in range(0, len(data), 0x800):
            chunk = data[off:off + 0x800]
            page = (self.counter & 1) * 0x800
            self.exi.shmem_write(0x1000 + page, chunk + b"\x00" * (-len(chunk) % 4))
            mail = 0x1F000000 | ((self.counter & 0xFF) << 16) | (len(chunk) & 0x1FFF)
            self.exi.set_txd(mail)
            self.counter += 1

    def receive(self):
        mail = self.exi.get_rxd()
        if (mail & 0x1F000000) != 0x1F000000:
            return None
        size = min(mail & 0x1FFF, 0x800)
        page = (mail >> 5) & 0x800
        return self.exi.shmem_read(page, (size + 3) & ~3)[:size]


# --------------------------------------------------------------------------
# One-time driver setup ("undev setup")
# --------------------------------------------------------------------------
UDEV_RULE_PATH = "/etc/udev/rules.d/99-undev-ndev.rules"
UDEV_RULE = ('# Nintendo NDEV I/O board (undev)\n'
             'SUBSYSTEM=="usb", ATTR{idVendor}=="057e", ATTR{idProduct}=="0301", MODE="0666"\n'
             'SUBSYSTEM=="usb", ATTR{idVendor}=="057e", ATTR{idProduct}=="0302", MODE="0666"\n')

MANUAL_WINUSB_STEPS = """\
To assign the driver by hand (built into Windows, nothing to download):
  1. Open Device Manager and find the NDEV device (USB ID 057E:0301 or 057E:0302;
     before firmware is loaded it usually shows as "Unknown USB Device").
  2. Right-click it > Update driver > Browse my computer for drivers >
     Let me pick from a list of available drivers on my computer.
  3. Choose "Universal Serial Bus devices", then "WinUsb Device", then Next.
  4. Accept the warning. Repeat for each of the three NDEV devices."""


def _setup_linux(remove):
    if remove:
        if os.path.exists(UDEV_RULE_PATH):
            if os.geteuid() != 0:
                sys.exit("run as root to remove the rule:  sudo python3 %s setup --remove" % sys.argv[0])
            os.remove(UDEV_RULE_PATH)
            print("removed " + UDEV_RULE_PATH)
        else:
            print("no undev udev rule installed")
        return
    if not os.path.isdir(os.path.dirname(UDEV_RULE_PATH)):
        print("udev isn't installed on this system (no %s)." % os.path.dirname(UDEV_RULE_PATH))
        print("Run undev as root instead, or give your user access to USB devices 057e:0301/0302.")
        return
    if os.path.exists(UDEV_RULE_PATH):
        with open(UDEV_RULE_PATH) as f:
            if f.read() == UDEV_RULE:
                print("udev rule already installed: " + UDEV_RULE_PATH)
                return
    if os.geteuid() != 0:
        print("This installs a udev rule so undev can use the NDEV without root:")
        print("  " + UDEV_RULE_PATH)
        sys.exit("run it as root:  sudo python3 %s setup" % sys.argv[0])
    with open(UDEV_RULE_PATH, "w") as f:
        f.write(UDEV_RULE)
    print("wrote " + UDEV_RULE_PATH)
    os.system("udevadm control --reload-rules && udevadm trigger --subsystem-match=usb")
    print("done - unplug and replug the NDEV's USB cables (or power-cycle it)")


def _win_api():
    """ctypes bindings for the Windows device-installation API.
    WCHAR buffers are declared as 16-bit integer arrays so the structure
    layout is identical everywhere (and checkable off Windows)."""
    import ctypes
    from ctypes import c_uint16, c_uint32, c_uint64, c_size_t, c_void_p, c_int, POINTER, byref

    DWORD, WORD, BOOL = c_uint32, c_uint16, c_int
    pack = 1 if ctypes.sizeof(c_void_p) == 4 else 0      # setupapi.h: pshpack1 on 32-bit

    def struct(name, fields):
        attrs = {"_fields_": fields}
        if pack:
            attrs["_pack_"] = pack
        return type(name, (ctypes.Structure,), attrs)

    GUID = struct("GUID", [("Data1", DWORD), ("Data2", WORD), ("Data3", WORD),
                           ("Data4", ctypes.c_ubyte * 8)])
    SP_DEVINFO_DATA = struct("SP_DEVINFO_DATA", [("cbSize", DWORD), ("ClassGuid", GUID),
                                                 ("DevInst", DWORD), ("Reserved", c_size_t)])
    SP_DEVINSTALL_PARAMS_W = struct("SP_DEVINSTALL_PARAMS_W", [
        ("cbSize", DWORD), ("Flags", DWORD), ("FlagsEx", DWORD), ("hwndParent", c_void_p),
        ("InstallMsgHandler", c_void_p), ("InstallMsgHandlerContext", c_void_p),
        ("FileQueue", c_void_p), ("ClassInstallReserved", c_size_t), ("Reserved", DWORD),
        ("DriverPath", c_uint16 * 260)])
    SP_DRVINFO_DATA_V2_W = struct("SP_DRVINFO_DATA_V2_W", [
        ("cbSize", DWORD), ("DriverType", DWORD), ("Reserved", c_size_t),
        ("Description", c_uint16 * 256), ("MfgName", c_uint16 * 256),
        ("ProviderName", c_uint16 * 256), ("DriverDate", c_uint64), ("DriverVersion", c_uint64)])

    api = {"ctypes": ctypes, "byref": byref, "GUID": GUID, "SP_DEVINFO_DATA": SP_DEVINFO_DATA,
           "SP_DEVINSTALL_PARAMS_W": SP_DEVINSTALL_PARAMS_W,
           "SP_DRVINFO_DATA_V2_W": SP_DRVINFO_DATA_V2_W}
    if os.name != "nt":
        return api                                       # layouts only (for checks)

    setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
    newdev = ctypes.WinDLL("newdev", use_last_error=True)
    cfgmgr = ctypes.WinDLL("cfgmgr32")
    HDEVINFO = c_void_p
    P_DI, P_DIP, P_DRV = POINTER(SP_DEVINFO_DATA), POINTER(SP_DEVINSTALL_PARAMS_W), POINTER(SP_DRVINFO_DATA_V2_W)

    def fn(dll, name, res, args):
        f = getattr(dll, name)
        f.restype, f.argtypes = res, args
        api[name] = f

    fn(setupapi, "SetupDiGetClassDevsW", HDEVINFO, [c_void_p, ctypes.c_wchar_p, c_void_p, DWORD])
    fn(setupapi, "SetupDiEnumDeviceInfo", BOOL, [HDEVINFO, DWORD, P_DI])
    fn(setupapi, "SetupDiGetDeviceRegistryPropertyW", BOOL,
       [HDEVINFO, P_DI, DWORD, POINTER(DWORD), c_void_p, DWORD, POINTER(DWORD)])
    fn(setupapi, "SetupDiGetDeviceInstanceIdW", BOOL, [HDEVINFO, P_DI, ctypes.c_wchar_p, DWORD, POINTER(DWORD)])
    fn(setupapi, "SetupDiDestroyDeviceInfoList", BOOL, [HDEVINFO])
    fn(setupapi, "SetupDiGetDeviceInstallParamsW", BOOL, [HDEVINFO, P_DI, P_DIP])
    fn(setupapi, "SetupDiSetDeviceInstallParamsW", BOOL, [HDEVINFO, P_DI, P_DIP])
    fn(setupapi, "SetupDiBuildDriverInfoList", BOOL, [HDEVINFO, P_DI, DWORD])
    fn(setupapi, "SetupDiEnumDriverInfoW", BOOL, [HDEVINFO, P_DI, DWORD, DWORD, P_DRV])
    fn(setupapi, "SetupDiDestroyDriverInfoList", BOOL, [HDEVINFO, P_DI, DWORD])
    fn(newdev, "DiInstallDevice", BOOL, [c_void_p, HDEVINFO, P_DI, P_DRV, DWORD, POINTER(BOOL)])
    fn(newdev, "DiShowUpdateDevice", BOOL, [c_void_p, HDEVINFO, P_DI, DWORD, POINTER(BOOL)])
    fn(newdev, "DiUninstallDevice", BOOL, [c_void_p, HDEVINFO, P_DI, DWORD, POINTER(BOOL)])
    fn(cfgmgr, "CM_Locate_DevNodeW", DWORD, [POINTER(DWORD), ctypes.c_wchar_p, DWORD])
    fn(cfgmgr, "CM_Reenumerate_DevNode", DWORD, [DWORD, DWORD])
    fn(cfgmgr, "CM_Get_DevNode_Status", DWORD, [POINTER(DWORD), POINTER(DWORD), DWORD, DWORD])
    api["BOOL"] = BOOL
    api["DWORD"] = DWORD
    return api


def _w(arr):
    """16-bit WCHAR array -> str"""
    s = bytes(arr).decode("utf-16-le", "replace")
    return s.split("\0", 1)[0]


def _win_prop(api, hdi, dev, prop):
    """Registry property as a list of strings ([] if absent)."""
    ct = api["ctypes"]
    need = api["DWORD"](0)
    regtype = api["DWORD"](0)
    api["SetupDiGetDeviceRegistryPropertyW"](hdi, ct.byref(dev), prop, ct.byref(regtype), None, 0, ct.byref(need))
    if need.value == 0:
        return []
    buf = ct.create_string_buffer(need.value + 4)
    if not api["SetupDiGetDeviceRegistryPropertyW"](hdi, ct.byref(dev), prop, ct.byref(regtype),
                                                    buf, need.value + 4, None):
        return []
    return [s for s in buf.raw[:need.value].decode("utf-16-le", "replace").split("\0") if s]


def _win_ndev_devices(api):
    """[(hdi, SP_DEVINFO_DATA, instance id, service)] for present NDEV devices.
    The caller destroys the returned list handle (first element of each tuple is shared)."""
    ct = api["ctypes"]
    DIGCF_PRESENT, DIGCF_ALLCLASSES = 0x2, 0x4
    SPDRP_HARDWAREID, SPDRP_SERVICE = 0x1, 0x4
    hdi = api["SetupDiGetClassDevsW"](None, "USB", None, DIGCF_PRESENT | DIGCF_ALLCLASSES)
    if not hdi or hdi == ct.c_void_p(-1).value:
        raise OSError("SetupDiGetClassDevs failed (error %d)" % ct.get_last_error())
    found, i = [], 0
    while True:
        dev = api["SP_DEVINFO_DATA"]()
        dev.cbSize = ct.sizeof(dev)
        if not api["SetupDiEnumDeviceInfo"](hdi, i, ct.byref(dev)):
            break
        i += 1
        ids = [h.upper() for h in _win_prop(api, hdi, dev, SPDRP_HARDWAREID)]
        if not any(h.startswith("USB\\VID_057E&PID_0301") or h.startswith("USB\\VID_057E&PID_0302")
                   for h in ids):
            continue
        idbuf = ct.create_unicode_buffer(512)
        api["SetupDiGetDeviceInstanceIdW"](hdi, ct.byref(dev), idbuf, 512, None)
        svc = (_win_prop(api, hdi, dev, SPDRP_SERVICE) or [""])[0]
        found.append((hdi, dev, idbuf.value, svc))
    return hdi, found


def _win_install_winusb(api, hdi, dev):
    """Assign Windows' in-box 'WinUsb Device' driver (winusb.inf), like Device
    Manager's 'Let me pick'. Returns True if Windows reports success."""
    ct = api["ctypes"]
    DI_ENUMSINGLEINF, DI_FLAGSEX_ALLOWEXCLUDEDDRVS, SPDIT_CLASSDRIVER = 0x00010000, 0x00000800, 1
    params = api["SP_DEVINSTALL_PARAMS_W"]()
    params.cbSize = ct.sizeof(params)
    if not api["SetupDiGetDeviceInstallParamsW"](hdi, ct.byref(dev), ct.byref(params)):
        return False
    inf = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "INF", "winusb.inf")
    enc = inf.encode("utf-16-le")
    ct.memset(params.DriverPath, 0, ct.sizeof(params.DriverPath))
    ct.memmove(params.DriverPath, enc, min(len(enc), ct.sizeof(params.DriverPath) - 2))
    params.Flags |= DI_ENUMSINGLEINF
    params.FlagsEx |= DI_FLAGSEX_ALLOWEXCLUDEDDRVS
    if not api["SetupDiSetDeviceInstallParamsW"](hdi, ct.byref(dev), ct.byref(params)):
        return False
    if not api["SetupDiBuildDriverInfoList"](hdi, ct.byref(dev), SPDIT_CLASSDRIVER):
        return False
    chosen, idx = None, 0
    while True:
        drv = api["SP_DRVINFO_DATA_V2_W"]()
        drv.cbSize = ct.sizeof(drv)
        if not api["SetupDiEnumDriverInfoW"](hdi, ct.byref(dev), SPDIT_CLASSDRIVER, idx, ct.byref(drv)):
            break
        idx += 1
        if "winusb" in _w(drv.Description).lower():
            chosen = drv
            break
    ok = False
    if chosen is not None:
        reboot = api["BOOL"](0)
        ok = bool(api["DiInstallDevice"](None, hdi, ct.byref(dev), ct.byref(chosen), 0, ct.byref(reboot)))
    api["SetupDiDestroyDriverInfoList"](hdi, ct.byref(dev), SPDIT_CLASSDRIVER)
    return ok


def _win_rescan(api):
    root = api["DWORD"](0)
    if api["CM_Locate_DevNodeW"](api["ctypes"].byref(root), None, 0) == 0:
        api["CM_Reenumerate_DevNode"](root.value, 0)
    time.sleep(2.0)


def _setup_windows(remove):
    import ctypes
    if not ctypes.windll.shell32.IsUserAnAdmin():
        # Re-run elevated in a new console window (Windows shows its admin prompt).
        args = [os.path.abspath(sys.argv[0])] + sys.argv[1:] + ["--pause"]
        params = " ".join('"%s"' % a for a in args)
        r = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
        if r <= 32:
            sys.exit("administrator rights are needed for driver setup (Windows refused, code %d)" % r)
        print("Continuing in an administrator window...")
        return

    api = _win_api()
    hdi, devs = _win_ndev_devices(api)
    try:
        if not devs:
            print("No NDEV USB devices found. Power on the NDEV with its USB cables connected.")
            return
        for _, dev, inst, svc in devs:
            name = "DI TO USB" if "PID_0302" in inst.upper() else "EXI (0301)"
            if remove:
                if svc.lower() != "winusb":
                    print("%-10s %s: driver is %s, left alone" % (name, inst, svc or "none"))
                    continue
                reboot = api["BOOL"](0)
                ok = api["DiUninstallDevice"](None, hdi, ctypes.byref(dev), 0, ctypes.byref(reboot))
                print("%-10s %s: %s" % (name, inst, "removed" if ok else
                                        "removal failed (error %d)" % ctypes.get_last_error()))
                continue
            if svc.lower() == "winusb":
                print("%-10s %s: WinUSB already assigned" % (name, inst))
                continue
            print("%-10s %s: assigning Windows' WinUSB driver..." % (name, inst))
            if not _win_install_winusb(api, hdi, dev):
                print("  automatic assignment did not work (error %d); opening Windows' Update Driver"
                      " wizard for this device" % ctypes.get_last_error())
                reboot = api["BOOL"](0)
                api["DiShowUpdateDevice"](None, hdi, ctypes.byref(dev), 0, ctypes.byref(reboot))
    finally:
        api["SetupDiDestroyDeviceInfoList"](hdi)

    _win_rescan(api)
    hdi, devs = _win_ndev_devices(api)
    try:
        bad = [inst for _, _, inst, svc in devs if (svc.lower() == "winusb") == bool(remove)]
        for _, _, inst, svc in devs:
            print("  now: %s -> %s" % (inst, svc or "no driver"))
    finally:
        api["SetupDiDestroyDeviceInfoList"](hdi)
    if remove:
        print("done" if not bad else "some devices still use WinUSB; see Device Manager")
    elif bad:
        print("\nSome devices still have no WinUSB driver.\n" + MANUAL_WINUSB_STEPS)
    else:
        print("\nAll NDEV devices use WinUSB. Next:  python %s init" % os.path.basename(sys.argv[0]))
        print("(If you move a cable to another USB port, run setup again.)")


def _win_elevate_self():
    """On Windows, rerun this command as administrator in a new window (one admin
    prompt), because Windows drops the WinUSB driver each time a chip reconnects and
    putting it back needs admin rights.  Returns True if the caller should stop."""
    import ctypes
    if ctypes.windll.shell32.IsUserAnAdmin():
        return False
    args = [os.path.abspath(sys.argv[0])] + sys.argv[1:] + ["--pause"]
    params = " ".join('"%s"' % a for a in args)
    r = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
    if r <= 32:
        print("Windows refused administrator rights (code %d); continuing without them.\n"
              "If the chips lose their driver after loading, init will stall." % r)
        return False
    print("Continuing in an administrator window...")
    return True


def _win_driverless():
    """Instance IDs of present NDEV devices that don't currently use WinUSB."""
    api = _win_api()
    hdi, devs = _win_ndev_devices(api)
    try:
        return [inst for _, _, inst, svc in devs if svc.lower() != "winusb"]
    finally:
        api["SetupDiDestroyDeviceInfoList"](hdi)


def _win_run_elevated_setup(timeout=90):
    """Run 'undev.py setup' as administrator, wait for it, return True if it ran.
    Windows shows its admin prompt; the setup window opens minimized and closes itself."""
    import ctypes
    from ctypes import wintypes
    if ctypes.windll.shell32.IsUserAnAdmin():
        api = _win_api()
        hdi, devs = _win_ndev_devices(api)
        try:
            for _, dev, inst, svc in devs:
                if svc.lower() != "winusb":
                    _win_install_winusb(api, hdi, dev)
        finally:
            api["SetupDiDestroyDeviceInfoList"](hdi)
        _win_rescan(api)
        return True

    class SEI(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG),
                    ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
                    ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int),
                    ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                    ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE),
                    ("hProcess", wintypes.HANDLE)]
    sei = SEI()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = 0x40                    # SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = sys.executable
    sei.lpParameters = '"%s" setup' % os.path.abspath(sys.argv[0])
    sei.nShow = 7                       # SW_SHOWMINNOACTIVE
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)) or not sei.hProcess:
        return False                    # prompt declined or failed
    ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, int(timeout * 1000))
    ctypes.windll.kernel32.CloseHandle(sei.hProcess)
    return True


def _win_reattach(log, why):
    """If Windows left NDEV devices without WinUSB, reassign it (admin prompt).
    Returns True if anything was attempted."""
    try:
        missing = _win_driverless()
    except Exception as e:
        log("       (couldn't check Windows drivers: %s)" % e)
        return False
    if not missing:
        return False
    log("       %s: Windows left %d NDEV device(s) without the WinUSB driver;\n"
        "       reattaching it" % (why, len(missing)))
    if not _win_run_elevated_setup():
        log("       administrator prompt was declined or failed; run 'python undev.py setup'")
        return False
    time.sleep(1.0)
    left = _win_driverless()
    log("       WinUSB reattached" if not left else
        "       %d device(s) still without WinUSB" % len(left))
    return True


def cmd_setup(args, fw):
    if sys.platform.startswith("linux"):
        _setup_linux(args.remove)
    elif os.name == "nt":
        try:
            _setup_windows(args.remove)
        finally:
            if args.pause:
                input("\nPress Enter to close this window.")
    else:
        print("No driver setup is needed on this system; libusb can use the NDEV directly.")


# --------------------------------------------------------------------------
# Device discovery / bring-up
# --------------------------------------------------------------------------
def find_devices():
    usb = _usb()
    devs = []
    try:
        for pid in (PID_DI, PID_EXI):
            for d in usb.core.find(find_all=True, idVendor=NINTENDO_VID, idProduct=pid,
                                   backend=_backend()):
                devs.append(d)
    except usb.core.NoBackendError:
        sys.exit("no libusb library found.  Install it with:  pip install libusb-package\n"
                 "(on Linux, your distribution's libusb-1.0 package also works)")
    return devs


# EXI TO USB debug-output patch -------------------------------------------------
# Nintendo's EXI TO USB program only connects to USB when port A bit 5 goes low (or the
# host sets XRAM 0xE1FF), and its UART0 interrupt (115200 8N1, the console's serial
# format) stores just the first 128 received bytes at 0xE000 and nothing ever reads them.
# undev patches it in RAM before starting it (a power cycle undoes it):
EXI1_MD5 = "30e678369b1cbca7dc283b2debe061b9"
UART_RING, UART_INDEX = 0x3E00, 0x3F00     # 256-byte ring + write index (unused RAM)
EXI1_PATCHES = [
    (0x0150, "a285b3", "d30000",
     "connect to USB at startup instead of waiting for port A bit 5 to go low"),
    (0x0D33, "7480252d401ae52c2400f582e434e0f583e599f0052ce52cb48003752c00052d",
     "852c8275833ee599f0052c903f00e52cf0800d" + "00" * 13,
     "keep UART0 bytes in a 256-byte ring at 0x3E00, write index at 0x3F00"),
]


def patch_exi_to_usb(image):
    """Return the patched EXI TO USB program, or None if it isn't the known one."""
    if hashlib.md5(image).hexdigest() != EXI1_MD5:
        return None
    img = bytearray(image)
    for off, old, new, _why in EXI1_PATCHES:
        old, new = bytes.fromhex(old), bytes.fromhex(new)
        if img[off:off + len(old)] != old or len(old) != len(new):
            return None
        img[off:off + len(new)] = new
    return bytes(img)


class UartReader:
    """Reads the console's debug output (OSReport) from a patched EXI TO USB chip.

    The console's EUART library writes OSReport text to EXI channel 0, device 1; the
    EXI FPGA sends it out as 115200 8N1 serial. If EXI TO USB's UART0 receives that line,
    the patched program keeps it in a 256-byte ring that this polls with vendor
    request 0x0B (XRAM read, at most 64 bytes per request)."""

    def __init__(self, dev):
        self.dev = dev
        self.last = None

    def _read(self, addr, n):
        return bytes(self.dev.ctrl_transfer(0xC0, REQ_MEM_READ, 0, addr, n, 1000))

    def poll(self):
        """New bytes since the last call (b"" if none)."""
        idx = self._read(UART_INDEX, 1)[0]
        if self.last is None:
            self.last = 0                 # the index starts at 0 when the program starts
        n = (idx - self.last) & 0xFF
        out = bytearray()
        pos = self.last
        while n:
            take = min(n, 64, 256 - pos)
            out += self._read(UART_RING + pos, take)
            pos = (pos + take) & 0xFF
            n -= take
        self.last = idx
        return bytes(out)


def peek_uart_buffers():
    """[(chip, bytes)]: the first bytes each running chip's UART0 received since it started
    (Nintendo's unpatched programs keep the first 128 at 0xE000; a patched EXI TO USB keeps
    a ring at 0x3E00).  A diagnostic for finding which chip hears the console's serial line."""
    out = []
    for d in find_devices():
        dev = FX2Device(d)
        if not dev.firmware_running:
            continue
        kind = _kind(dev)
        try:
            data = b""
            for a in range(0, 128, 64):
                data += bytes(d.ctrl_transfer(0xC0, REQ_MEM_READ, 0, 0xE000 + a, 64, 1000))
            out.append((kind + " 0xE000", data))
            if kind == "EXI TO USB":
                ring = b""
                for a in range(0, 256, 64):
                    ring += bytes(d.ctrl_transfer(0xC0, REQ_MEM_READ, 0, UART_RING + a, 64, 1000))
                idx = bytes(d.ctrl_transfer(0xC0, REQ_MEM_READ, 0, UART_INDEX, 1, 1000))[0]
                out.append((kind + " ring (index %d)" % idx, ring))
        except Exception as e:
            out.append((kind, ("error: %s" % e).encode()))
        finally:
            _release(d)
    return out


def keep_usb_ids(image, pid, bcd):
    """Patch the program's USB device descriptor to report `bcd` (the chip's
    pre-program bcdDevice).  Windows ties a manually assigned WinUSB driver to
    the exact hardware ID, which includes the revision; if the ID changed after
    loading, Windows would drop WinUSB and undev could no longer see the chip.
    Returns (patched_image, number_of_descriptors_patched)."""
    img = bytearray(image)
    sig = b"\x7e\x05" + bytes((pid & 0xFF, pid >> 8))
    n, i = 0, img.find(b"\x12\x01")
    while i >= 0:
        if img[i + 8:i + 12] == sig:
            img[i + 12] = bcd & 0xFF
            img[i + 13] = bcd >> 8
            n += 1
        i = img.find(b"\x12\x01", i + 1)
    return bytes(img), n


def _kind(dev):
    if dev.pid == PID_DI:
        return "DI TO USB"
    return "Mr. EXI" if dev.exi_type == 2 else "EXI TO USB"


def bring_up(fw, verbose=True, settle=20.0, force_fpga=False, log=None, exi_patch=True):
    """Download FX2 firmware where needed, wait for re-enumeration, then load FPGAs.
    Returns True if every connected function ended up ready.  log: callable(str) to
    receive the progress lines instead of printing them (the GUI uses this)."""
    if log is None:
        log = print if verbose else (lambda *a: None)
    log("undev %s" % UNDEV_VERSION)
    try:
        fw.check()
    except RuntimeError as e:
        log("ERROR: %s" % e)
        return False
    if os.name == "nt":
        _win_reattach(log, "before loading")
    devs = [FX2Device(d) for d in find_devices()]
    if not devs:
        log("No NDEV USB devices found. Is the NDEV on, with its USB cables connected?\n"
            "(On Windows, run 'python undev.py setup' first.)")
        return False
    for dev in devs:
        log("found  %-10s  %s" % (_kind(dev), dev.describe()))

    # 1. USB chip programs
    loaded = []
    exi_patched = False
    for dev in devs:
        if dev.firmware_running:
            continue
        if dev.pid == PID_DI:
            image = fw.get("di_fx2")
        else:
            image = fw.get("exi_fx2_type2" if dev.exi_type == 2 else "exi_fx2_type1")
        log("load   %-10s  USB chip program, %d bytes" % (_kind(dev), len(image)))
        extra = ()
        if dev.pid != PID_DI and dev.exi_type == 1 and exi_patch:
            patched = patch_exi_to_usb(image)
            if patched:
                image, extra = patched, [(UART_INDEX, b"\x00")]
                exi_patched = True
                log("       patched: connects at startup and keeps the console's debug output for undev")
            else:
                log("       (unknown EXI TO USB program: not patched)")
        if os.name == "nt":
            image, n = keep_usb_ids(image, dev.pid, dev.bcd)
            if n:
                log("       keeping USB ID revision %04X so Windows keeps the WinUSB driver" % dev.bcd)
        try:
            dev.dev.set_configuration()
        except Exception:
            pass
        try:
            dev.load_fx2_firmware(image, extra)
        except Exception as e:
            log("ERROR: %s: upload failed: %s" % (_kind(dev), e))
            log("       (the chip was left halted; power-cycle the NDEV before retrying)")
            if _kind(dev) == "EXI TO USB":
                continue                  # optional: carry on with the others
            return False
        log("       written and verified, starting it")
        loaded.append(_kind(dev))
        _release(dev.dev)
    for dev in devs:          # drop every handle before looking the chips up again
        _release(dev.dev)

    # 2. wait for the loaded chips to come back running their program
    if loaded:
        log("wait   for the USB chips to reconnect (up to %d s)" % settle)
        start = time.time()
        deadline = start + settle
        last = None
        reattached = 0
        while True:
            time.sleep(0.5)
            now = {}
            for d in find_devices():
                x = FX2Device(d)
                now[_kind(x)] = "ready" if x.firmware_running else "no program"
            state = ", ".join("%s: %s" % (k, now.get(k, "not present")) for k in loaded)
            if state != last:
                log("       %s" % state)
                last = state
            needed = [k for k in loaded if k != "EXI TO USB"]
            if all(now.get(k) == "ready" for k in needed):
                break
            # Windows drops the hand-assigned WinUSB driver whenever a chip
            # reconnects; once they've had time to reappear, put it back.
            if (os.name == "nt" and reattached < 2 and time.time() - start > 3.0
                    and any(k not in now for k in loaded)):
                if _win_reattach(log, "after reconnect"):
                    reattached += 1
                    deadline = time.time() + settle
                    last = None
            if time.time() > deadline:
                log("WARNING: not every required USB chip came back running its program.\n"
                    "  If a device is 'not present', Windows may still be installing it, or it\n"
                    "  needs its driver: run 'python undev.py setup', then 'init' again.")
                break

    # 3. FPGAs: DI's own, and the shared EXI FPGA through Mr. EXI.
    # Each chip is looked up fresh right before use and given a few seconds to
    # answer: on Windows a driver reattachment can still be restarting a chip.
    why = {}
    reattach_left = [2]

    def ready_dev(kind, wait):
        end = time.time() + wait
        seen = False
        start = time.time()
        while True:
            seen_now = False
            for d in find_devices():
                x = FX2Device(d)
                if _kind(x) == kind:
                    seen = seen_now = True
                    if x.firmware_running:
                        return x, True
                    why[kind] = "present but doesn't answer (%s)" % getattr(x, "probe_error", "?")
            if not seen_now:
                why[kind] = "not visible to undev"
                if (os.name == "nt" and reattach_left[0] and time.time() - start > 1.0
                        and _win_reattach(log, "before %s's FPGA" % kind)):
                    reattach_left[0] -= 1
                    end = max(end, time.time() + 5.0)
            if time.time() > end:
                return None, seen
            time.sleep(0.5)

    ok = True
    present = {}
    kinds = set(_kind(FX2Device(d)) for d in find_devices()) | set(loaded)
    for kind in ("DI TO USB", "Mr. EXI", "EXI TO USB"):
        if kind not in kinds:
            continue
        optional = kind == "EXI TO USB"
        dev, seen = ready_dev(kind, 2.0 if optional and not exi_patched else 8.0)
        if dev is None:
            if not seen and kind not in loaded:
                continue
            if optional:
                present[kind] = "program not running (optional; only needed for debug output)"
            else:
                present[kind] = "NO PROGRAM: %s" % why.get(kind, "unknown")
                ok = False
            continue
        present[kind] = "program running"
        if optional:
            if exi_patched:
                present[kind] += " (patched for debug output: 'undev.py console')"
            continue
        name = "DI FPGA" if kind == "DI TO USB" else "EXI FPGA"
        bit = fw.get("di_fpga" if kind == "DI TO USB" else "exi_fpga")
        for attempt in (1, 2):
            try:
                dev.open()
                try:
                    status = dev.vin(REQ_FPGA, FPGA_STATUS, 0, 1)[0]
                    if status and not force_fpga:
                        log("fpga   %-10s  %s status reads DONE (0x%02X): already configured, skipped\n"
                            "       (if the NDEV still won't boot, run 'init --force-fpga')"
                            % (kind, name, status))
                        present[kind] += ", " + name + " reported done"
                        break
                    log("fpga   %-10s  loading %s (%d bytes)%s" % (
                        kind, name, len(bit), " [forced]" if status else ""))
                    dev.configure_fpga(bit)
                    log("       %s: DONE" % name)
                    present[kind] += ", " + name + " loaded"
                    break
                finally:
                    try:
                        dev.close()
                    except Exception:
                        pass
            except RuntimeError as e:
                log("ERROR: %s: %s" % (name, e))
                present[kind] += ", " + name + " FAILED"
                ok = False
                break
            except Exception as e:          # USB link reset under us
                if attempt == 2:
                    log("ERROR: %s: lost contact with %s (%s)" % (name, kind, e))
                    present[kind] += ", " + name + " FAILED"
                    ok = False
                    break
                log("       lost contact with %s (%s); finding it again" % (kind, e))
                dev, _ = ready_dev(kind, 8.0)
                if dev is None:
                    log("ERROR: %s did not come back" % kind)
                    present[kind] = "NO PROGRAM"
                    ok = False
                    break

    # 4. summary
    if not ok and os.name == "nt" and verbose:
        try:
            _win_report()
        except Exception:
            pass
    log("\nSummary:")
    for kind in ("DI TO USB", "Mr. EXI", "EXI TO USB"):
        missing = "DID NOT COME BACK after loading" if kind in loaded else "not connected"
        log("  %-10s  %s" % (kind, present.get(kind, missing)))
    if any(k not in present for k in loaded if k != "EXI TO USB"):
        ok = False
    elif "DI TO USB" not in present:
        log("  -> DI TO USB isn't connected: the console will see no disc drive.")
        ok = False
    if "Mr. EXI" not in present and "Mr. EXI" not in loaded:
        log("  -> Mr. EXI isn't connected: the EXI FPGA can't be loaded and 'reset' won't work.")
    return ok


def pick(pid, serial=None, exi_type=None):
    for d in find_devices():
        if d.idProduct != pid:
            continue
        cls = DIBridge if pid == PID_DI else ExiBridge
        dev = cls(d)
        if not dev.firmware_running:
            continue
        if exi_type is not None and dev.exi_type != exi_type:
            continue
        if serial is not None:
            dev.open() if pid == PID_EXI else FX2Device.open(dev)
            if dev.serial_number() != serial:
                dev.close()
                continue
        return dev
    return None


# --------------------------------------------------------------------------
# Disc image
# --------------------------------------------------------------------------
class DiscImage:
    """Raw disc image.  header=0x8000 mimics DlfFile.dll's handling of .gcm/.rvm."""

    def __init__(self, path, header=0, disc_size=None):
        self.path = path
        self.f = open(path, "rb")
        self.header = header
        self.f.seek(0, 2)
        self.data_size = self.f.tell() - header
        self.size = disc_size if disc_size else self.data_size
        self.plain = None       # a password-protected master's first 0x20000 bytes, unscrambled
        self.unlocked_by = None  # how: 'password', 'padding' or 'rebuilt' (see _unlock_master)

    def read(self, offset, length):
        """Returns (data, ok).  Bytes past the end of the file are zeros."""
        out = b""
        if offset < self.data_size:
            self.f.seek(self.header + offset)
            out = self.f.read(min(length, self.data_size - offset))
        ok = offset + length <= self.size
        if len(out) < length:
            out += b"\x00" * (length - len(out))
        if self.plain is not None and offset < len(self.plain):
            k = min(length, len(self.plain) - offset)
            out = self.plain[offset:offset + k] + out[k:]
        return out, ok

    def describe(self):
        lines = ["raw image, %d bytes of data, header skip %#x%s" % (
            self.data_size, self.header, ", password-protected (unlocked%s)" % {
                "password": " with the password", "padding": " without the password",
                "rebuilt": ": disc header rebuilt from the game partition"}.get(self.unlocked_by, "")
            if self.plain is not None else "")]
        h = self.read(0, 0x40)[0]
        kind = _disc_magic(h)
        if kind:
            lines.append("  %s disc, game id %s  title %r" % (
                "Wii" if kind == "wii" else "GameCube", h[0:6].decode("latin-1", "replace"),
                h[0x20:0x40].split(b"\0")[0].decode("latin-1", "replace")))
        if kind == "gc":
            lines.append("  audio streaming %s" % ("on, buffer size %d" % ((h[9] & 0x0F) or 10)
                                                   if h[8] else "off"))
        return lines


class RpfError(Exception):
    pass


class RpfImage:
    """
    .rpf "packed" development disc (format worked out from two sample files).

    A sparse copy of an unencrypted, unhashed Wii development disc:

      0x00 u32 LE  magic 0xE0F92B6A
      0x08 u32 LE  table offset (0x20)
      0x10 u32 LE  0x20 in every sample (meaning unknown)
      0x14 u32 LE  entry count N (includes a final end marker)
      0x18 u32 LE  data base = table offset + 24*N
      table        N x {u64 address, u64 data offset, u64 length}, little-endian
      data base +0 raw disc bytes 0 .. (entry 0's data offset), i.e. disc header,
                   partition table, update partition, game partition header
      then         each entry's bytes, back to back in table order

    Entry addresses are offsets inside the game partition's data area
    (entry 0 = its system area: boot.bin, bi2, apploader, DOL, FST); data
    offsets are relative to the data base.  The last entry is an end marker
    (address 0xFF7C0000, so partition data start + address = 4 GiB).
    Partition data is assumed to be contiguous on the emulated disc (the disc
    header disables hashing and encryption) - not yet confirmed on hardware.
    """

    MAGIC = 0xE0F92B6A
    ENTRY = struct.Struct("<3Q")

    def __init__(self, path):
        self.path = path
        self.f = open(path, "rb")
        self.f.seek(0, 2)
        self.file_size = self.f.tell()
        self.f.seek(0)
        hdr = self.f.read(0x20)
        if len(hdr) < 0x20:
            raise RpfError("file too short for an .rpf header")
        w = struct.unpack("<8I", hdr)
        if w[0] != self.MAGIC:
            raise RpfError("not an .rpf (magic %08X)" % w[0])
        self.table_off, self.count, self.base = w[2], w[5], w[6]
        self.unknown_10 = w[4]
        if self.count < 2 or self.base != self.table_off + self.ENTRY.size * self.count:
            raise RpfError("inconsistent header: %d entries, table %#x, data base %#x"
                           % (self.count, self.table_off, self.base))
        self.f.seek(self.table_off)
        raw = self.f.read(self.ENTRY.size * self.count)
        ents = [self.ENTRY.unpack_from(raw, i * self.ENTRY.size) for i in range(self.count)]
        self.end_marker = ents[-1]
        self.entries = ents[:-1]
        if self.end_marker[1] + self.base != self.file_size:
            raise RpfError("end marker does not point at the end of the file "
                           "(%#x + %#x != %#x)" % (self.end_marker[1], self.base, self.file_size))
        for a, b in zip(self.entries, ents[1:]):
            if a[1] + a[2] != b[1]:
                raise RpfError("entry data is not contiguous at data offset %#x" % a[1])
        # raw disc prefix = everything before the first entry's data
        self.prefix_len = self.entries[0][1]
        self.part_data = self._find_game_partition_data()
        self.size = self.part_data + self.end_marker[0]
        self.sorted = sorted(self.entries)
        self.starts = [e[0] for e in self.sorted]
        for a, b in zip(self.sorted, self.sorted[1:]):
            if a[0] + a[2] > b[0]:
                raise RpfError("entries overlap at partition offset %#x" % b[0])

    # -- raw access -------------------------------------------------------
    def _raw(self, off, n):
        self.f.seek(self.base + off)
        return self.f.read(n)

    def _find_game_partition_data(self):
        """Disc offset where the game partition's data starts (0x840000 in the samples)."""
        try:
            cnt, tbl = struct.unpack(">II", self._raw(0x40000, 8))
            tbl <<= 2
            for i in range(min(cnt, 8)):
                po, ptype = struct.unpack(">II", self._raw(tbl + 8 * i, 8))
                if ptype == 0:
                    part = po << 2
                    doff = struct.unpack(">I", self._raw(part + 0x2B8, 4))[0] << 2
                    if 0 < part + doff <= self.prefix_len + 0x100000:
                        return part + doff
        except struct.error:
            pass
        return self.prefix_len            # fall back to what the layout implies

    def read_partition(self, poff, length):
        """Bytes from the game partition's data area; gaps read as zeros."""
        out = bytearray(length)
        end = poff + length
        i = max(0, bisect.bisect_right(self.starts, poff) - 1)
        while i < len(self.sorted):
            addr, doff, ln = self.sorted[i]
            if addr >= end:
                break
            lo, hi = max(poff, addr), min(end, addr + ln)
            if lo < hi:
                self.f.seek(self.base + doff + (lo - addr))
                chunk = self.f.read(hi - lo)
                out[lo - poff:lo - poff + len(chunk)] = chunk
            i += 1
        return bytes(out)

    # -- DiscImage interface ----------------------------------------------
    def read(self, offset, length):
        """Returns (data, ok) for absolute disc offsets, like DiscImage.read."""
        out = bytearray()
        pos, end = offset, offset + length
        while pos < end:
            if pos < self.prefix_len and pos < self.part_data:
                n = min(end, self.prefix_len, self.part_data) - pos
                chunk = self._raw(pos, n)
                out += chunk + b"\x00" * (n - len(chunk))
            elif pos >= self.part_data:
                out += self.read_partition(pos - self.part_data, end - pos)
                pos = end
                break
            else:                         # between prefix and partition data
                n = min(end, self.part_data) - pos
                out += b"\x00" * n
            pos += n
        return bytes(out), offset + length <= self.size

    # -- inspection -------------------------------------------------------
    def disc_header(self):
        h = self._raw(0, 0x80)
        return {"game_id": h[0:6].decode("ascii", "replace"),
                "wii_magic": struct.unpack(">I", h[0x18:0x1C])[0] == 0x5D1C9EA3,
                "title": h[0x20:0x60].split(b"\0")[0].decode("latin-1"),
                "hash_disabled": h[0x60] != 0, "crypto_disabled": h[0x61] != 0}

    def fst_files(self):
        """[(partition offset, length, path)] from the game partition's FST."""
        boot = self.read_partition(0, 0x440)
        dol, fst, fst_size = (x << 2 for x in struct.unpack(">III", boot[0x420:0x42C]))
        fstb = self.read_partition(fst, fst_size)
        n = struct.unpack(">I", fstb[8:12])[0]
        strtab = 12 * n
        files, stack = [], [(n, "")]
        for i in range(1, n):
            while stack and i >= stack[-1][0]:
                stack.pop()
            t, o, l = struct.unpack(">III", fstb[12 * i:12 * i + 12])
            name = fstb[strtab + (t & 0xFFFFFF):].split(b"\0")[0].decode("latin-1")
            parent = stack[-1][1] if stack else ""
            if t >> 24:
                stack.append((l, parent + name + "/"))
            else:
                files.append((o << 2, l, parent + name))
        return files, (dol, fst, fst_size)

    def verify(self):
        """Cross-check the table against the FST. Returns a list of problems."""
        problems = []
        if self.entries[0][0] != 0:
            problems.append("first entry is not the partition system area")
        files, (dol, fst, fst_size) = self.fst_files()
        if fst + fst_size > self.entries[0][2] and self.entries[0][0] == 0:
            problems.append("FST extends past the system-area entry")
        for off, ln, name in files:
            if ln == 0:
                continue
            i = bisect.bisect_right(self.starts, off) - 1
            if i < 0 or not (self.sorted[i][0] <= off and off + ln <= self.sorted[i][0] + self.sorted[i][2]):
                problems.append("file not covered by an entry: %s" % name)
        return problems, len(files)

    def describe(self):
        h = self.disc_header()
        lines = ["packed development disc (.rpf)",
                 "  game id %s  title %r" % (h["game_id"], h["title"]),
                 "  Wii disc magic %s, hashing %s, encryption %s" % (
                     "ok" if h["wii_magic"] else "MISSING",
                     "off" if h["hash_disabled"] else "ON",
                     "off" if h["crypto_disabled"] else "ON"),
                 "  %d entries + end marker, data base %#x, raw disc prefix %#x bytes" % (
                     len(self.entries), self.base, self.prefix_len),
                 "  game partition data at disc %#x, emulated disc size %#x" % (
                     self.part_data, self.size)]
        if not (h["hash_disabled"] and h["crypto_disabled"]):
            lines.append("  WARNING: disc header enables hashing/encryption; undev serves it as-is")
        return lines


RVM_PASSWORDS = {}          # password-protected masters: normalised path -> password (this session only)
RVM_TABLE_DIRS = []         # more places to look for the SDK's makervm.dll (the GUI's NDEV folder)


def _pw_key(path):
    return os.path.normcase(os.path.abspath(path))


def remember_password(path, password):
    """Use `password` for the password-protected master at `path` from now on (in memory)."""
    RVM_PASSWORDS[_pw_key(path)] = password


def open_image(path, header=None, disc_size=None, password=None):
    """Picks the right reader for a disc source: .rpf (by its magic), .dlf, or a raw image.
    .rvm/.gcm master images start with a 0x8000-byte header, like ODEM's DlfFile.dll reads them.
    A password-protected master (makervm -e) needs its password: `password`, or one given to
    remember_password(); undevlib.rvmcrypt.RvmLocked says what's missing."""
    with open(path, "rb") as f:
        head = f.read(4)
    if len(head) == 4 and struct.unpack("<I", head)[0] == RpfImage.MAGIC:
        return RpfImage(path)
    ext = os.path.splitext(path)[1].lower()
    if ext == ".dlf" or head[:1] in (b"v", b"V") and head[1:4].replace(b".", b"").isdigit():
        from undevlib.discbuild import DlfImage
        return DlfImage(path)
    if ext == ".wbfs" or head == b"WBFS":
        from undevlib.retail import WbfsImage
        return WbfsImage(path)
    if header is None:
        header = master_header(path, ext)
    img = DiscImage(path, header=header, disc_size=disc_size)
    if header == 0x8000:
        from undevlib import rvmcrypt
        img.f.seek(0)
        if rvmcrypt.is_protected(img.f.read(rvmcrypt.FLAG + 1)):
            _unlock_master(img, path, password, rvmcrypt)
    return img


def _unlock_master(img, path, password, rvmcrypt):
    """Unscramble a password-protected master's first 0x20000 bytes (img.plain). In order: a
    password given or remembered, then without one: the zero-padding pad (needs makervm.dll's
    table), then, without the table, a Wii disc header rebuilt from the game partition. Sets
    img.unlocked_by to 'password', 'padding' or 'rebuilt'; RvmLocked if none works."""
    name = os.path.basename(path)
    pw = password if password is not None else RVM_PASSWORDS.get(_pw_key(path))
    table = rvmcrypt.find_table(list(RVM_TABLE_DIRS) + search_dirs())
    img.f.seek(img.header)
    scrambled = img.f.read(rvmcrypt.SIZE)
    plain, how = None, None
    if table is not None:
        if pw is not None:
            plain, how = rvmcrypt.unlock(scrambled, pw, table), "password"
        if plain is None:
            plain, how = rvmcrypt.unlock_without_password(scrambled, table), "padding"
    else:
        plain, how = _rebuild_wii_start(img, path), "rebuilt"
    if plain is None:
        if table is None:
            raise rvmcrypt.RvmLocked("%s is password-protected, and undev needs makervm.dll from your Revolution "
                                     "SDK (X86/bin) to open it: put the SDK next to undev or in the NDEV folder"
                                     % name, "table")
        raise rvmcrypt.RvmLocked(("wrong password for %s" % name) if pw is not None else
                                 ("%s is password-protected (makervm -e) and undev couldn't open it without the "
                                  "password: give it (--password, or undev asks in the window)" % name),
                                 "wrong" if pw is not None else "password")
    img.plain = plain[:max(0, min(len(plain), img.data_size))]
    img.unlocked_by = how


def _rebuild_wii_start(img, path):
    """A Wii master's first 0x20000 bytes without makervm.dll: the disc header is the game
    partition's boot.bin (its first 0x420 bytes; the rest of the area is zeros on the discs
    Nintendo's tools make), and the partition itself isn't scrambled. None if it isn't a Wii
    disc or boot.bin can't be read (an encrypted partition needs a key file)."""
    from undevlib.rvmcrypt import SIZE, WII_MAGIC
    try:
        t = img.read(0x40000, 0x20)[0]
        pofs = None
        for g in range(4):
            cnt, tab = struct.unpack(">II", t[8 * g:8 * g + 8])
            ents = img.read(tab << 2, 8 * min(cnt, 64))[0] if cnt and tab << 2 >= SIZE else b""
            for k in range(0, len(ents), 8):
                po, typ = struct.unpack(">II", ents[k:k + 8])
                if typ == 0 and pofs is None and po << 2 >= SIZE:
                    pofs = po << 2
        if pofs is None:
            return None
        part = pofs + (struct.unpack(">I", img.read(pofs + 0x2B8, 4)[0])[0] << 2)
        boot = None
        for at in (0, 0x400):                       # hashing off / on
            b = img.read(part + at, 0x440)[0]
            if b[0x18:0x1C] == WII_MAGIC:
                boot = b
                break
        if boot is None:                            # an encrypted partition: try the key files
            from undevlib import retail
            dirs = [os.path.dirname(os.path.abspath(path))] + list(RVM_TABLE_DIRS) + search_dirs()
            tk, _ = retail.unlock_partition(lambda o, n: img.read(o, n)[0], pofs, part, retail.key_files(dirs))
            if tk is not None:
                boot = retail.partition_reader(lambda o, n: img.read(o, n)[0], part, tk)(0, 0x440)
        if boot is None or boot[0x18:0x1C] != WII_MAGIC:
            return None
        return boot[:0x420] + bytes(SIZE - 0x420)
    except Exception:
        return None


def _disc_magic(h):
    """'wii', 'gc' or None for the first 0x20 bytes of a disc header."""
    if len(h) >= 0x20:
        if h[0x18:0x1C] == b"\x5d\x1c\x9e\xa3":
            return "wii"
        if h[0x1C:0x20] == b"\xc2\x33\x9f\x3d":
            return "gc"
    return None


def master_header(path, ext=None):
    """Bytes to skip before the disc starts: 0x8000 for a master image (.rvm, and the .gcm
    files GameCube mastering tools write), 0 for a raw dump. Decided by where the disc magic
    is, so a raw .gcm (what Dolphin and most dumpers call a plain image) works too."""
    ext = (ext or os.path.splitext(path)[1]).lower()
    with open(path, "rb") as f:
        at0 = f.read(0x20)
        f.seek(0x8000)
        at8k = f.read(0x20)
    order = (0x8000, 0) if ext in (".rvm", ".gcm") else (0, 0x8000)
    for off in order:
        if _disc_magic(at8k if off else at0):
            return off
    return order[0]


# --------------------------------------------------------------------------
# DVD streaming audio (what ODEM.exe does with the DI bridge's audio FIFO)
# --------------------------------------------------------------------------
STREAM_BLOCK = 0x8000       # disc bytes ODEM fetches at a time
STREAM_VALUES = 0xE000      # 16-bit PCM values a block decodes to (56 per 32-byte frame, L/R)
STREAM_UNIT = 0x1C000       # ODEM's buffer unit: one block of PCM, in bytes
DTK_COEFS = ((0, 0), (60, 0), (115, -52), (98, -55))


def dtk_decode(hist, data, nvals=STREAM_VALUES):
    """Decode streamed disc audio (Nintendo's DTK ADPCM) the way ODEM.exe does.

    Each 32-byte frame is a left and a right header byte (each repeated once), then 28
    bytes holding one 4-bit sample per channel (low nibble left). A frame gives 56 values,
    interleaved L, R. ODEM's quirks are kept: a frame whose header copies differ ends the
    block (the rest is silence), and the filter history in `hist` ([L1, L2, R1, R2]) carries
    on from block to block. Returns nvals little-endian int16 values, zero-padded."""
    out = array.array("h", bytes(2 * nvals))
    lh1, lh2, rh1, rh2 = hist
    n, p, o = len(data), 0, 0
    while p < n and o + 56 <= nvals:
        size = min(32, n - p)
        if size < 4:
            break
        hl, hr = data[p], data[p + 1]
        if hl != data[p + 2] or hr != data[p + 3]:
            break
        lc1, lc2 = DTK_COEFS[(hl >> 4) & 3]
        rc1, rc2 = DTK_COEFS[(hr >> 4) & 3]
        ls, rs = (hl & 15) + 16, (hr & 15) + 16
        # each nibble's contribution, ((nibble << 28) >> shift) << 6, for this frame
        lt = [((((v << 28) ^ 0x80000000) - 0x80000000) >> ls) << 6 for v in range(16)]
        rt = [((((v << 28) ^ 0x80000000) - 0x80000000) >> rs) << 6 for v in range(16)]
        q = o
        for b in data[p + 4:p + size]:
            x = (lh1 * lc1 + lh2 * lc2 + 32) >> 6
            if x < -0x200000:
                x = -0x200000
            elif x > 0x1FFFFF:
                x = 0x1FFFFF
            lh2 = lh1
            lh1 = lt[b & 15] + x
            v = lh1 >> 6
            out[q] = -32768 if v < -32768 else 32767 if v > 32767 else v
            x = (rh1 * rc1 + rh2 * rc2 + 32) >> 6
            if x < -0x200000:
                x = -0x200000
            elif x > 0x1FFFFF:
                x = 0x1FFFFF
            rh2 = rh1
            rh1 = rt[b >> 4] + x
            v = rh1 >> 6
            out[q + 1] = -32768 if v < -32768 else 32767 if v > 32767 else v
            q += 2
        p += size
        o += 56
    hist[:] = [lh1, lh2, rh1, rh2]
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


class AIWriter:
    """ODEM's audio-FIFO writer: decoded blocks go straight to the DI bridge's audio FIFO
    (EP 0x08) while it reports room (AI FIFO control bit 0x80), else they wait in a queue
    that's drained one block at a time, 0.5 s apart (10 ms checks while it's full).
    ODEM runs this on its own thread; undev calls tick() from the drive loop instead."""
    WRITE_GAP, CHECK_GAP = 0.5, 0.01

    def __init__(self, di):
        self.di = di
        self.queue = collections.deque()
        self.next = 0.0
        self.written = 0                    # PCM bytes sent to the console

    def room(self):
        return self.di.reg_read1(AI_FIFO_CTL) & 0x80

    def _write(self, pcm):
        self.di.write_ai_fifo(pcm)
        self.written += len(pcm)

    def enqueue(self, pcm):
        if not self.queue and self.room():
            self._write(pcm)
        else:
            self.queue.append(pcm)

    def flush(self):
        self.queue.clear()

    def queued(self):
        """ODEM's buffer level: the FIFO's byte count plus the queued blocks' value counts
        (ODEM adds the two units as they are, and its pacing is tuned to that)."""
        return self.di.reg_read1(AI_FIFO_COUNT) * 8 + sum(len(p) // 2 for p in self.queue)

    def tick(self, now=None):
        now = time.monotonic() if now is None else now
        if now < self.next:
            return False
        if self.queue and self.room():
            self._write(self.queue.popleft())
            self.next = now + self.WRITE_GAP
            return True
        self.next = now + self.CHECK_GAP
        return False


CACHE_RING = 0x100000       # ODEM's read-ahead cache: 1 MiB
CACHE_BLOCK = 0x8000


class ReadCache:
    """ODEM's read-ahead cache: a 1 MiB ring holding a run of 32 KiB disc blocks.

    The drive fills it a block at a time when a read needs data it doesn't hold, and,
    while the console is idle, reads ahead after a read that stopped part-way through a
    block. Data already in the ring is sent without touching the disc, so it isn't held
    by Pause or failed by disc errors (ODEM empties the cache while retry errors are on).
    Field names follow ODEM's: start/end are the disc range held ([start, end), 0x208 and
    0x200), rd/wr the ring offsets of start and end (0x214, 0x210), last the ring offset
    just after the data last sent (0x218), and prefetch is ODEM's read-ahead flag (0x21c)."""

    def __init__(self):
        self.ring = bytearray(CACHE_RING)
        self.last = 0
        self.clear()

    def clear(self):
        """What a drive reset and 0xD9 Offset do (they leave `last` as it was)."""
        self.clear_range()
        self.prefetch = False

    def clear_range(self):
        """What ODEM's loop does while retry errors are on."""
        self.start = self.end = 0
        self.rd = self.wr = 0

    def holds(self, addr):
        return self.start <= addr < self.end

    def on_read(self, addr):
        """A read command: keep the cache if it holds addr (dropping the blocks before
        addr's), else start an empty cache at addr's block."""
        blk = addr & ~(CACHE_BLOCK - 1)
        if self.holds(addr):
            if blk != self.start:
                self.rd = (self.rd + blk - self.start) % CACHE_RING
                self.start = blk
            return True
        self.rd = self.wr = 0
        self.start = self.end = blk
        return False

    def fetch(self, img):
        """Read the disc block at self.end into the ring. Returns the bytes read."""
        data, ok = img.read(self.end, CACHE_BLOCK)
        n = CACHE_BLOCK if ok else max(0, min(CACHE_BLOCK, img.size - self.end))
        self.ring[self.wr:self.wr + n] = data[:n]
        if self.rd == self.wr and self.start != self.end:   # full: drop the oldest block
            self.start += CACHE_BLOCK
            self.rd += CACHE_BLOCK
            if self.rd >= CACHE_RING:
                self.rd = 0
        self.end += n
        self.wr += n
        if self.wr >= CACHE_RING:
            self.wr = 0
        return n

    def pos(self, addr):
        """Ring offset of disc address addr (which the cache holds), and how many bytes
        from there to the end of the cached data."""
        p = (self.rd - self.start + addr) & 0xFFFFFFFF
        if p >= CACHE_RING:
            p -= CACHE_RING
        avail = self.wr - p if self.wr > p else self.wr - p + CACHE_RING
        return p, avail

    def room_ahead(self):
        """ODEM's read-ahead test: False once the ring is full up to the block before the
        one last read from, and also (ODEM's quirk) when the last read ended exactly at
        the end of the cached data."""
        r = self.last & ~(CACHE_BLOCK - 1)
        if r == self.wr:
            return False
        return (r - CACHE_BLOCK if r else CACHE_RING - CACHE_BLOCK) != self.wr


# --------------------------------------------------------------------------
# DI drive emulator (behaviour of ODEM.exe's disc-command thread)
# --------------------------------------------------------------------------
class DriveEmulator:

    def __init__(self, di, image, loaded=True, verbose=False, out=print):
        self.out = out                      # where start() and log() lines go
        self.reads = 0                      # 0xA8 reads served (for the GUI)
        self.bytes_read = 0
        self.last_read = None               # (offset, length)
        self.di = di
        self.img = image
        self.verbose = verbose
        self.state = ST_ID_NOT_READ if loaded else ST_NO_DISC
        self.base = 0                       # set by 0xD9 "Offset"
        # cover: ODEM's phase (what RequestDiscStatus returns): 0 closed, 1 open, 3 moving
        self.cover_phase = 0 if loaded else 1
        self.cover_dir = 0                  # while moving: 0 opening (eject), 1 closing (load)
        self.cover_t0 = self.cover_dur = 0.0
        self.cover_time = COVER_SECONDS
        self._cover_req = False             # set by eject_load(), handled in the drive loop
        self._swap = None                   # (image, name) to put in once the cover is open
        self.disc_name = None
        # test controls (ODEM's Pause, error emulation and transfer-rate emulation)
        self.paused = False
        self.error_mode = None              # None, "retry" or "fatal"
        self.real_speed = False
        self.head = 0                       # byte offset after the last timed access (seek distance)
        self.deadline = None                # when the current read may complete (real speed)
        self.cache = ReadCache()
        self.cache_hits = 0                 # bytes sent from the read-ahead cache, and fetched
        self.cache_fetched = 0
        # disc access log for the GUI's monitor: (wall time, kind, offset, length, seconds,
        # bytes from the cache, error); the GUI pops from the left
        self.access = collections.deque(maxlen=50000)
        self._acc = None
        self.read_time = 0.0                # seconds spent on reads, and their bytes, for MB/s
        self.timed_bytes = 0
        self._t_read = None
        self.cur = None                     # the command being handled (for the error log)
        self._err_key, self._err_time, self._err_repeats = None, 0.0, 0
        self.last_error = 0
        self.err = None                     # per-command result (None = untouched)
        self.pending = None                 # [offset, remaining, subcmd] for 0xA8
        self.id_just_read = False           # gates 0xE4 AudioBufferConfig
        self.audio_cfg = False
        # DVD streaming audio (ODEM's 0x228-0x254 fields)
        self.audio_hi = 1                   # 0xE4 trigger level, in blocks
        self.audio_lo = 0                   # 0xE4 buffer size, in blocks (0 = not set)
        self.playing = False
        self.stream_next = 0                # 0xE1: where the next stream starts, and its length
        self.stream_next_len = 0
        self.stream_pos = 0                 # the stream being played
        self.stream_left = 0
        self.stream_err = 0                 # 0x311 or 0x563 after a stream stops on an error
        self.stream_done = 0                # set when the audio buffer ran dry
        self.stream_blocks = 0              # blocks decoded (for the GUI)
        self.dtk = [0, 0, 0, 0]
        self.ai = AIWriter(di)
        self.running = True

    def log(self, *a):
        if self.verbose:
            self.out(" ".join(str(x) for x in a))

    # lifecycle -------------------------------------------------------------
    def start(self):
        d = self.di
        d.ack_status(0xFFFF)
        d.set_control(0x3E)
        d.di_fifo_clear()
        d.di_fifo_enable(True)
        d.ai_fifo_enable(False)
        d.ai_fifo_clear()
        self.ai.flush()
        if self.cover_phase == 1:
            d.control_ex(0, 0x08)       # cover open
        else:
            d.control_ex(0x08, 0)       # cover closed
        try:
            sn = d.serial_number()
        except Exception:
            sn = None
        self.out("DI bridge ready: hardware revision %d, S/N %s, image %d bytes" % (
            d.fpga_version, "%08X" % sn if sn is not None else "?", self.img.size))

    def on_di_reset(self):
        self.log("DI reset from console")
        if self.state in (ST_READY, ST_DISC_CHANGED, ST_MOTOR_STOPPED):
            self.state = ST_ID_NOT_READ
        self.pending = None
        self.err = None
        self.last_error = 0
        self.id_just_read = False
        self.audio_cfg = False
        self.audio_lo = 0
        self.playing = False
        self.stream_err = self.stream_done = 0
        self.cache.clear()
        self._access_done(-1)               # a read the reset cut off
        d = self.di
        d.di_fifo_clear()
        d.di_fifo_enable(True)
        d.ai_fifo_clear()
        self.ai.flush()
        d.ai_fifo_enable(True)
        d.control_ex(0x06, 0x80)

    # controls, callable from any thread ------------------------------------
    @property
    def cover(self):
        return self.cover_phase

    def cover_status(self):
        return {0: "closed", 1: "open"}.get(self.cover_phase, "closing" if self.cover_dir else "opening")

    def eject_load(self):
        """ODEM's Eject/Load button: open the cover if it's closed, close it if it's open."""
        self._cover_req = True

    def swap(self, image, name=None):
        """Change discs: open the cover, put `image` in, close it again."""
        self._swap = (image, name or "another disc")

    def set_paused(self, on):
        if bool(on) != self.paused:
            self.paused = bool(on)
            self.out("reads paused: the console waits for disc data" if on else "reads resumed")

    def set_error_mode(self, mode):
        if mode not in ERROR_MODES:
            raise ValueError("error mode must be one of %s" % (ERROR_MODES,))
        if mode != self.error_mode:
            self.error_mode = mode
            self.out({None: "disc errors off",
                      "retry": "disc errors on (retry): every read fails with 'unrecovered read error'",
                      "fatal": "disc errors on (fatal): reads and seeks fail with 'motor stopped'"}[mode])

    def set_real_speed(self, on):
        if bool(on) != self.real_speed:
            self.real_speed = bool(on)
            self.out("real drive speed on: 3 MiB/s plus seek time" if on else "real drive speed off")

    @property
    def read_speed(self):
        """Average bytes per second while reading (None before the first read finishes)."""
        return self.timed_bytes / self.read_time if self.read_time > 0 else None

    # cover state machine (ODEM's, run every loop) ---------------------------
    def _cover_move(self, closing, now):
        self.cover_phase, self.cover_dir = 3, 1 if closing else 0
        self.cover_t0, self.cover_dur = now, self.cover_time

    def cover_tick(self):
        now = time.monotonic()

        def take():
            # ODEM takes a press only where it acts on it: one that comes as the cover
            # finishes moving waits for the next tick (and then moves it back)
            req, self._cover_req = self._cover_req, False
            return req
        if self._swap is not None:
            if self.cover_phase == 1:
                self.img, self.disc_name = self._swap
                self._swap = None
                self.head = 0
                self.cache.clear()
                self.out("disc changed to %s" % self.disc_name)
                self._cover_req = True              # and close the cover again
            elif not self._cover_req and (self.cover_phase == 0 or self.cover_dir == 1):
                self._cover_req = True              # open it (or turn round while closing)
        d = self.di
        if self.state not in (ST_COVER_OPEN, ST_NO_DISC):
            if take():
                self.state = ST_COVER_OPEN
                self._cover_move(False, now)
                d.control_ex(0, 0x18)
                self.out("cover opening (eject)")
        elif self.state == ST_NO_DISC:
            if take():
                self.state = ST_COVER_OPEN
                self._cover_move(True, now)
                d.control_ex(0, 0x18)
                self.out("cover closing (load)")
        elif self.cover_phase == 1:
            if take():
                self._cover_move(True, now)
                self.out("cover closing (load)")
        elif self.cover_phase == 3:
            elapsed = now - self.cover_t0
            if elapsed >= self.cover_dur:
                if self.cover_dir:
                    self.state, self.cover_phase = ST_DISC_CHANGED, 0
                    d.control_ex(0x18, 0)
                    self.out("cover closed: the console sees the disc change and resets the drive")
                else:
                    self.cover_phase = 1
                    d.control_ex(0x10, 0)
                    self.out("cover open")
            elif take():
                self.cover_dir ^= 1
                self.cover_t0, self.cover_dur = now, self.cover_time - elapsed
                self.out("cover %s instead" % ("closing" if self.cover_dir else "opening"))
        if self._err_repeats and now - self._err_time > 5:
            self._flush_errors()

    # errors, by name -----------------------------------------------------
    def _cmd_text(self):
        c = self.cur
        if not c:
            return ""
        op = DI_OPS.get(c[0], "command %02X" % c[0])
        if c[0] == 0xA8:
            return "%s at %#x, %#x bytes" % (op, (self.be32(c[4:8]) << 2) + self.base, self.be32(c[8:12]))
        if c[0] == 0xAB:
            return "%s to %#x" % (op, (self.be32(c[4:8]) << 2) + self.base)
        return op

    def report_error(self, code):
        """Log a drive error by name, once per run of identical errors."""
        now = time.monotonic()
        key = (code, self.cur[0] if self.cur else None)
        if key == self._err_key and now - self._err_time < 5:
            self._err_repeats += 1
            self._err_time = now
            return
        self._flush_errors()
        name, why = E_NAMES.get(code, ("unknown error", None))
        what = self._cmd_text()
        self.out("drive error %06X%s: %s%s" % (code, " (%s)" % what if what else "", name,
                                                ": " + why if why else ""))
        self._err_key, self._err_time = key, now

    def _flush_errors(self):
        if self._err_repeats:
            self.out("  (the same error %d more time%s)" % (self._err_repeats, "s" if self._err_repeats > 1 else ""))
        self._err_repeats = 0
        self._err_key = None

    def _wait_until(self, deadline):
        while self.running:
            left = deadline - time.perf_counter()
            if left <= 0:
                return
            time.sleep(min(left, 0.05))

    def poll_once(self):
        """One iteration of ODEM's loop. Returns True if something happened."""
        d = self.di
        self.cover_tick()
        cmd, regs = d.snapshot()
        st, fifo = regs[DI_STATUS // 2], regs[DI_FIFO_CTL // 2]
        busy = True
        if not st & 0x01:
            d.ack_status(0x01)
        elif not st & 0x02:
            d.ack_status(0x02)
        elif not st & 0x04:
            d.ack_status(0x04)
        elif not st & 0x10:
            d.ack_status(0x10)
        elif d.fpga_version < 3 and not st & 0x20 and self.pending is None:
            d.legacy_response_end()
        elif not st & 0x40:
            d.ack_status(0x40)
            self.on_di_reset()
        else:
            if self.error_mode == "retry":
                self.cache.clear_range()    # ODEM: no cached data while retry errors are on
            if self.pending is not None:
                busy = bool(fifo & 0x40) and self.pump()
            elif not st & 0x80:
                d.ack_status(0x80)
                self.dispatch(cmd)
            else:
                busy = False
                if self.playing:
                    busy = self.stream_refill()
                if self.cache.prefetch:
                    busy |= self.prefetch()
        if self.ai.queue:
            busy |= self.ai.tick()
        if self.err is not None:
            if self.err:
                self.report_error(self.err)
                d.control_ex(0, 0x04)       # assert ERROR
                d.control_ex(0, 0x80)       # end the command
            self.last_error = self.err
            self.err = None
        return busy

    def run(self, on_tick=None):
        """Serve until self.running is cleared. on_tick() is called about 10 times a second
        (the command line reads its keys there)."""
        idle_since = time.time()
        next_tick = 0.0
        try:
            while self.running:
                if self.poll_once():
                    idle_since = time.time()
                elif time.time() - idle_since > 0.2:
                    time.sleep(0.02)
                if on_tick and time.monotonic() >= next_tick:
                    on_tick()
                    next_tick = time.monotonic() + 0.1
        finally:
            self._flush_errors()

    # helpers ---------------------------------------------------------------
    def reply(self, data):
        self.di.write_di_fifo(data)

    def state_error(self):
        return {ST_COVER_OPEN: E_MEDIUM_NOT_PRESENT, ST_NO_DISC: E_MEDIUM_NOT_PRESENT,
                ST_DISC_CHANGED: E_MEDIUM_CHANGED, ST_MOTOR_STOPPED: E_MOTOR_STOPPED,
                ST_ID_NOT_READ: E_DISC_ID_NOT_READ}.get(self.state)

    # data pump for 0xA8 (ODEM's, with its read-ahead cache) ---------------------
    def pump(self):
        """Send the next piece of the pending read (up to the end of a 32 KiB block).
        Returns False if Pause holds it."""
        off, rem, sub = self.pending
        c = self.cache
        chunk = min(CACHE_BLOCK - (off & (CACHE_BLOCK - 1)), rem)
        blk = off & ~(CACHE_BLOCK - 1)
        cached = True
        if not c.holds(blk):
            # not in the cache: ODEM checks these, then reads the block from the disc
            e = (E_MEDIUM_REMOVAL_REQ if self.state == ST_COVER_OPEN else
                 E_MOTOR_STOPPED if self.state == ST_MOTOR_STOPPED else
                 E_UNRECOVERED_READ if self.error_mode == "retry" else
                 E_MOTOR_STOPPED if self.error_mode == "fatal" else
                 E_END_OF_USER_AREA if c.end >= self.img.size else None)
            if e:
                self.err = e
                self.pending = self.deadline = self._t_read = None
                self._access_done(e)
                return True
            if self.paused:
                return False                # ODEM's Pause: hold the read until it's released
            if c.end != blk:                # (only after the cache was emptied mid-read)
                c.on_read(blk)
            n = c.fetch(self.img)
            c.prefetch = n == CACHE_BLOCK
            self.cache_fetched += n
            cached = False
        p, avail = c.pos(off)
        timed = self.deadline is not None
        if avail < chunk:
            # past the end of the disc: what there is, then zeros
            self.err = E_END_OF_USER_AREA
            self._send(bytes(c.ring[p:p + avail]), timed)
            self.reply(bytes(chunk - avail))
            rem = 0
        else:
            rem -= chunk
            self._send(bytes(c.ring[p:p + chunk]), timed and rem == 0)
        if cached:
            self.cache_hits += chunk
            if self._acc:
                self._acc[4] += chunk
        c.last = p + chunk
        off += chunk
        if rem:
            self.pending = [off, rem, sub]
            return True
        self.pending = self.deadline = None
        if self._t_read is not None:
            self.read_time += time.perf_counter() - self._t_read
            self.timed_bytes += self._t_bytes
            self._t_read = None
        self._access_done(self.err if self.err else 0)
        if self.err in (None, 0) and self.last_error == 0:
            if sub == 1:
                self.state = ST_READY
                self.id_just_read = True
            else:
                self.id_just_read = False
        return True

    def _send(self, data, hold):
        """Send read data; with transfer-rate emulation the last 4 bytes wait until the
        read is due to finish (ODEM)."""
        if hold:
            if len(data) >= 8:
                self.reply(data[:-4])
                data = data[-4:]
            self._wait_until(self.deadline)
            self.deadline = None
        if data:
            self.reply(data)

    def prefetch(self):
        """ODEM's read-ahead, run while the console is idle: one more block into the ring."""
        c = self.cache
        if not c.room_ahead():
            return False
        if (self.state in (ST_COVER_OPEN, ST_MOTOR_STOPPED) or self.error_mode in ("retry", "fatal")
                or c.end >= self.img.size):
            c.prefetch = False
            return False
        if self.paused:
            return False
        n = c.fetch(self.img)
        self.cache_fetched += n
        if n != CACHE_BLOCK:
            c.prefetch = False
        return True

    def _access(self, kind, off, length, seconds=0.0, cached=0, err=0):
        self.access.append((time.time(), kind, off, length, seconds, cached, err))

    def _access_done(self, err):
        """Log the read that just finished, failed (err) or was cut off by a reset (-1)."""
        a, self._acc = self._acc, None
        if a:
            t, off, length, t0, cached = a
            self.access.append((t, "read", off, length, time.perf_counter() - t0, cached,
                                err if err else 0))

    # command dispatch ----------------------------------------------------
    def dispatch(self, c):
        self.di.control_ex(0x04, 0)         # de-assert ERROR for the new command
        op = c[0]
        self.cur = bytes(c)
        self.log("DICMD " + " ".join("%02X" % b for b in c))
        h = {0x12: self.c_inquiry, 0xA8: self.c_read, 0xAB: self.c_seek,
             0xE0: self.c_request_error, 0xE1: self.c_audio_stream,
             0xE2: self.c_audio_status, 0xE3: self.c_stop_motor,
             0xE4: self.c_audio_buffer_config, 0xD9: self.c_offset,
             0xDB: self.c_disc_status, 0xDC: self.c_zero4, 0xDD: self.c_set_max_rotation,
             0xDF: self.c_ser_meas, 0xDA: self.c_disc_info, 0xD2: self.c_stop_laser,
             0xD0: self.c_dvd_video, 0xD1: self.c_dvd_video, 0xAD: self.c_dvd_video,
             0xA4: self.c_dvd_video}.get(op)
        if c[0] == 0xF0 and c[1] == 0xFF:
            return self.c_test(c)
        if h is None:
            # ODEM forwards unknown opcodes to DiExtension.dll clients; with no
            # client attached we answer "invalid command" instead of hanging.
            self.err = E_INVALID_COMMAND
            return
        h(c)

    @staticmethod
    def be32(b):
        return struct.unpack(">I", bytes(b))[0]

    def c_inquiry(self, c):
        if any(c[1:4]):
            self.err = E_INVALID_FIELD
            return
        self.err = 0
        self.reply(bytes([0x00, 0x00, 0x02, 0x01, 0x20, 0x02, 0x11, 0x30]) + b"\x00" * 24)

    def c_read(self, c):
        off = (self.be32(c[4:8]) << 2) + self.base
        length = self.be32(c[8:12]) & ~0x1F
        sub = c[3] >> 6                    # 1 = "read disc ID" (A8 00 00 40 ...)
        if length == 0 or c[1] or c[2] or (c[3] & 0x3F):
            self.err = E_INVALID_FIELD
            return
        if self.error_mode == "fatal":     # ODEM checks this before the drive state
            self.err = E_MOTOR_STOPPED
            return
        if self.state != ST_READY and not (self.state == ST_ID_NOT_READ and sub == 1):
            self.err = self.state_error()
            return
        if off >= self.img.size:
            self.err = E_LBA_OUT_OF_RANGE
            return
        self.log("  read %010X len %X sub %d" % (off, length, sub))
        if self.real_speed:                 # ODEM tracks the head only while this is on
            self.deadline = time.perf_counter() + abs(off - self.head) * K_SEEK + length * K_RATE
            self.head = off + length
        self.err = 0
        self._t_read, self._t_bytes = time.perf_counter(), length
        self.pending = [off, length, sub]
        hit = self.cache.on_read(off)
        if self.verbose:
            self.log("  read-ahead cache %s" % ("hit" if hit else "miss"))
        self._acc = [time.time(), off, length, self._t_read, 0]
        self.reads += 1
        self.bytes_read += length
        self.last_read = (off, length)

    def c_seek(self, c):
        if any(c[1:4]):
            self.err = E_INVALID_FIELD
            return
        if self.error_mode == "fatal":
            self.err = E_MOTOR_STOPPED
            return
        if self.state != ST_READY:
            self.err = self.state_error()
            return
        off = (self.be32(c[4:8]) << 2) + self.base
        if off >= self.img.size:
            self.err = E_LBA_OUT_OF_RANGE
            return
        self.err = 0
        t0 = time.perf_counter()
        if self.real_speed:                # the head moves before the drive answers
            self._wait_until(t0 + abs(off - self.head) * K_SEEK)
            self.head = off
        self._access("seek", off, 0, time.perf_counter() - t0)
        self.reply(b"\x00" * 4)

    def c_request_error(self, c):
        if any(c[1:4]):
            self.err = E_INVALID_FIELD
            return
        e = self.last_error
        self.reply(bytes([self.state, (e >> 16) & 0xFF, (e >> 8) & 0xFF, e & 0xFF]))
        self.last_error = 0

    def c_stop_motor(self, c):
        if (c[1] & 0xED) or c[2] or c[3]:
            self.err = E_INVALID_FIELD
            return
        if c[1] & 0x02:                    # eject
            if self.state != ST_COVER_OPEN:
                self.state = ST_COVER_OPEN
        elif self.state in (ST_READY, ST_ID_NOT_READ):
            self.state = ST_MOTOR_STOPPED
        self.err = 0
        self.reply(b"\x00" * 4)

    def c_offset(self, c):
        if (c[1] & 0x7F) or c[2] or c[3]:
            self.err = E_INVALID_FIELD
            return
        self.err = 0
        if c[1] & 0x80:
            self.reply(struct.pack(">I", (self.base >> 2) & 0xFFFFFFFF))
            return
        self.base = (self.be32(c[4:8]) & 0xFFFF8000) << 2
        self.playing = False                # ODEM stops the stream and empties the audio FIFO
        self.cache.clear()                  # and the read-ahead cache
        self.di.ai_fifo_enable(False)
        self.di.ai_fifo_clear()
        self.ai.flush()
        self.reply(b"\x00" * 4)

    def c_audio_buffer_config(self, c):
        if not self.id_just_read:
            self.err = E_INVALID_COMMAND
            return
        hi = c[3] >> 4
        if (c[1] & 0xFE) or c[2] or hi > 2:
            self.err = E_INVALID_FIELD
            return
        self.err = 0
        if not c[1] & 1:
            self.audio_cfg = False
            self.reply(b"\x00" * 4)
            return
        self.audio_cfg = True
        self.audio_hi = hi or 1
        lo = c[3] & 0x0F or 10
        if 4 <= lo <= 10:
            self.audio_lo = lo
            self.reply(b"\x00" * 4)
        else:
            self.reply(b"\x00\x00\x00\x01")

    def _audio_check(self, c):
        """The checks 0xE1 and 0xE2 share. Returns False (with self.err set) if one fails."""
        if (c[1] & 0xFC) or c[2] or c[3]:
            self.err = E_INVALID_FIELD
        elif self.error_mode == "fatal":
            self.err = E_MOTOR_STOPPED
        elif self.state != ST_READY:
            self.err = self.state_error()
        elif not self.audio_cfg:
            self.err = E_AUDIO_BUFFER_NOT_SET
        else:
            return True
        return False

    def c_audio_status(self, c):
        if not self._audio_check(c):
            return
        self.err = 0
        sub = c[1] & 3
        if sub == 0:                        # stream error, buffer ran dry, playing
            se = self.stream_err
            self.reply(bytes([(se >> 8) & 0xFF, se & 0xFF, self.stream_done, int(self.playing)]))
        elif sub == 1:                      # current address
            self.reply(struct.pack(">I", ((self.stream_pos - self.base) >> 2) & 0xFFFFFFFF))
        elif sub == 2:                      # start address of the next stream
            self.reply(struct.pack(">I", ((self.stream_next - self.base) >> 2) & 0xFFFFFFFF))
        else:                               # length of the next stream
            self.reply(struct.pack(">I", self.stream_next_len))

    def c_audio_stream(self, c):
        # ODEM takes the address and length before it checks anything
        self.stream_next = ((self.be32(c[4:8]) & 0xFFFFE000) << 2) + self.base
        self.stream_next_len = self.be32(c[8:12]) & 0xFFFFF800
        self.stream_err = 0
        if not self._audio_check(c):
            return
        sub = c[1] & 3
        d = self.di
        if sub == 0:
            if self.playing and not self.stream_next_len:
                self.reply(b"\x00" * 4)    # "stop at the end": nothing queued after this one
                return
            if self.stream_next >= self.img.size:
                self.err = E_LBA_OUT_OF_RANGE
                return
            self.err = 0
            self.stream_done = 0
            if not self.playing:            # start now; otherwise it plays after the current one
                d.ai_fifo_enable(False)
                d.ai_fifo_clear()
                self.ai.flush()
                self.stream_pos, self.stream_left = self.stream_next, self.stream_next_len
                self.playing = True
                self.log("  audio stream at %#x, %#x bytes" % (self.stream_pos, self.stream_left))
                for _ in range(3):          # prime the buffer with three blocks
                    e = self.stream_fetch()
                    if e:
                        self.err = e
                        return
                d.ai_fifo_enable(True)
            self.reply(b"\x00" * 4)
        elif sub == 1:                      # stop
            self.err = 0
            self.playing = False
            d.ai_fifo_enable(False)
            d.ai_fifo_clear()
            self.ai.flush()
            self.reply(b"\x00" * 4)
        else:
            self.err = E_INVALID_AUDIO_CMD

    def stream_fetch(self):
        """Decode the next 32 KiB of the stream into the audio queue (ODEM's fetch).
        Returns 0 or the error that stops the stream."""
        pos = self.stream_pos
        if pos >= self.img.size:
            return E_END_OF_USER_AREA
        if self.error_mode == "fatal":
            return E_MOTOR_STOPPED
        if self.state == ST_COVER_OPEN:
            return E_MEDIUM_REMOVAL_REQ
        if self.state == ST_MOTOR_STOPPED:
            return E_MOTOR_STOPPED
        if self.error_mode == "retry":
            return E_UNRECOVERED_READ
        data, ok = self.img.read(pos, STREAM_BLOCK)
        got = STREAM_BLOCK if ok else max(0, min(STREAM_BLOCK, self.img.size - pos))
        self.ai.enqueue(dtk_decode(self.dtk, data[:got]))
        self.stream_blocks += 1
        self._access("audio", pos, got)
        if got < STREAM_BLOCK:
            return E_END_OF_USER_AREA
        self.stream_pos = pos + STREAM_BLOCK
        self.stream_left = (self.stream_left - STREAM_BLOCK) & 0xFFFFFFFF
        if self.stream_left == 0:
            if not self.stream_next_len:
                self.playing = False        # the stream ended and nothing follows
                self.log("  audio stream ended")
                return 0
            self.stream_pos, self.stream_left = self.stream_next, self.stream_next_len
            self.log("  audio stream continues at %#x, %#x bytes" % (self.stream_pos, self.stream_left))
        return 0

    def stream_refill(self):
        """ODEM's buffer pacing, run from the drive loop while a stream plays: fetch a block
        when the buffer has room for one past the 0xE4 trigger level. Returns True if it did.
        Unlike ODEM, the room is worked out without unsigned wrap-around (ODEM would fetch
        without end if the FIFO ever held more than the buffer size), and a buffer size the
        console set out of range (0xE4 answered 1) counts as the default, 10."""
        q = self.ai.queued()
        if q == 0:
            self.stream_done = 1
        if self.paused:                     # ODEM's Pause holds the stream's reads too
            return False
        if (self.audio_lo or 10) * STREAM_UNIT - q < self.audio_hi * STREAM_UNIT:
            return False
        self.cache.prefetch = False         # ODEM stops reading ahead for a stream block
        e = self.stream_fetch()
        if e in (E_MOTOR_STOPPED, E_UNRECOVERED_READ):
            self.playing, self.stream_err = False, 0x311
        elif e == E_END_OF_USER_AREA:
            self.playing, self.stream_err = False, 0x563
        elif e == E_MEDIUM_REMOVAL_REQ:
            self.playing = False
        if e:
            self.log("  audio stream stopped: %06X %s" % (e, E_NAMES.get(e, ("",))[0]))
        return True

    def c_disc_status(self, c):
        if any(c[1:4]):
            self.err = E_INVALID_FIELD
            return
        self.err = 0
        self.reply(struct.pack(">I", self.cover))

    def c_zero4(self, c):                  # 0xDC RequestRetryNumber
        if any(c[1:4]):
            self.err = E_INVALID_FIELD
            return
        self.err = 0
        self.reply(b"\x00" * 4)

    def c_set_max_rotation(self, c):
        if (c[1] & 3) == 3 or (c[1] & 0xFC) or c[2] or c[3]:
            self.err = E_INVALID_FIELD
            return
        self.err = 0
        self.reply(b"\x00" * 4)

    def c_ser_meas(self, c):
        if (c[1] & 0xFC) or c[2] or c[3]:
            self.err = E_INVALID_FIELD
            return
        self.err = 0
        self.reply(b"\x00" * 12)

    def c_disc_info(self, c):
        if any(c[1:4]):
            self.err = E_INVALID_FIELD
            return
        self.err = 0
        self.reply(b"\x00" * 64)

    def c_stop_laser(self, c):
        self.err = 0
        self.playing = False                # ODEM's 0xD2 also ends a stream
        self.reply(b"\x00" * 4)

    def c_dvd_video(self, c):              # 0xD0/0xD1/0xAD/0xA4: DVD-Video commands, not available
        op = c[0]                           # each checks its own fields; only 0xD0 and 0xA4 the drive
        if op == 0xD1:
            bad, drive = (c[1] & 0xFE) or c[2] or c[4] or any(c[8:12]), False
        elif op == 0xAD:
            bad, drive = c[1] or c[2] or (c[3] & 0x3F) or c[4] or c[8], False
        elif op == 0xD0:
            bad, drive = c[1] or c[2] or (c[3] & 0x3F) or c[4] or c[8], True
        else:                               # 0xA4
            bad, drive = c[2] or c[3] or c[4] or any(c[8:12]), True
        if bad:
            self.err = E_INVALID_FIELD
        elif drive and self.error_mode == "fatal":
            self.err = E_MOTOR_STOPPED
        elif drive and self.state_error() is not None:
            self.err = self.state_error()
        else:
            self.err = E_INVALID_COMMAND

    def c_test(self, c):                   # F0 FF 0x: ODEM's cover-line test hooks
        actions = {0: (0, 0x08), 1: (0x08, 0), 2: (0, 0x10), 3: (0x10, 0)}
        if c[2] in actions:                 # ODEM records no error for these
            self.di.control_ex(*actions[c[2]])
            self.reply(b"\x00" * 4)
        else:                               # ODEM hands the rest to DiExtension.dll clients
            self.err = E_INVALID_COMMAND


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def cmd_list(args, fw):
    devs = find_devices()
    if not devs:
        print("no NDEV USB functions found (VID 057E, PID 0301/0302)")
    for d in devs:
        print(FX2Device(d).describe())
    if os.name == "nt":
        try:
            _win_report()
        except Exception as e:      # diagnostics only; never fatal
            print("(Windows device report unavailable: %s)" % e)


# Windows device problem codes worth naming (CM_PROB_*)
_WIN_PROBLEMS = {0: "OK", 1: "not configured", 10: "cannot start", 18: "reinstall needed",
                 22: "disabled", 24: "not present / not working", 28: "NO DRIVER",
                 43: "STOPPED (device reported a problem, e.g. descriptor request failed)",
                 45: "not connected"}


def _win_report():
    """Print Windows' own view of NDEV-related USB devices (what libusb may hide)."""
    api = _win_api()
    ct = api["ctypes"]
    SPDRP_DEVICEDESC, SPDRP_HARDWAREID, SPDRP_SERVICE = 0x0, 0x1, 0x4
    hdi = api["SetupDiGetClassDevsW"](None, "USB", None, 0x2 | 0x4)   # PRESENT | ALLCLASSES
    if not hdi or hdi == ct.c_void_p(-1).value:
        raise OSError("SetupDiGetClassDevs failed")
    rows, i = [], 0
    try:
        while True:
            dev = api["SP_DEVINFO_DATA"]()
            dev.cbSize = ct.sizeof(dev)
            if not api["SetupDiEnumDeviceInfo"](hdi, i, ct.byref(dev)):
                break
            i += 1
            ids = _win_prop(api, hdi, dev, SPDRP_HARDWAREID)
            up = " ".join(ids).upper()
            if not ("VID_057E" in up or "DEVICE_DESCRIPTOR_FAILURE" in up or
                    "VID_0000&PID_0002" in up or "VID_04B4&PID_8613" in up):
                continue
            desc = (_win_prop(api, hdi, dev, SPDRP_DEVICEDESC) or ["?"])[0]
            svc = (_win_prop(api, hdi, dev, SPDRP_SERVICE) or ["none"])[0]
            status, problem = api["DWORD"](0), api["DWORD"](0)
            r = api["CM_Get_DevNode_Status"](ct.byref(status), ct.byref(problem), dev.DevInst, 0)
            prob = _WIN_PROBLEMS.get(problem.value, "problem %d" % problem.value) if r == 0 else "status unknown"
            rows.append((ids[0] if ids else "?", desc, svc, prob))
    finally:
        api["SetupDiDestroyDeviceInfoList"](hdi)
    print("\nWindows sees:")
    if not rows:
        print("  no NDEV-related USB devices")
    for hw, desc, svc, prob in rows:
        print("  %-40s %-28s driver=%-8s %s" % (hw, desc[:28], svc, prob))


def cmd_info(args, fw):
    for d in find_devices():
        cls = DIBridge if d.idProduct == PID_DI else ExiBridge
        dev = cls(d)
        line = dev.describe()
        if dev.firmware_running:
            FX2Device.open(dev)
            try:
                sn = dev.serial_number()
                line += "  S/N=%s" % ("%08X" % sn if sn is not None else "?")
                if dev.pid == PID_DI or dev.exi_type == 2:
                    if dev.fpga_configured():
                        if dev.pid == PID_DI:
                            line += "  hardware revision %d" % dev.reg_read1(DI_FPGA_VER)
                        else:
                            line += "  EXI FPGA ver %d" % dev.reg_read1(EXI_FPGA_VER)
                    else:
                        line += "  FPGA not configured"
            finally:
                dev.close()
        print(line)


def cmd_reset(args, fw):
    exi = pick(PID_EXI, args.serial, exi_type=2)
    if exi is None:
        sys.exit("no initialised 'Mr. EXI' device found (run 'init' first)")
    exi.open()
    if getattr(args, "console", False):
        exi.console_reset()
        print("console reset (ODEM's Console reset)")
    else:
        exi.reset_cpu()
        print("NDEV CPU reset pulsed")
    exi.close()


def _cli_open_errors():
    from undevlib.rvmcrypt import RvmLocked
    return (OSError, RpfError, RvmLocked)


def cmd_inspect(args, fw):
    if args.password is not None:
        remember_password(args.image, args.password)
    try:
        img = open_image(args.image, header=args.header)
    except _cli_open_errors() as e:
        sys.exit("cannot open %s: %s" % (args.image, e))
    for line in img.describe():
        print(line)
    if isinstance(img, RpfImage):
        if args.entries:
            print("  %-12s %-12s %-10s" % ("partition", "data offset", "length"))
            for a, d, l in img.entries:
                print("  %#-12x %#-12x %#-10x" % (a, d, l))
        if args.verify:
            problems, nfiles = img.verify()
            if problems:
                for p in problems:
                    print("  PROBLEM: " + p)
                sys.exit(1)
            print("  verify: all %d files in the FST are covered by table entries" % nfiles)
    elif isinstance(img, DiscImage) and img.header == 0x8000:
        from undevlib import discbuild as db
        f = db.master_facts(img)
        print("  master: %s, header %s%s" % (f["master_layout"], "checksum OK" if not f["master_header"] else
                                              "problem: " + f["master_header"],
                                              ", disc %d of a set" % f["master_discs"] if (f["master_discs"] or 1) > 1
                                              else ""))
        if args.verify:
            r = verify_master(args.image, password=args.password, progress=_progress_printer("checking"))
            print("")
            if r["crc_ok"]:
                print("  verify: the whole disc matches the header's CRC-16 (%04X)" % r["computed"])
            else:
                print("  PROBLEM: " + (r["note"] or "the disc couldn't be checked"))
                sys.exit(1)


SERVE_KEYS = ("keys: E eject/load  S change disc  P pause reads  R retry errors  F fatal errors  "
              "N errors off  T real drive speed  H help  Ctrl+C stop")


class _Keys:
    """Single key presses from the console window, without Enter. Does nothing when the
    input isn't a terminal (piped, or run from another program)."""

    def __init__(self):
        self.ok, self.old = False, None
        try:
            if not sys.stdin.isatty():
                return
            if os.name == "nt":
                import msvcrt
                self.ms = msvcrt
            else:
                import termios, tty
                self.fd = sys.stdin.fileno()
                self.old = termios.tcgetattr(self.fd)
                tty.setcbreak(self.fd)
            self.ok = True
        except Exception:
            self.ok = False

    def get(self):
        if not self.ok:
            return None
        if os.name == "nt":
            if not self.ms.kbhit():
                return None
            c = self.ms.getwch()
            if c in ("\x00", "\xe0"):          # arrow and function keys come as two
                self.ms.getwch()
                return None
            return c.lower()
        import select
        if select.select([sys.stdin], [], [], 0)[0]:
            return sys.stdin.read(1).lower()
        return None

    def close(self):
        if self.old is not None:
            import termios
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)
            self.old = None


def serve_key(emu, key, discs, at):
    """What a key does while serving. discs: [(path, image)]; at: [index of the disc in]."""
    if key == "e":
        emu.eject_load()
    elif key == "s":
        if len(discs) < 2:
            print("only one disc: add others with --swap FILE")
        else:
            at[0] = (at[0] + 1) % len(discs)
            path, img = discs[at[0]]
            emu.swap(img, os.path.basename(path))
    elif key == "p":
        emu.set_paused(not emu.paused)
    elif key == "r":
        emu.set_error_mode(None if emu.error_mode == "retry" else "retry")
    elif key == "f":
        emu.set_error_mode(None if emu.error_mode == "fatal" else "fatal")
    elif key == "n":
        emu.set_error_mode(None)
    elif key == "t":
        emu.set_real_speed(not emu.real_speed)
    elif key in ("h", "?"):
        sp = emu.read_speed
        print(SERVE_KEYS)
        print("now: cover %s, %s, disc errors %s, real speed %s%s" % (
            emu.cover_status(), "paused" if emu.paused else "not paused", emu.error_mode or "off",
            "on" if emu.real_speed else "off", ", reading at %.1f MB/s" % (sp / 1e6) if sp else ""))


def cmd_serve(args, fw):
    from undevlib.discbuild import image_info
    if args.password is not None:
        for name in [args.image] + args.swap:
            remember_password(find_game(name, args.games), args.password)
            remember_password(name, args.password)
    for name in [args.image] + args.swap:
        if image_info(find_game(name, args.games)).get("retail"):
            sys.exit("%s is retail-signed: the NDEV can't boot it as it is.\n"
                     "Rebuild it as a dev disc first (nothing is re-signed):\n  python undev.py convert \"%s\""
                     % (os.path.basename(name), name))
    discs = []
    for name in args.swap:
        p = find_game(name, args.games)
        try:
            discs.append((p, open_image(p, header=args.header, disc_size=args.disc_size)))
        except _cli_open_errors() as e:
            sys.exit("cannot open %s: %s" % (p, e))
    di = pick(PID_DI, args.serial)
    if di is None:
        sys.exit("no initialised DI device found (run 'init' first)")
    try:
        img = open_image(args.image, header=args.header, disc_size=args.disc_size)
    except _cli_open_errors() as e:
        sys.exit("cannot open %s: %s" % (args.image, e))
    for line in img.describe():
        print(line)
    di.open()
    emu = DriveEmulator(di, img, loaded=True, verbose=args.verbose)
    emu.disc_name = os.path.basename(args.image)
    emu.real_speed = args.real_speed
    discs.insert(0, (args.image, img))
    emu.start()
    if args.reset:
        exi = pick(PID_EXI, args.serial, exi_type=2)
        if exi is None:
            print("WARNING: no Mr. EXI device - cannot reset; press RESET on the NDEV")
        else:
            exi.open()
            exi.reset_cpu()
            exi.close()
            print("NDEV reset - console should now boot from the emulated disc")
    keys = _Keys()
    if keys.ok:
        print(SERVE_KEYS)
    at = [0]
    try:
        emu.run(on_tick=lambda: serve_key(emu, keys.get(), discs, at) if keys.ok else None)
    except KeyboardInterrupt:
        print("stopped")
    except _usb().core.USBError as e:
        sys.exit("NDEV disconnected (powered off or USB cable unplugged): stopped serving.\n"
                 "(USB error: %s)  After powering it back on, run 'init' again." % e.strerror)
    finally:
        keys.close()
        try:
            di.close()
        except Exception:
            pass


def search_dirs():
    """Where undev looks for Nintendo's NDEV folder and SDK: its own folder, the one above."""
    return [SCRIPT_DIR, os.path.dirname(SCRIPT_DIR)]


def default_system_area():
    """(path, description) of the newest SDK rvl.bin undev can find, or (None, None)."""
    from undevlib import ndevinfo
    for root in ndevinfo.find_sdks(search_dirs()):
        p = os.path.join(root, "X86", "bin", "rvl.bin")
        if os.path.exists(p):
            return p, os.path.basename(os.path.dirname(root)) if os.path.basename(root) == "RVL_SDK" else root
    return None, None


def sdk_system_areas(dirs=None):
    """[(rvl.bin path, SDK name, IOS)] for every SDK undev can find, newest first."""
    from undevlib import ndevinfo
    out = []
    for root in ndevinfo.find_sdks(dirs or search_dirs()):
        p = os.path.join(root, "X86", "bin", "rvl.bin")
        if os.path.exists(p):
            name = os.path.basename(os.path.dirname(root)) if os.path.basename(root) == "RVL_SDK" else os.path.basename(root)
            try:
                ios = ndevinfo.system_area_info(open(p, "rb").read()).get("ios")
            except OSError:
                ios = None
            out.append((p, name, ios))
    return out


def retail_key_dirs(image=None, games=None):
    """Where undev looks for the Wii common key: next to the disc, the games folder, undev's
    folder and the one above (where the NDEV folder usually is)."""
    dirs = [os.path.dirname(os.path.abspath(image))] if image else []
    return dirs + [games or SCRIPT_DIR, SCRIPT_DIR, os.path.dirname(SCRIPT_DIR)]


def _progress_printer(label):
    last = [0]

    def p(done, total):
        pct = int(done * 100 / total) if total else 100
        if pct != last[0]:
            last[0] = pct
            sys.stdout.write("\r%s %3d%%" % (label, pct))
            sys.stdout.flush()
    return p


def cmd_build(args, fw):
    from undevlib import discbuild as db
    sa = None
    if args.system_area:
        sa = db.system_area_from(args.system_area)
    try:
        src = db.load_game_folder(args.folder, system_area=sa)
        if src.system_area is None:
            p, name = default_system_area()
            if not p:
                sys.exit("no system area: the folder has no disc/rvl.bin and no Revolution SDK was found.\n"
                         "Use --system-area with the SDK's X86/bin/rvl.bin or an existing .rpf.")
            print("system area from %s" % p)
            src.system_area = db.system_area_from(p)
        st = db.BuildSettings(keep_boot_id=not (args.id or args.title),
                              user_end=0x1DC000000 if args.dual_layer else 0x100000000,
                              outer=not args.inner)
        if args.id or args.title:
            boot = src.boot or bytes(0x440)
            gid = (args.id or boot[0:6].decode("latin-1")).ljust(6)[:6]
            st.game_name, st.company = gid[:4], gid[4:]
            st.title = args.title or boot[0x20:0x60].split(b"\0")[0].decode("latin-1")
        lay = db.make_layout(src, st)
    except db.BuildError as e:
        sys.exit("build failed: %s" % e)
    for w in lay.warnings:
        print("warning: " + w)
    print(lay.summary())
    if os.path.splitext(args.output)[1].lower() in (".rvm", ".gcm"):
        from undevlib import rvmmaster as rm
        ps, end = rm.pieces_from_layout(lay)
        try:
            n = rm.write_master(ps, args.output, lay.rcf[:0x460], end=end,
                                table_dirs=list(RVM_TABLE_DIRS) + search_dirs(),
                                progress=_progress_printer("writing"))
        except rm.MasterError as e:
            sys.exit("build failed: %s" % e)
        print("\nwrote %s (%d bytes, an RVT-R master)" % (args.output, n))
    elif args.output.lower().endswith(".dlf"):
        for f in db.write_dlf(lay, args.output, absolute=args.absolute):
            print("wrote " + f)
    else:
        n = db.write_rpf(lay, args.output, progress=_progress_printer("writing"))
        print("\nwrote %s (%d bytes)" % (args.output, n))


def cmd_convert(args, fw):
    from undevlib import aes, retail, discbuild as db
    from undevlib.ndevinfo import system_area_info
    try:
        disc = retail.RetailDisc(args.image)
    except (OSError, retail.RetailError) as e:
        sys.exit("can't read %s: %s" % (args.image, e))
    print("%s  %r  %s-signed, made for IOS %d" % (disc.game_id, disc.title, disc.signed, disc.ios))
    if not disc.retail:
        print("note: this disc isn't retail-signed (it may serve as it is); converting it anyway")
    if args.system_area:
        sa_path, sa_label = args.system_area, args.system_area
    else:
        found = retail.pick_system_area(disc.ios, sdk_system_areas())
        if not found:
            sys.exit("no Revolution SDK found next to undev, so there's no dev system area (rvl.bin) to put the "
                     "game on.\nUse --system-area with an SDK's X86/bin/rvl.bin or an existing dev .rpf.")
        sa_path, sa_label = found[0], found[1]
    try:
        sa = db.system_area_from(sa_path)
    except (OSError, db.BuildError) as e:
        sys.exit("system area: %s" % e)
    sa_ios = system_area_info(sa).get("ios")
    print("system area: %s (dev-signed, boots IOS %s)" % (sa_label, sa_ios))
    if sa_ios != disc.ios:
        print("note: the game was made for IOS %d. Most games still run on IOS %s; if this one doesn't, an SDK "
              "whose rvl.bin boots IOS %d would match (--system-area)." % (disc.ios, sa_ios, disc.ios))
    try:
        key = disc.unlock(retail.key_files(retail_key_dirs(args.image, args.games), args.key))
        if key:
            print("key: %s" % key)
        rpf_out, folder_out = retail.default_outputs(args.image)
        if args.dlf:
            out = args.output or folder_out
            lay, dlf = retail.to_folder(disc, out, sa, progress=_progress_printer("extracting"))
            print("\n" + lay.summary())
            print("game folder: %s\nserve it with: python undev.py serve \"%s\"" % (out, dlf))
        else:
            out = args.output or rpf_out
            if os.path.abspath(out) == os.path.abspath(args.image):
                sys.exit("the output would replace the disc image itself")
            lay = retail.to_rpf(disc, out, sa, progress=_progress_printer("writing"))
            print("\n" + lay.summary())
            print("wrote %s\nserve it with: python undev.py serve \"%s\"" % (out, out))
        for w in lay.warnings:
            print("note: " + w)
    except (db.BuildError, retail.RetailError, aes.AesUnavailable) as e:
        sys.exit("\nconvert failed: %s" % e)


def cmd_unpack(args, fw):
    from undevlib import discbuild as db
    img = open_image(args.image)
    name = os.path.splitext(os.path.basename(args.image))[0]
    lay = db.unpack(img, args.out_dir, name=name, progress=_progress_printer("unpacking"))
    print("\n" + lay.summary())
    print("game folder: %s  (sys/, files/, disc/rvl.bin, %s.dlf)" % (args.out_dir, name))


def cmd_pack(args, fw):
    from undevlib import discbuild as db
    if os.path.splitext(args.output)[1].lower() in (".rvm", ".gcm"):
        args.source, args.password, args.trim, args.source_password, args.system_area = args.dlf, None, False, None, None
        return cmd_master(args, fw)
    try:
        lay = db.layout_from_dlf(args.dlf)
    except (db.BuildError, db.DlfError, OSError) as e:
        sys.exit("pack failed: %s" % e)
    n = db.write_rpf(lay, args.output, progress=_progress_printer("packing"))
    print("\nwrote %s (%d bytes)" % (args.output, n))


def master_sources(path, password=None, system_area=None):
    """What a master is written from: (pieces, end, disc header, gamecube, kind). path: a game
    folder, .rpf, .dlf, a GameCube or dev Wii image, or another master (password-protected
    ones are opened the way open_image does)."""
    from undevlib import rvmmaster as rm, discbuild as db
    if os.path.isdir(path):
        src = db.load_game_folder(path, system_area=db.system_area_from(system_area) if system_area else None)
        if src.system_area is None:
            sa, _name = default_system_area()
            if not sa:
                raise rm.MasterError("no system area: the folder has no disc/rvl.bin and no Revolution SDK was "
                                     "found (give one with --system-area)")
            src.system_area = db.system_area_from(sa)
        lay = db.make_layout(src, db.BuildSettings(keep_boot_id=True))
        ps, end = rm.pieces_from_layout(lay)
        return ps, end, lay.rcf[:0x460], False, "game folder"
    with open(path, "rb") as f:
        head = f.read(4)
    ext = os.path.splitext(path)[1].lower()
    if len(head) == 4 and struct.unpack("<I", head)[0] == RpfImage.MAGIC:
        ps, end, hdr = rm.pieces_from_rpf(path)
        return ps, end, hdr, False, ".rpf"
    if ext == ".dlf":
        ps, end, hdr, gc = rm.pieces_from_dlf(path)
        return ps, end, hdr, gc, ".dlf"
    img = open_image(path, password=password)
    if not isinstance(img, DiscImage):
        raise rm.MasterError("%s: a retail disc can't be mastered as it is; convert it to .rpf first "
                             "(undev.py convert)" % os.path.basename(path))
    h = img.read(0, 0x460)[0]
    kind = _disc_magic(h[:0x40])
    if not kind:
        raise rm.MasterError("%s doesn't hold a Wii or GameCube disc" % os.path.basename(path))
    if kind == "wii" and not img.header:
        info = db.image_info(path)
        if info.get("retail"):
            raise rm.MasterError("%s is a retail disc: convert it to .rpf first (undev.py convert), then "
                                 "master that" % os.path.basename(path))
    master = img.header == 0x8000
    piece = rm.ReaderPiece(0, img.data_size, lambda off, n: img.read(off, n)[0], zeros=not master)
    return [piece], img.data_size, h, kind == "gc", "master" if master else "image"


def write_master(source, out, password=None, trim=False, source_password=None, system_area=None,
                 progress=None, cancel=None):
    """Write an RVT-R master (.rvm, or .gcm for a GameCube disc) of `source` the way makervm
    does. Returns (bytes written, kind of source, gamecube)."""
    from undevlib import rvmmaster as rm
    ps, end, hdr, gc, kind = master_sources(source, source_password, system_area)
    n = rm.write_master(ps, out, hdr, end=end, password=password, gamecube=gc, trim=trim,
                        table_dirs=list(RVM_TABLE_DIRS) + search_dirs(), progress=progress, cancel=cancel)
    return n, kind, gc


def default_master_name(source, gamecube=False):
    stem = os.path.splitext(os.path.normpath(source))[0]
    ext = ".gcm" if gamecube else ".rvm"
    out = stem + ext
    if os.path.abspath(out) == os.path.abspath(source):
        out = stem + "-master" + ext
    return out


def save_unlocked(path, out, password=None, progress=None, cancel=None):
    """A copy of a password-protected master that isn't protected: what makervm -d writes,
    usually without needing the password. Returns (how it was unlocked, checksum note); the
    note is None when the copy's CRC-16 matches the one the master's header records."""
    from undevlib import rvmmaster as rm, rvmcrypt
    import binascii
    img = open_image(path, password=password)
    if not isinstance(img, DiscImage) or img.header != 0x8000 or img.plain is None:
        raise ValueError("%s isn't a password-protected master" % os.path.basename(path))
    img.f.seek(0)
    header = bytearray(img.f.read(0x8000))
    header[rvmcrypt.FLAG] = 0
    total, done, crc = img.data_size, 0, 0
    tmp = out + ".part"
    try:
        with open(tmp, "wb") as f:
            f.write(header)
            while done < total:
                if cancel and cancel():
                    raise ValueError("cancelled")
                n = min(8 << 20, total - done)
                d = img.read(done, n)[0]
                crc = binascii.crc_hqx(d, crc)
                f.write(d)
                done += n
                if progress:
                    progress(done, total)
        os.replace(tmp, out)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    note = rm.check_header(header)
    if note is None and crc != rm.disc_crc(header):
        note = ("its CRC-16 doesn't match the one the master records, so undev's rebuilt disc header differs "
                "from the original; the copy still serves, but it isn't byte for byte what makervm -d would write")
    elif note:
        note = "the master's header can't be checked (%s)" % note
    return img.unlocked_by, note


def verify_master(path, password=None, progress=None, cancel=None):
    """Check a master against what its header records: the header's own CRC-16, then the
    CRC-16 of the whole disc (unscrambled first, for a password-protected one). Returns a
    dict: header (None or what's wrong), crc_ok (True, False, or None if it couldn't be
    checked), stored, computed, layout, discs, protected, note."""
    from undevlib import rvmmaster as rm, rvmcrypt, discbuild as db
    import binascii
    with open(path, "rb") as f:
        h = f.read(rm.HEADER)
    res = {"header": rm.check_header(h), "crc_ok": None, "stored": None, "computed": None, "note": None,
           "protected": len(h) > rvmcrypt.FLAG and h[rvmcrypt.FLAG] != 0}
    try:
        img = open_image(path, password=password)
    except rvmcrypt.RvmLocked as e:
        res["note"] = "the disc can't be checked: %s" % e
        return res
    if not isinstance(img, DiscImage) or img.header != 0x8000:
        raise ValueError("%s isn't a master (it has no 0x8000-byte header)" % os.path.basename(path))
    facts = db.master_facts(img)
    res.update(layout=facts["master_layout"], discs=facts["master_discs"])
    if res["header"]:
        res["note"] = "the header doesn't check out (%s), so there's no checksum to check the disc against" % (
            res["header"])
        return res
    total, done, crc = img.data_size, 0, 0
    while done < total:
        if cancel and cancel():
            raise ValueError("cancelled")
        n = min(16 << 20, total - done)
        crc = binascii.crc_hqx(img.read(done, n)[0], crc)
        done += n
        if progress:
            progress(done, total)
    res.update(stored=rm.disc_crc(h), computed=crc, crc_ok=crc == rm.disc_crc(h))
    if not res["crc_ok"]:
        res["note"] = ("the disc's CRC-16 is %04X but the header records %04X: the file is damaged or was changed "
                       "after it was mastered" % (crc, res["stored"]))
        if res["protected"] and img.unlocked_by == "rebuilt":
            res["note"] += " (or the disc header undev rebuilt to unlock it isn't the original)"
    return res


def default_unlocked_name(path):
    stem, ext = os.path.splitext(path)
    return stem + "-unlocked" + (ext or ".rvm")


def cmd_master(args, fw):
    from undevlib import rvmmaster as rm, discbuild as db
    out = args.output
    try:
        if not out:
            _ps, _e, _h, gc, _k = master_sources(args.source, args.source_password, args.system_area)
            out = default_master_name(args.source, gc)
        n, kind, gc = write_master(args.source, out, password=args.password, trim=args.trim,
                                   source_password=args.source_password, system_area=args.system_area,
                                   progress=_progress_printer("writing"))
    except (rm.MasterError, db.BuildError, db.DlfError, OSError, RpfError) + _cli_open_errors() as e:
        sys.exit("master failed: %s" % e)
    print("\nwrote %s (%d bytes, %s master from a %s%s)" % (
        out, n, "GameCube" if gc else "Wii", kind, ", password-protected" if args.password is not None else ""))


def cmd_unlock(args, fw):
    from undevlib import rvmmaster as rm
    out = args.output or default_unlocked_name(args.master)
    try:
        how, note = save_unlocked(args.master, out, password=args.password, progress=_progress_printer("writing"))
    except (ValueError, rm.MasterError) + _cli_open_errors() as e:
        sys.exit("unlock failed: %s" % e)
    print("\nwrote %s: no password needed (%s)" % (out, {
        "password": "unlocked with the password", "padding": "unlocked without the password",
        "rebuilt": "disc header rebuilt from the game partition"}.get(how, how)))
    print("warning: " + note if note else "checksum: matches the master's (CRC-16)")


class _ConsoleSource:
    """Where the hub reads the console's debug output: poll() -> new bytes, close()."""

    def __init__(self, poll, close, description):
        self.poll, self.close, self.description = poll, close, description


class UsbNdev:
    """The NDEV on this computer's USB ports, as the network hub uses it."""

    def __init__(self, fw, console_port=None):
        self.fw = fw
        self.console_port = console_port    # read debug output from this serial port instead of EXI TO USB
        self.exi1_busy = False              # EXI TO USB is open for debug output

    def boot(self, log):
        return bring_up(self.fw, settle=20.0, log=log)

    def status(self, serving):
        from undevgui import controller
        st = controller.read_status(skip_di=serving, skip_exi1=self.exi1_busy)
        return {"found": bool(st), "ready": bool(serving) or controller.ready(st), "chips": st}

    def open_console(self):
        if self.console_port:
            port = open_serial_console(self.console_port)
            return _ConsoleSource(lambda: port.read(4096), port.close, "serial port %s" % self.console_port)
        reader, dev = open_exi_console()
        self.exi1_busy = True

        def close():
            self.exi1_busy = False
            dev.close()
        return _ConsoleSource(reader.poll, close, "EXI TO USB")

    def peek(self):
        return peek_uart_buffers()

    def open_di(self):
        di = pick(PID_DI)
        if di is None:
            raise RuntimeError("DI TO USB isn't running its program: boot the NDEV first")
        di.open()
        return di

    def reset(self, console, log):
        from undevgui import controller
        controller.reset_console(log, console)


def hub_password(args):
    if getattr(args, "password_file", None):
        with open(args.password_file, encoding="utf-8") as f:
            return f.read().strip() or None
    return getattr(args, "password", None) or os.environ.get("UNDEV_HUB_PASSWORD") or None


def cmd_hub_install(args, fw):
    from undevlib import hubinstall

    def firmware_problem():
        try:
            fw.check()
        except RuntimeError as e:
            return ("%s\nCopy your NDEV-20100303 folder next to undev.py (or give --drivers FOLDER), then run "
                    "this again." % e)
        return None
    inst = hubinstall.Installer(os.path.join(SCRIPT_DIR, "undev.py"), UDEV_RULE, firmware_check=firmware_problem)
    try:
        if args.uninstall:
            inst.uninstall()
        else:
            owner = args.user or os.environ.get("SUDO_USER") or ""
            games = args.games or os.path.join(os.path.expanduser("~" + owner), "games")   # ~pi/games
            inst.install(games, user=args.user, password=hub_password(args), name=args.name, port=args.port,
                         console_port=args.console_port)
    except hubinstall.InstallError as e:
        sys.exit(str(e))


def cmd_hub(args, fw):
    from undevlib import hub
    if args.install or args.uninstall:
        return cmd_hub_install(args, fw)
    if os.name == "nt" and _win_elevate_self():
        return
    games = os.path.abspath(args.games or SCRIPT_DIR)

    def out(line):                  # straight through, so a log file or the systemd journal is current
        print(time.strftime("%Y-%m-%d %H:%M:%S ") + line if args.timestamps else line, flush=True)
    h = hub.Hub(games, UsbNdev(fw, console_port=args.console_port), name=args.name, password=hub_password(args),
                port=args.port,
                version=UNDEV_VERSION, discovery=not args.no_discovery, out=out)
    if os.name != "nt":
        import signal

        def stop(signum, frame):    # systemctl stop / kill: shut down cleanly, as with Ctrl+C
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, stop)
    try:
        h.start(boot=not args.no_boot)
    except OSError as e:
        sys.exit("can't listen on port %d: %s" % (args.port, e))
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        out("[hub] stopping")
    finally:
        h.stop()


def cmd_find(args, fw):
    from undevlib import hub
    found = hub.discover(timeout=args.timeout)
    if not found:
        print("no hubs answered (start one with: python3 undev.py hub). A hub on another network: "
              "python undev.py remote ADDRESS status")
        return
    for h in found:
        print("%-20s %s:%d  undev %s%s  %s%s" % (
            h.get("name"), h["host"], h["port"], h.get("version"), ", password" if h.get("auth") else "",
            "serving " + h["serving"] if h.get("serving") else ("ready" if h.get("booted") else "NDEV not booted"),
            "  (%s)" % h["via"] if h.get("via") != "broadcast" else ""))


def connect_hub(address, password=None):
    """A HubClient for 'host[:port]', or the only hub that answers on the network."""
    from undevlib import hub
    if not address:
        found = hub.discover(timeout=1.0)
        if len(found) != 1:
            raise hub.HubError("no hub answered on the network" if not found else
                               "%d hubs answered: give an address (%s)" % (
                                   len(found), ", ".join("%s:%d" % (h["host"], h["port"]) for h in found)))
        host, port = found[0]["host"], found[0]["port"]
    else:
        host, port = hub.parse_address(address)
    return hub.HubClient(host, port, password=password)


def _print_hub_status(st):
    s = st.get("serving")
    print("%s (undev %s): NDEV %s; games in %s" % (st["name"], st["version"], "booting" if st.get("booting") else
                                                   "ready" if st.get("booted") else "not booted",
                                                   st["games_folder"]))
    if s:
        print("serving %s (%s %s)%s: cover %s, %d reads, %.1f MB%s%s%s" % (
            s["name"], s["game_id"], s["title"], " from %s" % s["remote"] if s["remote"] else "", s["cover"],
            s["reads"], s["bytes"] / 1e6, ", paused" if s["paused"] else "",
            ", disc errors: %s" % s["errors"] if s["errors"] else "", ", real speed" if s["real_speed"] else ""))
    else:
        print("not serving")
    if st.get("clients"):
        print("clients: " + ", ".join(st["clients"]))


def cmd_remote(args, fw):
    from undevlib import hub
    try:
        c = connect_hub(args.address, hub_password(args))
    except (hub.HubError, OSError) as e:
        sys.exit("can't connect: %s" % e)
    a, what = args.action, args.what
    try:
        if a == "status":
            _print_hub_status(c.status())
        elif a == "games":
            g = c.games()
            for x in g["games"]:
                print("%-8s %-10s %s%s" % (x.get("game_id") or "", x["kind"], x["name"],
                                           "  (retail: convert it first)" if x.get("retail") else ""))
            if not g["games"]:
                print("the hub's games folder has no discs")
        elif a == "serve":
            if not what:
                sys.exit("serve which game? (undev.py remote ADDRESS games)")
            c.serve(what, real_speed=args.real_speed, reset=not args.no_reset)
            print("the hub is serving %s" % what)
        elif a == "serve-local":
            if not what:
                sys.exit("serve which file?")
            img = open_image(find_game(what, args.games))
            c.serve_local(lambda off, n: img.read(off, n)[0], img.size, os.path.basename(what),
                          real_speed=args.real_speed, reset=not args.no_reset)
            print("the hub serves %s from this PC; keep this running (Ctrl+C stops)" % what)
            try:
                while True:
                    time.sleep(2)
                    st = c.status()
                    if not st.get("serving") or not st["serving"].get("mine"):
                        print("the hub stopped serving it")
                        break
                    print("\r%d reads, %.1f MB" % (st["serving"]["reads"], st["serving"]["bytes"] / 1e6), end="")
            except KeyboardInterrupt:
                c.stop()
                print("\nstopped")
        elif a == "send":
            if not what:
                sys.exit("send which file?")
            name = c.upload(what, progress=_progress_printer("sending"), overwrite=args.overwrite)
            print("\nthe hub has %s" % name)
        elif a == "stop":
            print("stopped" if c.stop() else "nothing was being served")
        elif a == "eject":
            c.drive("eject_load")
            print("eject/load")
        elif a == "errors":
            mode = {"off": None, "none": None, None: None}.get(what, what)
            c.drive("errors", mode=mode)
            print("disc errors: %s" % (mode or "off"))
        elif a in ("pause", "speed"):
            on = (what or "on").lower() in ("on", "1", "yes")
            c.drive("pause" if a == "pause" else "real_speed", on=on)
            print("%s %s" % ("pause" if a == "pause" else "real drive speed", "on" if on else "off"))
        elif a == "swap":
            c.drive("swap", name=what)
            print("changing disc to %s" % what)
        elif a == "reset":
            c.reset(console=args.console)
            print("console reset" if args.console else "reset")
        elif a == "boot":
            print("the NDEV is ready" if c.boot() else "the NDEV didn't come up (see the hub's log)")
        elif a == "log":
            for _n, t, line in c.log()["lines"]:
                print(time.strftime("%H:%M:%S ", time.localtime(t)) + line)
    except hub.HubError as e:
        sys.exit("hub: %s" % e)
    finally:
        c.close()


def open_exi_console():
    """(UartReader, FX2Device) for a running EXI TO USB chip with undev's patch.
    Raises RuntimeError with a plain explanation otherwise."""
    for d in find_devices():
        dev = FX2Device(d)
        if _kind(dev) != "EXI TO USB":
            continue
        if not dev.firmware_running:
            raise RuntimeError("EXI TO USB isn't running its program: boot the NDEV with 'init' "
                               "(this version of undev patches it so it connects)")
        dev.open()
        code = bytes(d.ctrl_transfer(0xC0, REQ_MEM_READ, 0, EXI1_PATCHES[0][0], 3, 1000))
        if code != bytes.fromhex(EXI1_PATCHES[0][2]):
            dev.close()
            raise RuntimeError("EXI TO USB runs Nintendo's unpatched program: power-cycle the NDEV "
                               "and boot it with this version of undev")
        return UartReader(d), dev
    raise RuntimeError("EXI TO USB isn't connected (it's the third USB port; Windows: run 'init' "
                       "so undev puts WinUSB back on it)")


class ConsoleText:
    """Turns the console's serial bytes into text lines ('\r' is its line end)."""

    def __init__(self, encoding="utf-8"):
        import codecs
        self.dec = codecs.getincrementaldecoder(encoding)("replace")

    def feed(self, data):
        return self.dec.decode(data).replace("\r\n", "\n").replace("\r", "\n")


def open_serial_console(port):
    try:
        import serial
    except ImportError:
        raise RuntimeError("reading a serial port needs pyserial:  pip install pyserial")
    return serial.Serial(port, 115200, bytesize=8, parity="N", stopbits=1, timeout=0.05)


def list_serial_ports():
    try:
        from serial.tools import list_ports
        return [(p.device, p.description) for p in list_ports.comports()]
    except ImportError:
        return []


def dump_exi_registers(gap=1.0):
    """{chip: (first, second)}: FPGA registers 0x00-0x3E of each running EXI bridge, read
    twice `gap` seconds apart. A diagnostic: a register that changes while the console prints
    could be where the EXI FPGA keeps its serial (EUART) data."""
    out = {}
    bridges = []
    for d in find_devices():
        dev = ExiBridge(d)
        if dev.pid == PID_EXI and dev.firmware_running:
            bridges.append((_kind(dev), d))
    for kind, d in bridges:
        dev = ExiBridge(d)
        try:
            FX2Device.open(dev)
            first = dev.reg_read(0x00, 32)
            time.sleep(gap)
            second = dev.reg_read(0x00, 32)
            out[kind] = (first, second)
        except Exception as e:
            out[kind] = ("error: %s" % e, None)
        finally:
            try:
                dev.close()
            except Exception:
                pass
    return out


def cmd_console(args, fw):
    if args.regs:
        regs = dump_exi_registers()
        if not regs:
            print("no EXI bridge is running its program (boot the NDEV first)")
        for kind, (a, b) in regs.items():
            print("%s:" % kind)
            if b is None:
                print("  " + a)
                continue
            for i in range(0, 32, 8):
                print("  %02X: %s" % (i * 2, " ".join("%04X%s" % (a[k], "*" if a[k] != b[k] else " ")
                                                     for k in range(i, i + 8))))
        print("(* = changed between two reads a second apart; run this while the game prints)")
        return
    if args.peek:
        bufs = peek_uart_buffers()
        if not bufs:
            print("no chip is running its program (boot the NDEV first)")
        for name, data in bufs:
            text = "".join(chr(b) if 32 <= b < 127 else ("|" if b == 13 else ".") for b in data)
            print("%-28s %s" % (name, text))
            print("%-28s %s" % ("", data[:48].hex(" ")))
        print("(printable text in a buffer means that chip receives the console's serial output)")
        return
    out = ConsoleText(args.encoding)
    syms = _load_symbols(args)
    annot = None
    if syms is not None:
        from undevlib.symbols import Annotator
        annot = Annotator(syms)
        print("crash addresses get names from %s (%d symbols)" % (syms.source, len(syms)))
    try:
        if args.serial:
            src = open_serial_console(args.serial)
            read = lambda: src.read(4096)
            print("reading %s at 115200 8N1; Ctrl+C stops" % args.serial)
        else:
            reader, dev = open_exi_console()
            read = reader.poll
            print("reading the console's debug output through EXI TO USB; Ctrl+C stops")
        while True:
            data = read()
            if data:
                text = out.feed(data)
                sys.stdout.write(annot.feed(text, separate=True) if annot else text)
                sys.stdout.flush()
            elif not args.serial:
                time.sleep(0.004)
    except KeyboardInterrupt:
        print("\nstopped")
    except RuntimeError as e:
        sys.exit(str(e))
    except _usb().core.USBError as e:
        sys.exit("\nEXI TO USB stopped answering (%s)" % e)


def _symbol_sources(path):
    """(Symbols, where, raw bytes or None) for a disc: a .map/.elf next to it or in its game
    folder, else one inside the disc's file system; (None, None, None) if there's none."""
    from undevlib import symbols as S, discbuild as db
    for p in S.candidates(path):
        try:
            with open(p, "rb") as f:
                data = f.read()
            return S.load(data, name=os.path.basename(p)), p, data
        except (OSError, S.SymbolError):
            continue
    try:
        img = open_image(path)
        info = db.image_info(path)
        for name, size, read in S.on_disc(img, info["fs_base"], info["fs_shift"]):
            if size > 64 << 20:
                continue
            data = read()
            try:
                return S.load(data, name=name), "%s (on the disc)" % name, data
            except S.SymbolError:
                continue
    except Exception:
        pass
    return None, None, None


def symbols_for_disc(path):
    """(Symbols, where they came from) for a disc: a .map/.elf next to it or in its game
    folder, else one inside the disc's file system. (None, None) if there's none."""
    syms, where, _data = _symbol_sources(path)
    return syms, where


def symbol_file_for_disc(path):
    """(the symbol file's bytes, its name) for a disc, as symbols_for_disc finds it (the hub
    sends these to clients), or (None, None)."""
    syms, where, data = _symbol_sources(path)
    if syms is None:
        return None, None
    return data, os.path.basename(where) if os.path.isabs(str(where)) else where


def _load_symbols(args):
    from undevlib import symbols as S
    if getattr(args, "map", None):
        try:
            return S.load(args.map)
        except (OSError, S.SymbolError) as e:
            sys.exit("symbols: %s" % e)
    if getattr(args, "disc", None):
        syms, where = symbols_for_disc(find_game(args.disc, args.games))
        if syms is None:
            sys.exit("no symbols found for %s (give a .map or .elf with --map)" % args.disc)
        print("symbols: %s (%d)" % (where, len(syms)), file=sys.stderr)
        return syms
    return None


def cmd_symbolize(args, fw):
    from undevlib import symbols as S
    syms = _load_symbols(args)
    if syms is None:
        sys.exit("give the game's symbols: --map game.map (or .elf), or --disc game.rpf to look for them")
    if args.text in (None, "-"):
        text = sys.stdin.read()
    else:
        with open(args.text, "rb") as f:
            text = f.read().decode("utf-8", "replace")
    sys.stdout.write(S.annotate(text, syms))


def cmd_games(args, fw):
    from undevlib import library
    folder = args.games or SCRIPT_DIR
    games, note = library.scan(folder)
    print("games folder: %s" % folder)
    if note:
        print("note: " + note)
    if not games:
        print("no .rpf, .dlf, .rvm, .iso or .wbfs discs here or in its subfolders")
    for g in games:
        d = library.details(g)
        print("  %-6s  %-6s  %-34s  %s" % (g["kind"].lstrip(".") if g["kind"] != "folder" else "folder",
                                          d.get("game_id") or "", (d.get("title") or d.get("error") or "")[:34], g["rel"]))


def cmd_ndev_info(args, fw):
    from undevlib import ndevinfo
    dirs = [args.drivers] if args.drivers else search_dirs()
    info = ndevinfo.scan(dirs, fw)
    for p in info["packages"]:
        print("NDEV package %s  (%s)" % (p["name"], p.get("date") or "?"))
        for d, kind, titles in p.get("changelog", [])[:3]:
            print("  %s %s: %s" % (d, kind, "; ".join(titles)))
        for d in p["drivers"]:
            for i in d["infs"]:
                print("  driver %s/%s  %s" % (d["name"], i["file"], i["driver_ver"]))
            for f in d["files"]:
                print("    %-24s %s" % (f["file"], f["version"] or ""))
        for i in p["installers"]:
            print("  installer %s  (%d files)" % (i["name"], len(i["tools"])))
            for t in i["tools"]:
                if t.get("version"):
                    print("    %-24s %-10s %s" % (t["file"], t["version"], t.get("description") or ""))
    print("firmware:")
    for label, name, status, src in info["firmware"]:
        print("  %-26s %s  %s" % (label, status, src))
    for s in info["sdks"]:
        r = s.get("rvl_bin", {})
        print("SDK %s  %s  rvl.bin: %s, IOS %s, title %s" % (s["name"], s.get("version") or "",
              r.get("signed", "-"), r.get("ios", "-"), r.get("title_id", "-")))
    d = ndevinfo.default_ddf(info)
    if d:
        print("NdevRun.ddf defaults: %s%s %r, FSTuserEnd %#x, LbaAlign %s" % (
            d["game_name"], d["company"], d["title"], d["user_end"],
            ", ".join("%s:%#x" % (p, a) for _x, p, a in d["lba_align"])))
    inst = info["installed"]
    for k, v in inst.items():
        if k not in ("settings", "tools"):
            print("installed %s: %s" % (k, v))


def run_gui(simple=False):
    import importlib.util
    if importlib.util.find_spec("PySide6") is None:
        print("The undev window needs PySide6:  pip install PySide6\n"
              "(or use the commands: python undev.py --help)")
        return 1
    if simple:
        from undevgui.simple import main as simple_main
        return simple_main()
    from undevgui.app import main as gui_main
    return gui_main()


def main():
    ap = argparse.ArgumentParser(prog="undev", description=__doc__.split("\n\n")[0].strip())
    ap.add_argument("--drivers", default=os.environ.get("UNDEV_DRIVERS"),
                    help="folder with Nintendo's NDEV-* or ND-Drivers-* folders (default: "
                         "UNDEV_DRIVERS, else undev.py's own folder, then the one above it)")
    ap.add_argument("--games", default=os.environ.get("UNDEV_GAMES"),
                    help="extra folder to look in for disc images (default: UNDEV_GAMES); "
                         "the current folder and undev.py's folder are always searched")
    ap.add_argument("--di-fpga", choices=("2009", "2007"), default="2009",
                    help="DI FPGA bitstream: 2009 (64-bit driver) or 2007 (32-bit driver)")
    ap.add_argument("--serial", type=lambda s: int(s, 16), help="NDEV serial (hex) to use")
    ap.add_argument("--version", action="version", version="undev " + UNDEV_VERSION)
    sub = ap.add_subparsers(dest="cmd")
    g = sub.add_parser("gui", help="open the undev window (also what running undev.py with no command does)")
    g.add_argument("--no-connect", action="store_true", help="don't boot the NDEV on start")
    g.add_argument("--no-elevate", action="store_true", help="Windows: don't ask for administrator rights")
    g.add_argument("--no-mockups", action="store_true", help="hide the proposed (mockup) pages")
    g.add_argument("--screenshots", action="store_true", help=argparse.SUPPRESS)
    sm = sub.add_parser("simple", help="open the simple window: only ODEM's controls, you pick the disc")
    sm.add_argument("--no-connect", action="store_true", help="don't boot the NDEV on start")
    sm.add_argument("--no-elevate", action="store_true", help="Windows: don't ask for administrator rights")
    st = sub.add_parser("setup", help="one-time driver setup (Windows: WinUSB; Linux: udev rule)")
    st.add_argument("--remove", action="store_true", help="undo the setup")
    st.add_argument("--pause", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("list")
    sub.add_parser("info")
    ini = sub.add_parser("init", help="load the USB chip programs and FPGAs")
    ini.add_argument("--force-fpga", action="store_true",
                     help="load the FPGAs even if their status reads 'configured'")
    ini.add_argument("--no-exi-patch", action="store_true",
                     help="load Nintendo's EXI TO USB program unchanged (no debug output)")
    ini.add_argument("--pause", action="store_true", help=argparse.SUPPRESS)
    rs = sub.add_parser("reset", help="hardware reset of the console (ODEM's Reset)")
    rs.add_argument("--console", action="store_true", help="ODEM's Console reset instead")
    e = sub.add_parser("extract")
    e.add_argument("out_dir")
    s = sub.add_parser("serve")
    s.add_argument("image")
    s.add_argument("--password", help="the password of a password-protected .rvm (makervm -e)")
    s.add_argument("--header", type=lambda v: int(v, 0), default=None,
                   help="bytes to skip at file start (default: 0x8000 for a mastered .gcm/.rvm, "
                        "0 for a raw image, worked out from where the disc header is)")
    s.add_argument("--disc-size", type=lambda v: int(v, 0),
                   help="report this disc size (zero-fill past end of file)")
    s.add_argument("--reset", action="store_true", help="pulse NDEV reset after loading")
    s.add_argument("--swap", action="append", metavar="IMAGE", default=[],
                   help="another disc to change to with the S key (repeat for more; two-disc games)")
    s.add_argument("--real-speed", action="store_true",
                   help="serve at a real drive's speed (3 MiB/s plus seek time, like ODEM)")
    s.add_argument("-v", "--verbose", action="store_true")
    i = sub.add_parser("inspect", help="describe a disc source without touching the NDEV")
    i.add_argument("image")
    i.add_argument("--password", help="the password of a password-protected .rvm (makervm -e)")
    i.add_argument("--header", type=lambda v: int(v, 0), default=None)
    i.add_argument("--verify", action="store_true",
                   help=".rpf: check every FST file against the table; master: check the disc's CRC-16")
    i.add_argument("--entries", action="store_true", help=".rpf: list the table")
    b = sub.add_parser("build", help="make an .rpf or .dlf from a game folder (sys/ + files/)")
    b.add_argument("folder", help="folder with sys/ (boot.bin, bi2.bin, apploader.img, main.dol) and files/")
    b.add_argument("output", help="output .rpf, .dlf (writes .rcf and .dsf next to it) or .rvm (a master)")
    b.add_argument("--system-area", metavar="FILE",
                   help="take disc 0x40000-0x840000 (partition table, dev-signed ticket/TMD) from this "
                        "SDK rvl.bin, .rpf or .rcf (default: the folder's disc/rvl.bin, else the SDK's)")
    b.add_argument("--id", help="6-character game ID (default: from sys/boot.bin)")
    b.add_argument("--title", help="disc title (default: from sys/boot.bin)")
    b.add_argument("--dual-layer", action="store_true", help="FSTuserEnd 0x1DC000000 instead of 0x100000000")
    b.add_argument("--inner", action="store_true", help="lay files out from the inside instead of the outer edge")
    b.add_argument("--absolute", action="store_true", help=".dlf: write absolute paths (for Nintendo's ODEM)")
    up = sub.add_parser("unpack", help="unpack an .rpf (or .dlf) into an editable game folder")
    up.add_argument("image")
    up.add_argument("out_dir")
    cv = sub.add_parser("convert", help="rebuild a retail disc (.iso, .wbfs) as a dev disc on the SDK's system "
                                        "area (no re-signing): an .rpf, or a game folder with a .dlf")
    cv.add_argument("image")
    cv.add_argument("output", nargs="?", help="the .rpf to write (default: next to the image); with --dlf, the folder")
    cv.add_argument("--dlf", action="store_true", help="extract the game into a folder and write a .dlf for it")
    cv.add_argument("--key", metavar="FILE", help="the Wii common key: keys.bin (BootMii), otp.bin or common-key.bin "
                                                  "(default: looked for next to the disc, in the games folder and undev's folder)")
    cv.add_argument("--system-area", metavar="FILE",
                    help="SDK rvl.bin to use (default: the SDK whose IOS matches the game's, else the newest)")
    ms = sub.add_parser("master", help="write an RVT-R master (.rvm, or .gcm for GameCube) like the SDK's makervm")
    ms.add_argument("source", help="a game folder, .rpf, .dlf, GameCube .iso/.gcm, or another master")
    ms.add_argument("output", nargs="?", help="the master to write (default: next to the source, .rvm or .gcm)")
    ms.add_argument("--password", help="protect it with this password (makervm -e; needs the SDK's makervm.dll)")
    ms.add_argument("--trim", action="store_true", help="stop after the last file instead of filling the whole "
                                                        "disc (makervm -q)")
    ms.add_argument("--source-password", metavar="PW", help="the source's password, if it's a protected master "
                                                            "undev can't open without it")
    ms.add_argument("--system-area", metavar="FILE", help="game folder: SDK rvl.bin to use (as for build)")
    ul = sub.add_parser("unlock", help="save a copy of a password-protected master that needs no password")
    ul.add_argument("master")
    ul.add_argument("output", nargs="?", help="default: <name>-unlocked.rvm next to it")
    ul.add_argument("--password", help="the password, if undev can't open the master without it")
    hb = sub.add_parser("hub", help="share this NDEV on the network (run it on a Raspberry Pi next to the NDEV)")
    hb.add_argument("--name", help="what other computers see (default: this computer's name)")
    hb.add_argument("--port", type=int, default=2626, help="TCP and UDP port (default 2626)")
    hb.add_argument("--password", help="clients must give this password (or UNDEV_HUB_PASSWORD)")
    hb.add_argument("--password-file", metavar="FILE", help="read the password from a file")
    hb.add_argument("--no-boot", action="store_true", help="don't boot the NDEV on start")
    hb.add_argument("--no-discovery", action="store_true", help="don't answer discovery broadcasts")
    hb.add_argument("--games", default=argparse.SUPPRESS, metavar="FOLDER",
                    help="the hub's games folder (also accepted before 'hub')")
    hb.add_argument("--console-port", metavar="PORT", help="read the console's debug output from this serial "
                    "port (e.g. /dev/ttyUSB0) instead of EXI TO USB")
    hb.add_argument("--install", action="store_true", help="Linux (Raspberry Pi), with sudo: install the USB rule "
                    "and a systemd service that runs the hub, start it, and show its address")
    hb.add_argument("--uninstall", action="store_true", help="with sudo: stop the hub and remove its service")
    hb.add_argument("--user", help="--install: the user the hub runs as (default: the one who ran sudo)")
    hb.add_argument("--timestamps", action="store_true", help="put the date and time on each log line "
                                                              "(for a log file; the systemd journal adds its own)")
    fd = sub.add_parser("find", help="list the undev hubs on the network")
    fd.add_argument("--timeout", type=float, default=1.5)
    rm_ = sub.add_parser("remote", help="use a hub: status, games, serve NAME, serve-local FILE, send FILE, stop, "
                                        "eject, errors retry|fatal|off, pause on|off, speed on|off, swap NAME, "
                                        "reset, boot, log")
    rm_.add_argument("address", nargs="?", help="host[:port] (default: the only hub that answers on the network)")
    rm_.add_argument("action", choices=("status", "games", "serve", "serve-local", "send", "stop", "eject", "errors",
                                        "pause", "speed", "swap", "reset", "boot", "log"))
    rm_.add_argument("what", nargs="?", help="the game, file, mode or on/off")
    rm_.add_argument("--password", help="the hub's password (or UNDEV_HUB_PASSWORD)")
    rm_.add_argument("--password-file", metavar="FILE")
    rm_.add_argument("--real-speed", action="store_true", help="serve: at a real drive's speed")
    rm_.add_argument("--no-reset", action="store_true", help="serve: don't reset the console")
    rm_.add_argument("--console", action="store_true", help="reset: ODEM's Console reset")
    rm_.add_argument("--overwrite", action="store_true", help="send: replace a file the hub already has")
    pk = sub.add_parser("pack", help="pack a .dlf (with its .rcf, .dsf and files) into one .rpf")
    pk.add_argument("dlf")
    pk.add_argument("output", help="the .rpf to write (or .rvm for a master)")
    sub.add_parser("ndev-info", help="show what undev reads from the NDEV folder, SDK and NDEV software")
    sub.add_parser("games", help="list the discs in the games folder and its subfolders")
    co = sub.add_parser("console", help="show the console's debug output (OSReport)")
    co.add_argument("--serial", metavar="PORT", help="read a serial port (e.g. COM3) instead of EXI TO USB")
    co.add_argument("--peek", action="store_true",
                    help="show what each chip's UART has received (finds which chip hears the console)")
    co.add_argument("--regs", action="store_true",
                    help="dump the EXI bridges' FPGA registers twice and mark changes (diagnostic)")
    co.add_argument("--encoding", default="utf-8", help="text encoding (e.g. shift_jis)")
    co.add_argument("--map", metavar="FILE", help="the game's .map or .elf: crash dumps get function names")
    co.add_argument("--disc", metavar="DISC", help="look for the symbols next to (or on) this disc")
    sy = sub.add_parser("symbolize", help="add function names to a saved crash dump (OSPanic, exceptions)")
    sy.add_argument("text", nargs="?", help="the saved output (default: read it from the input)")
    sy.add_argument("--map", metavar="FILE", help="the game's .map (CodeWarrior or GNU) or .elf")
    sy.add_argument("--disc", metavar="DISC", help="look for the symbols next to (or on) this disc")
    if len(sys.argv) == 1:
        return run_gui()
    args = ap.parse_args()
    if args.cmd is None or args.cmd == "gui":
        return run_gui()
    if args.cmd == "simple":
        return run_gui(simple=True)
    if args.drivers:
        fw = FirmwareStore(args.drivers, args.di_fpga)
    else:
        fw = FirmwareStore([SCRIPT_DIR, os.path.dirname(SCRIPT_DIR)], args.di_fpga)
    if getattr(args, "image", None):
        args.image = find_game(args.image, args.games)
    if getattr(args, "master", None):
        args.master = find_game(args.master, args.games)
    if args.cmd == "extract":
        fw.extract_all(args.out_dir)
    elif args.cmd == "init":
        if os.name == "nt" and _win_elevate_self():
            return
        ok = False
        try:
            ok = bring_up(fw, force_fpga=args.force_fpga, exi_patch=not args.no_exi_patch)
        except Exception:
            if not args.pause:
                raise
            import traceback
            traceback.print_exc()   # show it before the window waits and closes
        finally:
            if args.pause:
                input("\nPress Enter to close this window.")
        sys.exit(0 if ok else 1)
    else:
        {"list": cmd_list, "info": cmd_info, "reset": cmd_reset, "serve": cmd_serve,
         "inspect": cmd_inspect, "setup": cmd_setup, "build": cmd_build, "unpack": cmd_unpack,
         "pack": cmd_pack, "ndev-info": cmd_ndev_info, "console": cmd_console, "games": cmd_games,
         "convert": cmd_convert, "master": cmd_master, "unlock": cmd_unlock, "hub": cmd_hub, "find": cmd_find,
         "remote": cmd_remote, "symbolize": cmd_symbolize}[args.cmd](args, fw)


if __name__ == "__main__":
    main()

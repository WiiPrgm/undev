#!/usr/bin/env python3
"""
Offline self-test for undev.

Simulates the NDEV DI bridge at the USB level (FX2 vendor requests, the 0xBEEF
register protocol, DI FIFO on EP6) using the register semantics recovered from
the drivers, then plays the console side: DI reset, Inquiry, Read-Disc-ID,
a data read and RequestError.  It checks undev's protocol framing and state
machine - it says nothing about whether the real hardware behaves this way.

Run:  python test_undev_mock.py
"""
import os
import struct
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import undev as nt


class FakeDIBridge:
    """USB-level model of the DI-to-USB FX2+FPGA, as described in NDEV_Reference.md."""

    idProduct = nt.PID_DI
    bcdDevice = 0x0101
    bus = 1
    address = 7

    def __init__(self):
        self.regs = {a: 0 for a in range(0, 0x20, 2)}
        self.regs[nt.DI_STATUS] = 0xFFFF          # no events pending
        self.regs[nt.DI_FIFO_CTL] = 0x0040        # FIFO ready
        self.regs[nt.DI_FPGA_VER] = 4
        self.pending_resp = b""
        self.fifo = bytearray()
        self.ctrl_log = []
        self.eeprom = bytearray(0x2000)
        sn = struct.pack(">I", 0x12345678) + b"\x00" * 8
        crc = nt.crc16_arc(sn + b"\xff\xff\xff\xff")
        self.eeprom[0x1FF0:0x2000] = sn + struct.pack("<H", crc) + b"\xff\xff"

    # --- pyusb-ish surface -------------------------------------------------
    def ctrl_transfer(self, bmRequestType, bRequest, wValue, wIndex, data_or_len, timeout=None):
        self.ctrl_log.append((bmRequestType, bRequest, wValue, wIndex))
        if bmRequestType == 0xC0:
            if bRequest == nt.REQ_EEPROM_READ:
                return self.eeprom[wIndex:wIndex + data_or_len]
            if bRequest == nt.REQ_FPGA:
                return bytes([1])
            return bytes(data_or_len)
        return len(data_or_len)

    def write(self, ep, data, timeout=None):
        data = bytes(data)
        if ep == nt.EP_DIFIFO_OUT:
            self.fifo += data
            return len(data)
        assert ep == nt.EP_CMD_OUT
        w0, w1, c0, c1 = struct.unpack_from("<4H", data, 0)
        addr = (w0 << 16) | w1
        count = (c0 << 16) | c1
        assert data[-2:] == b"\xEF\xBE", "missing 0xBEEF terminator"
        if addr & 0x80000000:
            addr &= 0x7FFFFFFF
            words = struct.unpack_from("<%dH" % count, data, 8)
            for i, w in enumerate(words):
                a = addr + 2 * i
                if a == nt.DI_STATUS:          # write-1-to-acknowledge
                    self.regs[a] |= w
                else:
                    self.regs[a] = w
        else:
            body = b"".join(struct.pack("<H", self.regs.get(addr + 2 * i, 0)) for i in range(count))
            self.pending_resp = data[:8] + body + b"\xEF\xBE"
        return len(data)

    def read(self, ep, n, timeout=None):
        assert ep == nt.EP_RESP_IN
        out, self.pending_resp = self.pending_resp[:n], self.pending_resp[n:]
        return out

    def is_kernel_driver_active(self, i):
        return False

    def set_configuration(self):
        pass

    def get_active_configuration(self):
        class EP:
            wMaxPacketSize = 512
        return {(0, 0): [EP(), EP(), EP(), EP()]}

    # --- console side helpers ---------------------------------------------
    def console_command(self, cmd12):
        for i in range(6):
            self.regs[2 * i] = struct.unpack_from("<H", cmd12, 2 * i)[0]
        self.regs[nt.DI_STATUS] &= ~0x80

    def console_reset(self):
        self.regs[nt.DI_STATUS] &= ~0x40

    def take(self, n):
        out, self.fifo = bytes(self.fifo[:n]), self.fifo[n:]
        return out


def run_until_idle(emu, limit=200):
    for _ in range(limit):
        if not emu.poll_once():
            return
    raise AssertionError("emulator never went idle")


def main():
    # stub pyusb's util module so claim_interface etc. are no-ops
    class _Util:
        @staticmethod
        def claim_interface(d, i): pass
        @staticmethod
        def release_interface(d, i): pass
        @staticmethod
        def dispose_resources(d): pass

    class _Core:
        class USBError(Exception):
            pass

    class _USB:
        util = _Util
        core = _Core

    nt._usb = lambda: _USB

    disc = bytearray(0x40000)
    disc[0:6] = b"RABAZZ"                    # game code + maker
    disc[0x18:0x1C] = b"\x5D\x1C\x9E\xA3"    # Wii magic
    for i in range(0x8000, 0x20000):
        disc[i] = i & 0xFF
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".iso")
    tmp.write(disc)
    tmp.close()

    fake = FakeDIBridge()
    di = nt.DIBridge(fake)
    di.open()
    assert fake.regs[nt.DI_USB_MODE] == 0x0F, "high-speed mode register not set"
    assert di.serial_number() == 0x12345678
    emu = nt.DriveEmulator(di, nt.DiscImage(tmp.name), loaded=True, verbose=True)
    emu.start()
    assert fake.regs[nt.DI_CONTROL] & 0x08, "cover should read as closed"

    fake.console_reset()
    run_until_idle(emu)

    fake.console_command(bytes.fromhex("12000000" "00000000" "00000020"))
    run_until_idle(emu)
    inq = fake.take(32)
    assert inq[:8] == bytes.fromhex("0000020120021130"), inq.hex()

    # a normal read before the disc ID was read must fail with 020401
    fake.console_command(bytes.fromhex("A8000000" "00000000" "00000020"))
    run_until_idle(emu)
    assert emu.last_error == nt.E_DISC_ID_NOT_READ
    fake.console_command(bytes.fromhex("E0000000" "00000000" "00000000"))
    run_until_idle(emu)
    assert fake.take(4) == bytes([nt.ST_ID_NOT_READ, 0x02, 0x04, 0x01])

    fake.console_command(bytes.fromhex("A8000040" "00000000" "00000020"))
    run_until_idle(emu)
    assert fake.take(32) == bytes(disc[:32])
    assert emu.state == nt.ST_READY

    # 0x18000 bytes from 0x8000 -> crosses 32 KB boundaries, must arrive intact
    fake.console_command(bytes.fromhex("A8000000") + struct.pack(">II", 0x8000 >> 2, 0x18000))
    run_until_idle(emu)
    assert fake.take(0x18000) == bytes(disc[0x8000:0x20000])

    # out of range
    fake.console_command(bytes.fromhex("A8000000") + struct.pack(">II", 0x100000 >> 2, 0x20))
    run_until_idle(emu)
    assert emu.last_error == nt.E_LBA_OUT_OF_RANGE
    assert not fake.regs[nt.DI_CONTROL] & 0x04, "ERROR line should be asserted (bit2 low)"

    test_drive_controls(tmp.name, disc)
    os.unlink(tmp.name)
    test_rpf()
    print("\nall mock checks passed")


def cmd(op, off=0, length=0x20, sub=0):
    return bytes([op, 0, 0, sub]) + struct.pack(">II", off >> 2, length)


def test_drive_controls(path, disc):
    """ODEM's controls: eject/load, disc swap, error emulation, pause, real speed, error names."""
    import time
    lines = []
    fake = FakeDIBridge()
    di = nt.DIBridge(fake)
    di.open()
    emu = nt.DriveEmulator(di, nt.DiscImage(path), loaded=True, out=lines.append)
    emu.cover_time = 0.05
    emu.start()

    def boot():
        fake.console_reset(); run_until_idle(emu)
        fake.console_command(cmd(0xA8, 0, 0x20, 0x40)); run_until_idle(emu)
        return fake.take(32)

    def status():
        fake.console_command(bytes.fromhex("DB000000" "00000000" "00000000")); run_until_idle(emu)
        return struct.unpack(">I", fake.take(4))[0]

    def wait_cover():
        end = time.monotonic() + 2
        while emu.cover_phase == 3 and time.monotonic() < end:
            time.sleep(0.01); emu.poll_once()

    def bits():
        return fake.regs[nt.DI_CONTROL] & 0x18

    assert boot()[:6] == b"RABAZZ" and emu.state == nt.ST_READY
    assert bits() == 0x18 and status() == 0, "closed: cover and eject lines high, status 0"

    # eject: cover lines drop, reads fail with "medium not present", status 3 then 1
    emu.eject_load(); emu.poll_once()
    assert emu.state == nt.ST_COVER_OPEN and emu.cover_status() == "opening" and bits() == 0
    assert status() == 3, "moving: status 3"
    fake.console_command(cmd(0xA8, 0x8000)); run_until_idle(emu)
    assert emu.last_error == nt.E_MEDIUM_NOT_PRESENT
    wait_cover()
    assert emu.cover_status() == "open" and bits() == 0x10 and status() == 1, "open: eject line back up"
    print("eject: cover opens in %.2f s, reads fail with medium not present" % emu.cover_time)

    # load: "medium may have changed" until the console resets the drive
    emu.eject_load(); emu.poll_once()
    assert emu.cover_status() == "closing"
    wait_cover()
    assert emu.state == nt.ST_DISC_CHANGED and bits() == 0x18 and status() == 0
    fake.console_command(cmd(0xA8, 0x8000)); run_until_idle(emu)
    assert emu.last_error == nt.E_MEDIUM_CHANGED
    assert boot()[:6] == b"RABAZZ" and emu.state == nt.ST_READY
    print("load: medium may have changed, then reset + disc ID -> ready")

    # turning round half way: eject, then load before it's open
    emu.eject_load(); emu.poll_once(); time.sleep(0.02)
    emu.eject_load(); emu.poll_once()
    assert emu.cover_status() == "closing" and emu.cover_dur < emu.cover_time
    wait_cover(); boot()
    assert emu.state == nt.ST_READY

    # eject during a read: the transfer stops with "operator medium removal request"
    fake.console_command(cmd(0xA8, 0x8000, 0x18000)); emu.poll_once()       # dispatch only
    assert emu.pending is not None
    emu.eject_load(); run_until_idle(emu)
    assert emu.last_error == nt.E_MEDIUM_REMOVAL_REQ and emu.pending is None
    wait_cover(); emu.eject_load(); emu.poll_once(); wait_cover(); fake.take(0x18000); boot()
    print("eject mid-read: operator medium removal request")

    # swap discs: opens, changes the image, closes; the console then reads the new ID
    other = bytearray(disc); other[0:6] = b"RXYZ01"
    tmp2 = tempfile.NamedTemporaryFile(delete=False, suffix=".iso"); tmp2.write(other); tmp2.close()
    emu.swap(nt.DiscImage(tmp2.name), "disc 2"); emu.poll_once(); wait_cover()
    emu.poll_once(); wait_cover()
    assert emu.state == nt.ST_DISC_CHANGED and boot()[:6] == b"RXYZ01"
    os.unlink(tmp2.name)
    print("swap: new disc's ID after the cover closes")

    # disc error emulation
    emu.set_error_mode("retry")
    fake.console_command(cmd(0xA8, 0x8000, 0x8000)); run_until_idle(emu)
    assert emu.last_error == nt.E_UNRECOVERED_READ and not fake.take(0x8000)
    emu.set_error_mode("fatal")
    fake.console_command(cmd(0xA8, 0x8000)); run_until_idle(emu)
    assert emu.last_error == nt.E_MOTOR_STOPPED
    fake.console_command(cmd(0xAB, 0x8000)); run_until_idle(emu)
    assert emu.last_error == nt.E_MOTOR_STOPPED
    emu.set_error_mode(None)
    fake.console_command(cmd(0xA8, 0x8000)); run_until_idle(emu)
    assert emu.last_error == 0 and fake.take(0x20) == bytes(disc[0x8000:0x8020])
    print("disc errors: retry -> unrecovered read error, fatal -> motor stopped (reads and seeks)")

    # pause: the data waits until it's released
    emu.set_paused(True)
    fake.console_command(cmd(0xA8, 0x8000, 0x8000)); run_until_idle(emu)
    assert emu.pending is not None and not fake.fifo, "paused: no data yet"
    emu.set_paused(False); run_until_idle(emu)
    assert fake.take(0x8000) == bytes(disc[0x8000:0x10000])
    print("pause: data held until released")

    # real drive speed: 3 MiB/s plus seek time
    emu.set_real_speed(True)
    emu.head = 0x30000000                                   # far away: a long seek
    t = time.perf_counter()
    fake.console_command(cmd(0xA8, 0x8000, 0x10000)); run_until_idle(emu)
    took = time.perf_counter() - t
    want = (0x30000000 - 0x8000) * nt.K_SEEK + 0x10000 * nt.K_RATE
    assert fake.take(0x10000) == bytes(disc[0x8000:0x18000]) and took >= want * 0.95, (took, want)
    emu.set_real_speed(False)
    print("real speed: 64 KiB after a 768 MB seek took %.1f ms (expected %.1f)" % (took * 1000, want * 1000))
    assert emu.read_speed and emu.read_speed > 0

    # named errors, with repeats collapsed
    del lines[:]
    for _ in range(5):
        fake.console_command(cmd(0xA8, 0x100000)); run_until_idle(emu)
    fake.console_command(cmd(0xA8, 0x8000, 0x20, 0x3F)); run_until_idle(emu)    # invalid field
    errs = [l for l in lines if "drive error" in l or "same error" in l]
    assert errs[0].startswith("drive error 052100 (Read at 0x100000, 0x20 bytes): logical block address out of range"), errs
    assert errs[1] == "  (the same error 4 more times)" and errs[2].startswith("drive error 052400"), errs
    print("error log:", errs[0])
    print("drive control checks passed")



# --------------------------------------------------------------------------
# .rpf packed discs
# --------------------------------------------------------------------------
def build_rpf(path):
    """Writes a small synthetic .rpf laid out like the real samples."""
    PART = 0x838000
    PDATA = PART + 0x8000                         # 0x840000
    prefix = bytearray(PDATA)
    prefix[0:6] = b"RTSTZZ"
    prefix[0x18:0x1C] = b"\x5D\x1C\x9E\xA3"
    prefix[0x20:0x2D] = b"Synthetic rpf"
    prefix[0x60] = prefix[0x61] = 1               # no hashing, no encryption
    prefix[0x40000:0x40008] = struct.pack(">II", 2, 0x40020 >> 2)
    prefix[0x40020:0x40030] = struct.pack(">IIII", 0x50000 >> 2, 1, PART >> 2, 0)
    prefix[PART + 0x2B8:PART + 0x2BC] = struct.pack(">I", 0x8000 >> 2)

    files = {"data/a.bin": (0xFF000000, bytes((i * 7) & 0xFF for i in range(0x1234))),
             "b.bin": (0xFF100000, b"\xAB" * 0x40)}
    # FST: root, dir "data", data/a.bin, b.bin
    names = b"data\0a.bin\0b.bin\0"
    fst = struct.pack(">III", 0x01000000, 0, 4)
    fst += struct.pack(">III", 0x01000000 | 0, 0, 3)          # dir 'data', ends before entry 3
    fst += struct.pack(">III", 5, files["data/a.bin"][0] >> 2, len(files["data/a.bin"][1]))
    fst += struct.pack(">III", 11, files["b.bin"][0] >> 2, len(files["b.bin"][1]))
    fst += names
    fst += b"\0" * (-len(fst) % 4)                 # FST size is stored in 4-byte units
    FST_OFF = 0x3000
    sysarea = bytearray(FST_OFF + len(fst))
    sysarea[0:0x80] = prefix[0:0x80]
    sysarea[0x420:0x42C] = struct.pack(">III", 0x2460 >> 2, FST_OFF >> 2, (len(fst) + 3) >> 2)
    sysarea[FST_OFF:] = fst
    sysarea = bytes(sysarea)

    ents, data_off, blobs = [], PDATA, []
    for addr, blob in [(0, sysarea)] + [files[k] for k in ("data/a.bin", "b.bin")]:
        ents.append((addr, data_off, len(blob)))
        blobs.append(blob)
        data_off += len(blob)
    ents.append((0xFF7C0000, data_off, 0x100000000))
    n = len(ents)
    base = 0x20 + 24 * n
    with open(path, "wb") as f:
        f.write(struct.pack("<8I", nt.RpfImage.MAGIC, 0, 0x20, 0, 0x20, n, base, 0))
        for e in ents:
            f.write(struct.pack("<3Q", *e))
        f.write(prefix)
        for b in blobs:
            f.write(b)
    return PDATA, sysarea, files


def test_rpf():
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".rpf")
    tmp.close()
    PDATA, sysarea, files = build_rpf(tmp.name)
    img = nt.open_image(tmp.name)
    assert isinstance(img, nt.RpfImage), "magic not detected"
    assert img.part_data == PDATA, hex(img.part_data)
    assert img.size == 0x100000000, hex(img.size)
    assert img.disc_header()["game_id"] == "RTSTZZ"

    data, ok = img.read(0, 6)
    assert data == b"RTSTZZ" and ok
    # a read straddling the end of the raw prefix and the start of partition data
    data, _ = img.read(PDATA - 16, 32)
    assert data[:16] == b"\x00" * 16 and data[16:] == sysarea[:16]
    a_off, a = files["data/a.bin"]
    data, _ = img.read(PDATA + a_off, len(a))
    assert data == a
    # straddling the end of a file into a gap -> zeros after the file
    data, _ = img.read(PDATA + a_off + len(a) - 4, 12)
    assert data == a[-4:] + b"\x00" * 8
    # gap far from any entry
    assert img.read(PDATA + 0x80000000, 64)[0] == b"\x00" * 64
    # past the end of the emulated disc
    assert img.read(img.size - 16, 32)[1] is False

    flist, _ = img.fst_files()
    assert [p for _, _, p in flist] == ["data/a.bin", "b.bin"], flist
    problems, count = img.verify()
    assert not problems and count == 2, problems

    # through the drive emulator: disc ID from the raw prefix, then a file
    fake = FakeDIBridge()
    di = nt.DIBridge(fake)
    di.open()
    emu = nt.DriveEmulator(di, img, loaded=True)
    emu.start()
    fake.console_reset()
    run_until_idle(emu)
    fake.console_command(bytes.fromhex("A8000040" "00000000" "00000020"))
    run_until_idle(emu)
    assert fake.take(32)[:6] == b"RTSTZZ"
    want = (PDATA + a_off) >> 2
    fake.console_command(bytes.fromhex("A8000000") + struct.pack(">II", want, 0x1240))
    run_until_idle(emu, limit=400)
    got = fake.take(0x1240)
    assert got == a + b"\x00" * (0x1240 - len(a)), "file read through DI differs"

    # a damaged header is rejected
    with open(tmp.name, "r+b") as f:
        f.seek(0x18)
        f.write(struct.pack("<I", 0x1234))
    try:
        nt.RpfImage(tmp.name)
        raise AssertionError("damaged header accepted")
    except nt.RpfError:
        pass
    os.unlink(tmp.name)
    print("rpf checks passed")


if __name__ == "__main__":
    main()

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
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import undev as nt


class FakeDIBridge:
    """USB-level model of the DI-to-USB FX2+FPGA, as described in NDEV_Reference.md."""

    idProduct = nt.PID_DI
    bcdDevice = 0x0101
    bus = 1
    address = 7
    AI_CAPACITY = 0x40000                       # the model's audio FIFO, in bytes

    def __init__(self):
        self.regs = {a: 0 for a in range(0, 0x20, 2)}
        self.regs[nt.DI_STATUS] = 0xFFFF          # no events pending
        self.regs[nt.DI_FIFO_CTL] = 0x0040        # FIFO ready
        self.regs[nt.DI_FPGA_VER] = 4
        self.pending_resp = b""
        self.fifo = bytearray()
        self.ai_sent = bytearray()                # everything written to the audio FIFO
        self.ai_level = 0                         # bytes the console hasn't played yet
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
        if ep == nt.EP_AIFIFO_OUT:
            assert self.ai_level + len(data) <= self.AI_CAPACITY, "audio FIFO overrun"
            self.ai_sent += data
            self.ai_level += len(data)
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
                elif a == nt.AI_FIFO_CTL:      # bit 0x80 is status; bit 2 low resets the FIFO
                    self.regs[a] = w & ~0x80
                    if not w & 0x04:
                        self.ai_level = 0
                else:
                    self.regs[a] = w
        else:
            body = b"".join(struct.pack("<H", self.reg_value(addr + 2 * i)) for i in range(count))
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

    def reg_value(self, a):
        if a == nt.AI_FIFO_CTL:                  # "room for a block" status bit
            room = self.AI_CAPACITY - self.ai_level >= 0x1C000
            return self.regs[a] | (0x80 if room else 0)
        if a == nt.AI_FIFO_COUNT:
            return self.ai_level // 8
        return self.regs.get(a, 0)

    # --- console side helpers ---------------------------------------------
    def ai_play(self, n):
        """The console plays n bytes of streamed audio (only while the FIFO is enabled)."""
        if not self.regs[nt.AI_FIFO_CTL] & 1:
            self.ai_level = max(0, self.ai_level - n)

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


def install_usb_stub():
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


def main():
    install_usb_stub()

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

    os.unlink(tmp.name)
    test_drive_controls()
    test_read_cache()
    test_dtk_decoder()
    test_streaming()
    test_gamecube_images()
    test_rpf()
    print("\nall mock checks passed")


def cmd(op, off=0, length=0x20, sub=0):
    return bytes([op, 0, 0, sub]) + struct.pack(">II", off >> 2, length)


FAR = 0x300000         # well past the 1 MiB the read-ahead cache holds after the disc ID


def big_disc(size=0x800000, seed=11):
    """A 'RABAZZ' Wii disc with random contents, so every byte read can be checked."""
    import random
    d = bytearray(random.Random(seed).getrandbits(8 * size).to_bytes(size, "little"))
    d[0:6] = b"RABAZZ"
    d[0x18:0x1C] = b"\x5d\x1c\x9e\xa3"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".iso")
    tmp.write(d)
    tmp.close()
    return tmp.name, d


def test_drive_controls():
    """ODEM's controls: eject/load, disc swap, error emulation, pause, real speed, error names."""
    import time
    path, disc = big_disc()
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

    # eject during a read of data that isn't cached: "operator medium removal request"
    fake.console_command(cmd(0xA8, FAR, 0x18000)); emu.poll_once()          # dispatch only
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
    emu.set_error_mode("retry")                 # (it empties the cache, so even cached data fails)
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
    fake.console_command(cmd(0xA8, FAR, 0x8000)); run_until_idle(emu)
    assert emu.pending is not None and not fake.fifo, "paused: no data yet"
    emu.set_paused(False); run_until_idle(emu)
    assert fake.take(0x8000) == bytes(disc[FAR:FAR + 0x8000])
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
        fake.console_command(cmd(0xA8, 0x1000000)); run_until_idle(emu)
    fake.console_command(cmd(0xA8, 0x8000, 0x20, 0x3F)); run_until_idle(emu)    # invalid field
    errs = [l for l in lines if "drive error" in l or "same error" in l]
    assert errs[0].startswith("drive error 052100 (Read at 0x1000000, 0x20 bytes): logical block address out of range"), errs
    assert errs[1] == "  (the same error 4 more times)" and errs[2].startswith("drive error 052400"), errs
    print("error log:", errs[0])
    os.unlink(path)
    print("drive control checks passed")


def test_read_cache():
    """ODEM's read-ahead cache: what it keeps, when it reads ahead, and what it changes."""
    import random
    path, disc = big_disc()
    fake = FakeDIBridge()
    di = nt.DIBridge(fake)
    di.open()
    emu = nt.DriveEmulator(di, nt.DiscImage(path), loaded=True, out=lambda *a: None)
    emu.cover_time = 0.05
    emu.start()
    c = emu.cache
    B = nt.CACHE_BLOCK

    def read(off, n, sub=0):
        fake.console_command(cmd(0xA8, off, n, sub)); run_until_idle(emu)
        return fake.take(n)

    fake.console_reset(); run_until_idle(emu)
    assert read(0, 0x20, 0x40) == bytes(disc[:0x20])
    # the ID read stopped part-way through block 0, so the drive read ahead while idle,
    # until the ring was full up to the block before the one read from: 31 blocks
    assert c.start == 0 and c.end == 31 * B and c.wr == 31 * B and c.prefetch and not c.room_ahead()
    fetched, hits = emu.cache_fetched, emu.cache_hits
    fake.console_command(cmd(0xA8, 0x8000, 0x18000)); emu.poll_once()        # the command
    while emu.pending is not None:
        emu.poll_once()                                                      # its data
    assert fake.take(0x18000) == bytes(disc[0x8000:0x20000])
    assert emu.cache_fetched == fetched and emu.cache_hits == hits + 0x18000, "all from memory"
    assert c.start == B, "blocks before the read's are dropped"
    run_until_idle(emu)
    # the ring fills again up to the block before the reader: 32 blocks from 0x18000
    assert c.start == 0x18000 and c.end == 0x18000 + nt.CACHE_RING and emu.cache_fetched == fetched + 4 * B
    print("cache: the disc ID read fills 31 blocks ahead; a later read comes from memory, "
          "and reading ahead carries on behind it")

    # cached data ignores the cover and Pause (ODEM checks them only when it reads the disc)
    fake.console_command(cmd(0xA8, 0x40000, 0x10000)); emu.poll_once()
    emu.set_paused(True); emu.eject_load()
    run_until_idle(emu)
    assert emu.last_error == 0 and fake.take(0x10000) == bytes(disc[0x40000:0x50000])
    emu.set_paused(False)
    end = time.monotonic() + 2
    while emu.cover_phase == 3 and time.monotonic() < end:
        time.sleep(0.01); emu.poll_once()
    emu.eject_load()
    while emu.cover_phase != 0 and time.monotonic() < end + 2:
        time.sleep(0.01); emu.poll_once()
    fake.console_reset(); run_until_idle(emu)
    assert c.start == c.end == 0, "a drive reset empties the cache"
    read(0, 0x20, 0x40)
    print("cache: a cached read finishes even with Pause on and the cover opening; reset empties it")

    # ODEM's quirk: a read that ends exactly at the end of the cached data doesn't read ahead
    fetched = emu.cache_fetched
    assert read(FAR, B) == bytes(disc[FAR:FAR + B])
    assert c.start == FAR and c.end == FAR + B and emu.cache_fetched == fetched + B and c.prefetch
    assert not c.room_ahead() and not emu.prefetch()
    # one that ends part-way through a block does
    assert read(FAR + B, 0x100) == bytes(disc[FAR + B:FAR + B + 0x100])
    assert c.end == FAR + 32 * B, "fills the ring up to the block before the one last read"
    print("cache: no read-ahead after a read ending on the cached data's end (ODEM's quirk)")

    # Offset (0xD9) empties it; reads past the end of the disc get zeros and 'end of user area'
    fake.console_command(bytes([0xD9, 0, 0, 0]) + bytes(8)); run_until_idle(emu); fake.take(4)
    assert c.start == c.end == 0 and not c.prefetch
    size = len(disc)
    got = read(size - 0x40, 0x80)
    assert got == bytes(disc[-0x40:]) and emu.last_error == nt.E_END_OF_USER_AREA, "the data, then the error"
    # an image that ends part-way through a block: the rest of that block is zeros
    with open(path, "r+b") as f:
        f.truncate(size - 0x100)
    emu2 = nt.DriveEmulator(di, nt.DiscImage(path), loaded=True, out=lambda *a: None)
    emu2.state = nt.ST_READY
    fake.console_command(cmd(0xA8, size - 0x200, 0x200)); run_until_idle(emu2)
    assert fake.take(0x200) == bytes(disc[size - 0x200:size - 0x100]) + bytes(0x100)
    assert emu2.last_error == nt.E_END_OF_USER_AREA
    with open(path, "r+b") as f:
        f.write(disc)
    print("cache: Offset empties it; past the end of the disc: 'end of user area' (zeros to the block's end)")

    # random reads, with idle time in between (read-ahead) and long runs (the ring wraps)
    rnd = random.Random(5)
    n_reads = n_bytes = 0
    for i in range(1500):
        if rnd.random() < 0.3 and c.end:                     # near the cached data
            off = min(max(0, c.start + rnd.randrange(-0x20000, 0x120000)), size - 0x20) & ~3
        else:
            off = rnd.randrange(0, size - 0x10) & ~3
        n = rnd.choice((0x20, 0x40, 0x7FE0, 0x8000, 0x8020, 0x10000, 0x48000, 0x120000, rnd.randrange(1, 0x2000) * 0x20))
        n = min(n, (size - off) & ~0x1F) or 0x20
        got = read(off, n)
        assert emu.last_error == 0, (i, hex(off), hex(n), hex(emu.last_error))
        assert got == bytes(disc[off:off + n]), (i, hex(off), hex(n))
        n_reads += 1; n_bytes += n
        for _ in range(rnd.choice((0, 0, 1, 5, 40))):        # idle: read-ahead runs
            emu.poll_once()
        assert 0 <= c.end - c.start <= nt.CACHE_RING and c.rd < nt.CACHE_RING and c.wr < nt.CACHE_RING
    print("cache: %d random reads (%.0f MB) all match the disc; %.0f%% of the data came from the cache"
          % (n_reads, n_bytes / 1e6, 100.0 * emu.cache_hits / max(1, emu.cache_hits + emu.cache_fetched)))

    # the access log the GUI's monitor shows
    emu.access.clear()
    read(0x200000, 0x8000)
    fake.console_command(cmd(0xAB, 0x400000, 0)); run_until_idle(emu); fake.take(4)
    kinds = [(a[1], a[2], a[3]) for a in emu.access]
    assert kinds == [("read", 0x200000, 0x8000), ("seek", 0x400000, 0)], kinds
    os.unlink(path)
    print("read cache checks passed")



# --------------------------------------------------------------------------
# DVD streaming audio
# --------------------------------------------------------------------------
def ref_sample(nib, hdr, st):
    """The DTK sample formula as Dolphin writes it, kept separate from undev's version."""
    h1, h2 = st
    hist = {0: 0, 1: h1 * 0x3C, 2: h1 * 0x73 - h2 * 0x34, 3: h1 * 0x62 - h2 * 0x37}[(hdr >> 4) & 3]
    hist = min(max((hist + 0x20) >> 6, -0x200000), 0x1FFFFF)
    s16 = ((nib << 12) & 0xFFFF) - (0x10000 if nib & 8 else 0)
    cur = ((s16 >> (hdr & 0xF)) << 6) + hist
    st[:] = [cur, h1]
    return min(max(cur >> 6, -0x8000), 0x7FFF)


def ref_decode(data, L, R, nvals=0xE000):
    out = []
    for p in range(0, len(data), 32):
        f = data[p:p + 32]
        if len(f) < 4:
            break
        fr = []
        for b in f[4:]:
            fr += [ref_sample(b & 15, f[0], L), ref_sample(b >> 4, f[1], R)]
        out += fr + [0] * (56 - len(fr))
    out += [0] * (nvals - len(out))
    return struct.pack("<%dh" % nvals, *out)


def dtk_frames(n, seed):
    """n random DTK frames with valid (repeated) headers."""
    import random
    rnd = random.Random(seed)
    out = bytearray()
    for _ in range(n):
        hl, hr = rnd.randrange(0x40), rnd.randrange(0x40)
        out += bytes([hl, hr, hl, hr]) + bytes(rnd.randrange(256) for _ in range(28))
    return bytes(out)


def dtk_encode(samples, hist):
    """Smallest-error DTK frame for 28 samples of one channel: (header, nibbles)."""
    best = None
    for f in range(4):
        c1, c2 = nt.DTK_COEFS[f]
        for sh in range(13):
            h1, h2 = hist
            err, nibs = 0, []
            for x in samples:
                p = min(max((h1 * c1 + h2 * c2 + 32) >> 6, -0x200000), 0x1FFFFF)
                n = max(-8, min(7, round(((x << 6) - p) * (1 << sh) / 262144.0)))
                cur = (((n << 12) >> sh) << 6) + p
                h2, h1 = h1, cur
                err += (min(max(cur >> 6, -32768), 32767) - x) ** 2
                nibs.append(n & 15)
            if best is None or err < best[0]:
                best = (err, (f << 4) | sh, nibs, [h1, h2])
    hist[:] = best[3]
    return best[1], best[2]


def test_dtk_decoder():
    import math
    # random frames, two blocks in a row: the filter history carries over
    a, b = dtk_frames(1024, 1), dtk_frames(1024, 2)
    hist, L, R = [0, 0, 0, 0], [0, 0], [0, 0]
    assert nt.dtk_decode(hist, a) == ref_decode(a, L, R)
    assert nt.dtk_decode(hist, b) == ref_decode(b, L, R)
    assert hist == [L[0], L[1], R[0], R[1]]
    # a short read: the partial frame decodes, the rest is silence
    hist, L, R = [0, 0, 0, 0], [0, 0], [0, 0]
    pcm = nt.dtk_decode(hist, a[:110])
    assert pcm == ref_decode(a[:110], L, R) and len(pcm) == 0x1C000
    assert pcm[3 * 112 + 40:] == bytes(0x1C000 - 3 * 112 - 40), "past the data: silence"
    # ODEM's quirk: a frame with mismatched header copies silences the rest of the block
    bad = bytearray(a[:64 * 32])
    bad[10 * 32 + 2] ^= 1
    pcm = nt.dtk_decode([0, 0, 0, 0], bytes(bad))
    assert pcm[:10 * 112] == ref_decode(bytes(bad[:320]), [0, 0], [0, 0])[:10 * 112]
    assert pcm[10 * 112:] == bytes(0x1C000 - 10 * 112)
    # a real signal: a 440 Hz / 660 Hz tone at 48 kHz survives encode + decode
    n = 64 * 28
    left = [int(12000 * math.sin(2 * math.pi * 440 * i / 48000)) for i in range(n)]
    right = [int(9000 * math.sin(2 * math.pi * 660 * i / 48000)) for i in range(n)]
    hl_, hr_, stream = [0, 0], [0, 0], bytearray()
    for k in range(0, n, 28):
        fl, nl = dtk_encode(left[k:k + 28], hl_)
        fr, nr = dtk_encode(right[k:k + 28], hr_)
        stream += bytes([fl, fr, fl, fr]) + bytes(x | (y << 4) for x, y in zip(nl, nr))
    out = struct.unpack("<%dh" % (2 * n), nt.dtk_decode([0, 0, 0, 0], bytes(stream), 2 * n))
    for ch, want in ((0, left), (1, right)):
        got = out[ch::2]
        noise = sum((g - w) ** 2 for g, w in zip(got, want)) or 1
        snr = 10 * math.log10(sum(w * w for w in want) / noise)
        assert snr > 25, snr
    t = time.perf_counter()
    nt.dtk_decode([0, 0, 0, 0], a)
    print("DTK decoder: matches the reference, ODEM's quirks kept, tone SNR > 25 dB, %.0f ms per block"
          % ((time.perf_counter() - t) * 1000))


def gc_disc(size=0x100000, stream=None, at=0x40000, streaming=1):
    d = bytearray(size)
    d[0:6] = b"GZZE01"
    d[8], d[9] = streaming, 0                    # audio streaming on, default buffer size
    d[0x1C:0x20] = b"\xC2\x33\x9F\x3D"        # GameCube magic
    d[0x20:0x2D] = b"Stream sample"
    fst = 0x2000
    d[0x420:0x42C] = struct.pack(">III", 0x3000, fst, 24 + 11)
    d[fst:fst + 24] = struct.pack(">IIIIII", 0x01000000, 0, 2, 0, at, len(stream or b""))
    d[fst + 24:fst + 35] = b"stream.dtk\0"
    if stream:
        d[at:at + len(stream)] = stream
    return d


def test_streaming():
    audio = dtk_frames(4 * 1024, 7)                 # 4 blocks of audio at 0x40000
    disc = gc_disc(stream=audio)
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".gcm")
    tmp.write(disc)
    tmp.close()
    img = nt.open_image(tmp.name)
    assert img.header == 0, "a raw .gcm is served from byte 0"

    fake = FakeDIBridge()
    di = nt.DIBridge(fake)
    di.open()
    emu = nt.DriveEmulator(di, img, loaded=True, out=lambda *a: None)
    emu.ai.WRITE_GAP = emu.ai.CHECK_GAP = 0          # no 0.5 s gaps in the test
    emu.start()

    def send(c, n=4):
        fake.console_command(c); run_until_idle(emu)
        return fake.take(n) if n else None

    def e1(sub, off, length, extra=0):
        return bytes([0xE1, sub, extra, 0]) + struct.pack(">II", off >> 2, length)

    def e2(sub):
        return bytes([0xE2, sub, 0, 0]) + bytes(8)

    def e4(on, cfg):
        return bytes([0xE4, on, 0, cfg]) + bytes(8)

    def expect(blocks, hist):
        return b"".join(nt.dtk_decode(hist, audio[b * 0x8000:(b + 1) * 0x8000]) for b in blocks)

    fake.console_reset(); run_until_idle(emu)
    assert send(e4(1, 0x0A)) == b"" and emu.last_error == nt.E_INVALID_COMMAND, "E4 needs a disc ID read first"
    assert send(cmd(0xA8, 0, 0x20, 0x40), 32)[:6] == b"GZZE01"
    send(e2(0), 0)
    assert emu.last_error == nt.E_AUDIO_BUFFER_NOT_SET
    assert send(e4(1, 0x03)) == b"\x00\x00\x00\x01", "buffer size 3 is out of range"
    send(cmd(0xA8, 0, 0x20, 0x40), 32)
    assert send(e4(1, 0x0A)) == bytes(4) and emu.audio_cfg and emu.audio_lo == 10 and emu.audio_hi == 1
    send(e1(2, 0x40000, 0x20000), 0)
    assert emu.last_error == nt.E_INVALID_AUDIO_CMD
    send(e1(0, 0x40000, 0x20000, extra=1), 0)
    assert emu.last_error == nt.E_INVALID_FIELD
    send(e1(0, 0x100000, 0x8000), 0)
    assert emu.last_error == nt.E_LBA_OUT_OF_RANGE and not emu.playing

    # start: three blocks are decoded before the drive answers; two fit in the FIFO
    hist = [0, 0, 0, 0]
    fake.console_command(e1(0, 0x40000, 0x20000)); emu.poll_once()
    assert fake.take(4) == bytes(4) and emu.playing and emu.stream_blocks == 3
    assert fake.ai_sent == expect([0, 1], hist) and len(emu.ai.queue) == 1
    assert not fake.regs[nt.AI_FIFO_CTL] & 1, "audio FIFO enabled after priming"
    def once(c):                                     # one pass of the loop: no refill after it
        fake.console_command(c); emu.poll_once()
        return fake.take(4)
    assert once(e2(0)) == bytes([0, 0, 0, 1]), "playing"
    assert once(e2(1)) == struct.pack(">I", (0x40000 + 3 * 0x8000) >> 2), "current address"
    assert once(e2(2)) == struct.pack(">I", 0x40000 >> 2) and once(e2(3)) == struct.pack(">I", 0x20000)
    run_until_idle(emu)                              # tops the buffer up: 9 blocks by ODEM's count
    assert 0xFC000 < fake.ai_level + 0xE000 * len(emu.ai.queue) <= 0xFC000 + 0xE000
    # the console plays; the drive keeps the buffer topped up and loops the region
    for _ in range(12):
        fake.ai_play(0x1C000)
        for _ in range(3):
            emu.poll_once()
    assert emu.playing and emu.stream_blocks > 8
    played = len(fake.ai_sent) // 0x1C000
    order = [b % 4 for b in range(played)]
    assert fake.ai_sent == expect(order, [0, 0, 0, 0]), "PCM in disc order, looping"
    print("streaming: primed 3 blocks, refilled to %d, region looped, PCM matches the disc" % emu.stream_blocks)

    # "stop at the end": length 0 while playing -> answered without an error, ends after this pass
    assert send(e1(0, 0, 0)) == bytes(4)
    for _ in range(20):
        fake.ai_play(0x1C000)
        for _ in range(3):
            emu.poll_once()
        if not emu.playing:
            break
    assert not emu.playing and emu.stream_pos == 0x40000 + 0x20000 and send(e2(0))[3] == 0
    print("streaming: 'stop at end' finishes the current pass, then stops")

    # stop (E1 01): FIFO off and emptied
    send(e1(0, 0x40000, 0x20000)); assert emu.playing
    assert send(e1(1, 0, 0)) == bytes(4) and not emu.playing
    assert fake.regs[nt.AI_FIFO_CTL] & 1 and not emu.ai.queue and fake.ai_level == 0

    # a stream that runs off the end of the disc stops with 0x563 in the status
    send(e1(0, 0x100000 - 0x20000, 0x40000))          # 4 blocks left on the disc
    assert emu.last_error == 0 and not emu.playing and emu.stream_blocks
    assert send(e2(0)) == bytes([0x05, 0x63, 0, 0])
    # too close to the end to prime: E1 itself fails with "end of user area", as in ODEM
    send(e1(0, 0x100000 - 0x10000, 0x20000), 0)
    assert emu.last_error == nt.E_END_OF_USER_AREA and not emu.playing
    # retry errors stop it with 0x311; E1 clears the status again
    send(e1(0, 0x40000, 0x20000)); assert send(e2(0))[:2] == b"\0\0"
    emu.set_error_mode("retry")
    for _ in range(10):
        fake.ai_play(0x1C000); emu.poll_once()
    assert not emu.playing and send(e2(0))[:2] == b"\x03\x11"
    emu.set_error_mode(None)
    # pause holds the stream's reads
    send(e1(0, 0x40000, 0x20000)); n = emu.stream_blocks
    emu.set_paused(True)
    for _ in range(5):
        fake.ai_play(0x1C000); emu.poll_once()
    assert emu.stream_blocks == n
    emu.set_paused(False)
    emu.poll_once()
    assert emu.stream_blocks == n + 1
    # Offset (D9) and a DI reset both stop it
    fake.console_command(bytes([0xD9, 0, 0, 0]) + bytes(8)); run_until_idle(emu); fake.take(4)
    assert not emu.playing and not emu.ai.queue
    send(e1(0, 0x40000, 0x20000)); assert emu.playing
    fake.console_reset(); run_until_idle(emu)
    assert not emu.playing and not emu.audio_cfg and emu.audio_lo == 0
    # opening the cover stops it on the next refill
    send(cmd(0xA8, 0, 0x20, 0x40), 32); send(e4(1, 0x0A)); send(e1(0, 0x40000, 0x20000))
    emu.cover_time = 0.01
    emu.eject_load()
    for _ in range(5):
        fake.ai_play(0x1C000); emu.poll_once()
    assert not emu.playing and emu.stream_err == 0
    print("streaming: stop, end of disc (0x563), retry errors (0x311), pause, Offset, reset and eject")

    # the writer's pacing: one block per 0.5 s once the FIFO is full
    emu2 = nt.DriveEmulator(di, img, out=lambda *a: None)
    w = emu2.ai
    fake.ai_level, fake.ai_sent[:] = fake.AI_CAPACITY, b""
    w.enqueue(b"x" * 0x1C000); w.enqueue(b"y" * 0x1C000)
    assert len(w.queue) == 2 and not w.tick(100.0) and w.next == 100.01
    fake.ai_level = 0
    assert w.tick(100.01) and w.next == 100.51 and not w.tick(100.2) and w.tick(100.6)
    assert fake.ai_sent == b"x" * 0x1C000 + b"y" * 0x1C000
    os.unlink(tmp.name)
    print("streaming checks passed")


def test_gamecube_images():
    from undevlib import library
    from undevlib.discbuild import image_info
    d = tempfile.mkdtemp()
    disc = gc_disc(stream=dtk_frames(64, 3), streaming=1)
    paths = {"raw.gcm": bytes(disc), "master.gcm": bytes(0x8000) + bytes(disc), "game.iso": bytes(disc),
             "pc.iso": b"CD001" + bytes(0x9000), "noaudio.iso": bytes(gc_disc(streaming=0))}
    for n, data in paths.items():
        with open(os.path.join(d, n), "wb") as f:
            f.write(data)
    assert nt.open_image(os.path.join(d, "raw.gcm")).header == 0
    assert nt.open_image(os.path.join(d, "master.gcm")).header == 0x8000
    assert nt.open_image(os.path.join(d, "game.iso")).header == 0
    for n in ("raw.gcm", "master.gcm", "game.iso"):
        img = nt.open_image(os.path.join(d, n))
        assert img.read(0, 6)[0] == b"GZZE01", n
    found = sorted(os.path.basename(g["path"]) for g in library.scan(d)[0])
    assert found == ["game.iso", "master.gcm", "noaudio.iso", "raw.gcm"], found
    info = image_info(os.path.join(d, "master.gcm"))
    assert info["gamecube"] and not info["wii"] and info["type"] == "GameCube master (.gcm)"
    assert info["audio_streaming"] and info["stream_buffer"] == 10 and info["files"] == 1
    assert not info["hashing"] and not info["encryption"] and not info.get("retail")
    assert any("audio streaming" in n for n in info["notes"]) and any("0x8000" in n for n in info["notes"])
    info = image_info(os.path.join(d, "raw.gcm"))
    assert info["type"] == "GameCube disc (.gcm)" and any("Raw image" in n for n in info["notes"])
    info = image_info(os.path.join(d, "noaudio.iso"))
    assert not info["audio_streaming"] and not any("streaming" in n for n in info["notes"])
    import shutil
    shutil.rmtree(d)
    print("GameCube images: raw and mastered .gcm, .iso, library listing, disc info")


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
    # the disc map (monitor and Disc drive pages): files, system areas, spans across them
    from undevlib.discbuild import disc_map
    m = disc_map(img)
    assert m.part == PDATA and not m.hashed and m.files == 2, (m.part, m.files, m.note)
    assert m.lookup(0x10) == ("disc header", "system", 0x10)
    assert m.lookup(PDATA + 0x20) == ("boot.bin", "system", 0x20)
    assert m.lookup(PDATA + a_off + 5) == ("data/a.bin", "file", 5)
    assert m.spans(PDATA + a_off + len(a) - 4, 12) == [("data/a.bin", "file", len(a) - 4, 4)]
    from undevlib.discbuild import MapAxis
    ax = MapAxis.from_map(m, img.size)
    assert len(ax.segs) >= 2 and ax.segs[0][0] == 0, ax.segs     # system area, a break, the files
    f = ax.frac(PDATA + a_off)
    assert 0 < f < 1 and ax.offset(f) - (PDATA + a_off) < img.size // 1000
    assert isinstance(ax.offset((ax.segs[0][3] + ax.segs[1][2]) / 2), tuple), "a break is an empty stretch"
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

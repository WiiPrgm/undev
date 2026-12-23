#!/usr/bin/env python3
"""Checks undev's EXI TO USB debug-output patch and reader.

A fake EXI TO USB chip takes the program through undev's real upload code; a small
8051 interpreter then runs the uploaded UART interrupt code to "receive" console text,
while undev.UartReader polls the chip with vendor request 0x0B, as on hardware.
Needs Nintendo's driver files (for the original program); skips without them.
Run:  python3 test_exi_console.py [folder with NDEV-20100303]
"""
import os, random, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import undev


class Mini8051:
    """Just enough 8051 to run the FX2 program's UART0 interrupt body."""

    def __init__(self, ram):
        self.ram = ram                   # bytearray: code and XRAM (the FX2 shares them)
        self.iram = bytearray(256)
        self.sfr = {}
        self.bits = set()
        self.cy = 0

    def rd(self, d):
        return self.sfr.get(d, 0) if d >= 0x80 else self.iram[d]

    def wr(self, d, v):
        if d >= 0x80:
            self.sfr[d] = v & 0xFF
        else:
            self.iram[d] = v & 0xFF

    def run(self, pc):
        c, steps = self.ram, 0
        while True:
            steps += 1
            assert steps < 2000, "runaway"
            op = c[pc]
            a = self.sfr.get(0xE0, 0)
            rel = lambda b: b - 256 if b > 127 else b
            dptr = (self.sfr.get(0x83, 0) << 8) | self.sfr.get(0x82, 0)
            if op == 0x30:   pc = pc + 3 + rel(c[pc + 2]) if c[pc + 1] not in self.bits else pc + 3
            elif op == 0x85: self.wr(c[pc + 2], self.rd(c[pc + 1])); pc += 3
            elif op == 0x75: self.wr(c[pc + 1], c[pc + 2]); pc += 3
            elif op == 0x74: self.sfr[0xE0] = c[pc + 1]; pc += 2
            elif op == 0xE5: self.sfr[0xE0] = self.rd(c[pc + 1]); pc += 2
            elif op == 0xF5: self.wr(c[pc + 1], a); pc += 2
            elif op == 0xF0: self.ram[dptr] = a; pc += 1
            elif op == 0x05: self.wr(c[pc + 1], self.rd(c[pc + 1]) + 1); pc += 2
            elif op == 0x90: self.sfr[0x83], self.sfr[0x82] = c[pc + 1], c[pc + 2]; pc += 3
            elif op == 0x80: pc = pc + 2 + rel(c[pc + 1])
            elif op == 0x00: pc += 1
            elif op == 0xC2: self.bits.discard(c[pc + 1]); pc += 2
            elif op == 0xD2: self.bits.add(c[pc + 1]); pc += 2
            elif op in (0x24, 0x25, 0x34):
                v = c[pc + 1] if op != 0x25 else self.rd(c[pc + 1])
                s = a + v + (self.cy if op == 0x34 else 0)
                self.cy, self.sfr[0xE0] = int(s > 255), s & 0xFF; pc += 2
            elif op == 0xE4: self.sfr[0xE0] = 0; pc += 1
            elif op == 0x40: pc = pc + 2 + rel(c[pc + 1]) if self.cy else pc + 2
            elif op == 0xB4: pc = pc + 3 + rel(c[pc + 2]) if a != c[pc + 1] else pc + 3
            elif op == 0x22: return
            else:
                raise AssertionError("opcode %02X at %04X not emulated" % (op, pc))

    def receive(self, byte):
        """The UART got a byte: RI set, SBUF0 loaded, interrupt body runs."""
        self.sfr[0x99] = byte
        self.bits.add(0x98)
        self.run(0x0D29)
        assert 0x98 not in self.bits


class FakeExiToUsb:
    idProduct, bus, address = undev.PID_EXI, 1, 9

    def __init__(self):
        self.bcdDevice = 0x0100
        self.ram = bytearray(0x10000)
        self.held = True
        self.running = False

    def ctrl_transfer(self, rt, req, val, idx, data, timeout=None):
        if req == undev.REQ_FX2_ANCHOR:
            if rt == 0x40:
                if val == undev.FX2_CPUCS:
                    self.held = bool(data[0])
                    if not self.held:     # the patched program connects; Nintendo's doesn't
                        self.running = self.ram[0x0150] == 0xD3
                else:
                    self.ram[val:val + len(data)] = bytes(data)
                return len(data)
            return bytes(self.ram[val:val + data])
        if req == undev.REQ_SYSVER and self.running:
            return b"\x22\x00\x00\x00"
        if req == undev.REQ_MEM_READ and self.running:
            assert data <= 64, "EP0 holds 64 bytes"
            return bytes(self.ram[idx:idx + data])
        raise IOError("stall")

    def set_configuration(self):
        pass


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    print("  ok  " + what)


def main():
    folder = sys.argv[1] if len(sys.argv) > 1 else None
    fw = undev.FirmwareStore([folder] if folder else undev.search_dirs())
    try:
        original = fw.get("exi_fx2_type1")
    except RuntimeError:
        print("skipped: Nintendo's NDEV driver files aren't here (pass the folder that holds NDEV-20100303)")
        return
    patched = undev.patch_exi_to_usb(original)
    check(patched is not None and len(patched) == len(original), "the known EXI TO USB program gets patched")
    check(sum(a != b for a, b in zip(original, patched)) <= 3 + 32, "only the two patch sites change")
    check(undev.patch_exi_to_usb(original[:-1] + b"\x00") is None, "an unknown program is left alone")

    chip = FakeExiToUsb()
    dev = undev.FX2Device(chip)
    dev.load_fx2_firmware(original)
    check(not chip.running, "Nintendo's program stays disconnected (waits for port A bit 5)")
    unp = Mini8051(chip.ram)
    for b in b"Revolution OS\r" * 12:
        unp.receive(b)
    check(bytes(chip.ram[0xE000:0xE080]) == (b"Revolution OS\r" * 12)[:128] and unp.iram[0x2D] == 128,
          "and its UART keeps only the first 128 bytes, at 0xE000")

    chip = FakeExiToUsb()
    chip.ram[undev.UART_INDEX] = 0x5A                       # stale RAM from before
    undev.FX2Device(chip).load_fx2_firmware(patched, [(undev.UART_INDEX, b"\x00")])
    check(chip.running, "the patched program connects to USB")
    check(chip.ram[undev.UART_INDEX] == 0, "the ring's write index starts at 0")
    cpu = Mini8051(chip.ram)
    reader = undev.UartReader(chip)
    text = ("".join("Revolution OS line %d: arena 0x%08X\r" % (i, 0x80400000 + i * 0x40)
                    for i in range(120))).encode()
    rnd = random.Random(5)
    got, i = bytearray(), 0
    while i < len(text):
        burst = rnd.randrange(1, 250)                      # less than a ring's worth between polls
        for b in text[i:i + burst]:
            cpu.receive(b)
        i += burst
        got += reader.poll()
    got += reader.poll()
    check(bytes(got) == text, "the reader gets all %d bytes, in order, across %d ring wraps" % (len(text), len(text) // 256))
    out = undev.ConsoleText().feed(bytes(got))
    check(out.splitlines()[3] == "Revolution OS line 3: arena 0x804000C0", "'\\r' line ends become text lines")
    print("all EXI TO USB console checks passed")


if __name__ == "__main__":
    main()

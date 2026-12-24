"""What the window does with the NDEV. Everything here runs in a background thread."""
import os
import undev

KINDS = ("DI TO USB", "Mr. EXI", "EXI TO USB")


def present():
    """(count found by undev, count Windows shows without a driver)."""
    n = len(undev.find_devices())
    hidden = 0
    if os.name == "nt" and n < 2:
        try:
            hidden = len(undev._win_driverless())
        except Exception:
            pass
    return n, hidden


def read_status(skip_di=False, skip_exi1=False):
    """{kind: {...}} for each NDEV USB chip undev can open. skip_*: chips another thread
    has open (serving, debug output); Windows allows one handle per device."""
    out = {}
    for d in undev.find_devices():
        dev = undev.FX2Device(d)
        kind = undev._kind(dev)
        if skip_exi1 and kind == "EXI TO USB":
            continue
        rec = {"kind": kind, "where": "bus %s addr %s" % (d.bus, d.address), "bcd": dev.bcd,
               "running": dev.firmware_running}
        if rec["running"] and not (skip_di and dev.pid == undev.PID_DI):
            b = (undev.DIBridge if dev.pid == undev.PID_DI else undev.ExiBridge)(d)
            try:
                undev.FX2Device.open(b)
                sn = b.serial_number()
                rec["serial"] = "%08X" % sn if sn is not None else None
                if kind != "EXI TO USB":
                    rec["fpga"] = bool(b.fpga_configured())
                    if rec["fpga"]:
                        reg = undev.DI_FPGA_VER if dev.pid == undev.PID_DI else undev.EXI_FPGA_VER
                        rec["fpga_ver"] = b.reg_read1(reg)
            except Exception as e:
                rec["error"] = str(e)
            finally:
                try:
                    b.close()
                except Exception:
                    pass
        out[kind] = rec
    return out


def ready(status):
    """The NDEV boots when DI TO USB and Mr. EXI run their programs with their FPGAs loaded."""
    return all(status.get(k, {}).get("running") and status.get(k, {}).get("fpga") for k in KINDS[:2])


def boot(fw, log, force_fpga=False, exi_patch=True):
    return undev.bring_up(fw, settle=20.0, force_fpga=force_fpga, log=log, exi_patch=exi_patch)


def reset_console(log, console=False):
    """ODEM's Reset (hardware reset), or with console=True its Console reset."""
    exi = undev.pick(undev.PID_EXI, exi_type=2)
    if exi is None:
        raise RuntimeError("Mr. EXI isn't running its program: boot the NDEV first")
    exi.open()
    try:
        if console:
            exi.console_reset()
        else:
            exi.reset_cpu()
    finally:
        exi.close()
    log("[reset] console reset" if console else "[reset] console reset pulsed")


def serve(job, path, reset_after, verbose, real_speed=False):
    """Emulate the disc drive until job.emu.running is cleared."""
    img = undev.open_image(path)
    for line in img.describe():
        job.log(line)
    di = undev.pick(undev.PID_DI)
    if di is None:
        raise RuntimeError("DI TO USB isn't running its program: boot the NDEV first")
    di.open()
    try:
        emu = undev.DriveEmulator(di, img, loaded=True, verbose=verbose, out=job.log)
        emu.disc_name = os.path.basename(path)
        emu.real_speed = real_speed
        job.emu = emu
        emu.start()
        if job.cancel:
            return "stopped"
        if reset_after:
            try:
                reset_console(job.log)
            except Exception as e:
                job.log("[reset] couldn't reset the console: %s (press RESET on the NDEV)" % e)
        emu.run()
    except Exception as e:
        if e.__class__.__name__ in ("USBError", "USBTimeoutError"):
            raise RuntimeError("the NDEV stopped answering (powered off or a cable unplugged): %s" % e)
        raise
    finally:
        try:
            di.close()
        except Exception:
            pass
    return "stopped"

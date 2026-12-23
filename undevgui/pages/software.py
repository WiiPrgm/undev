from PySide6.QtWidgets import QGridLayout, QHBoxLayout
from .base import Page
from ..widgets import Card, StatTile, button, muted, section, table, fill, kv_grid, human
from ..jobs import background


class SoftwarePage(Page):
    title = "NDEV software"
    scrollable = True

    def __init__(self, win):
        super().__init__(win)
        self.header.addWidget(button("Rescan", fn=self.rescan, tip="Read the NDEV folder, installer and SDK again"))
        self.lay.addWidget(muted("Everything undev reads from Nintendo's NDEV folder, the installer inside it, the "
                                 "Revolution SDK and (on Windows) an installed copy of the NDEV software. "
                                 "Read-only: undev never changes these files or settings."))
        g = QGridLayout(); g.setSpacing(12)
        self.t_pkg, self.t_drv = StatTile("NDEV package"), StatTile("Drivers")
        self.t_odem, self.t_sdk = StatTile("NDEV software (ODEM)"), StatTile("Revolution SDK")
        for i, t in enumerate((self.t_pkg, self.t_drv, self.t_odem, self.t_sdk)):
            g.addWidget(t, 0, i)
        self.lay.addLayout(g)

        row = QHBoxLayout(); row.setSpacing(16)
        pc = Card(pad=18); pc.lay.addWidget(section("Package"))
        self.pkg_w, self.set_pkg = kv_grid(); pc.lay.addWidget(self.pkg_w)
        pc.lay.addWidget(section("Change log"))
        self.changes = table(["Date", "Part", "Change"], stretch=2, mono=False, wrap=True); self.changes.setMinimumHeight(150)
        pc.lay.addWidget(self.changes)
        row.addWidget(pc, 1)
        fc = Card(pad=18); fc.lay.addWidget(section("Firmware undev loads"))
        self.fwt = table(["Image", "Status", "From"], stretch=2, mono=False); self.fwt.setMinimumHeight(190)
        fc.lay.addWidget(self.fwt)
        fc.lay.addWidget(muted("Read straight out of Nintendo's driver files and checked against known checksums; "
                               "undev doesn't ship any of it. Settings → DI FPGA picks the 2009 or 2007 bitstream."))
        row.addWidget(fc, 1)
        self.lay.addLayout(row)

        dc = Card(pad=18); dc.lay.addWidget(section("Drivers"))
        self.drv = table(["File", "Version", "Description", "Folder"], stretch=2, mono=False); self.drv.setMinimumHeight(170)
        dc.lay.addWidget(self.drv)
        dc.lay.addWidget(muted("undev doesn't use these drivers (it uses Windows' built-in WinUSB, or libusb on Linux); "
                               "they're listed for reference and as the source of the firmware."))
        self.lay.addWidget(dc)

        tc = Card(pad=18); tc.lay.addWidget(section("NDEV software tools (inside the installer)"))
        self.tools = table(["File", "Version", "Description", "Size"], stretch=2, mono=False); self.tools.setMinimumHeight(260)
        tc.lay.addWidget(self.tools)
        self.lay.addWidget(tc)

        row2 = QHBoxLayout(); row2.setSpacing(16)
        sc = Card(pad=18); sc.lay.addWidget(section("Default disc settings (NdevRun.ddf)"))
        self.ddf_w, self.set_ddf = kv_grid(); sc.lay.addWidget(self.ddf_w)
        sc.lay.addWidget(muted("The Build tab starts from these values."))
        sc.lay.addStretch(1)
        row2.addWidget(sc, 1)
        kc = Card(pad=18); kc.lay.addWidget(section("Revolution SDK"))
        self.sdk_w, self.set_sdk = kv_grid(); kc.lay.addWidget(self.sdk_w)
        kc.lay.addStretch(1)
        row2.addWidget(kc, 1)
        self.lay.addLayout(row2)

        ic = Card(pad=18); ic.lay.addWidget(section("Installed NDEV software on this PC"))
        self.inst_w, self.set_inst = kv_grid(); ic.lay.addWidget(self.inst_w)
        self.lay.addWidget(ic)
        self.refresh()

    def rescan(self):
        self.win.state.fw = self.win.make_firmware_store()
        background(self.win, lambda job: self.win._scan(), on_done=self.win._scanned)

    def refresh(self):
        info = self.state.info
        if not info:
            self.t_pkg.set("Reading…", "", "muted")
            return
        pk = info["packages"][0] if info["packages"] else None
        if pk:
            self.t_pkg.set(pk["name"].replace("NDEV-", ""), pk.get("date") or "", "ok")
            self.set_pkg([("Folder", pk["path"]), ("Released", pk.get("date")),
                          ("Previous release", pk.get("previous_release")),
                          ("Manuals", ", ".join(pk["manuals"]) or "–"),
                          ("Other packages", ", ".join(p["name"] for p in info["packages"][1:]) or "–")])
            fill(self.changes, [(d, kind, "; ".join(t)) for d, kind, t in pk.get("changelog", [])[:12]])
            rows = []
            for d in pk["drivers"]:
                for i in d["infs"]:
                    rows.append((i["file"], (i["driver_ver"] or "").split(",")[-1], "INF, dated %s" % (i["driver_ver"] or "?").split(",")[0], d["name"]))
                for f in d["files"]:
                    rows.append((f["file"], f["version"], f["description"], d["name"]))
            fill(self.drv, rows)
            vers = sorted({f["version"] for d in pk["drivers"] for f in d["files"] if f["version"]})
            self.t_drv.set(vers[-1] if vers else "–", "%d driver folders" % len(pk["drivers"]), "ok" if vers else "muted")
            tools = [t for i in pk["installers"] for t in i["tools"]]
            fill(self.tools, [(t["file"], t.get("version") or "", t.get("description") or "", human(t["size"]))
                              for t in tools if not t["file"].lower().endswith((".a",))])
            odem = next((t for t in tools if t["file"].lower() == "odem.exe"), None)
            self.t_odem.set(odem.get("version") if odem else "–",
                            "ODEM.exe in %s" % pk["installers"][0]["name"] if odem else "installer not found",
                            "ok" if odem else "muted")
        else:
            self.t_pkg.set("Not found", "Put NDEV-20100303 next to undev.py", "bad")
            self.set_pkg([("Looked in", ", ".join(self.win.search_dirs()))])
        def short(p):
            parts = p.replace("\\", "/").split("/")
            return "\\".join(parts[-2:]) if p else ""
        fill(self.fwt, [(label, status.split(" (")[0], short(src)) for label, _n, status, src in info["firmware"]],
             ["ok" if "OK" in s else "bad" for _l, _n, s, _src in info["firmware"]], tone_cols=(1,))
        from undevlib.ndevinfo import default_ddf
        d = default_ddf(info)
        if d:
            self.set_ddf([("[DiskID]", "%s%s · %r · disc %d · version %d" % (d["game_name"], d["company"], d["title"],
                                                                             d["disc_number"], d["game_version"])),
                          ("[BB2]", "FSTEndAddress %#x · FSTuserEnd %#x · FSTMaxLength %#x" % (
                              d["fst_end_address"], d["user_end"], d["fst_max_length"])),
                          ("[LbaAlign]", ", ".join("%s → %#x" % (p, a) for _pr, p, a in d["lba_align"])),
                          ("[Layout]", ", ".join("%s → %s" % (p, "outer edge" if v > 0 else "inner edge") for _pr, p, v in d["layout"])),
                          ("[Input] DvdRoot", d["dvdroot"])])
        if info["sdks"]:
            s = info["sdks"][0]; r = s.get("rvl_bin", {})
            self.t_sdk.set(s.get("version", "found").split(" ")[0], s["name"], "ok")
            self.set_sdk([("Folder", s["path"]), ("Version", s.get("version")),
                          ("apploader.img", s.get("apploader", {}).get("date")),
                          ("rvl.bin", "%s · IOS %s · title %s" % (r.get("signed"), r.get("ios"), r.get("title_id")) if r else "–"),
                          ("rvl.bin ticket", r.get("ticket_issuer")),
                          ("Tools", ", ".join("%s %s" % (t, v or "") for t, v in s.get("tools", [])))])
        else:
            self.t_sdk.set("Not found", "optional: for building discs", "muted")
            self.set_sdk([("Looked in", "REVOLUTION_SDK_ROOT and folders next to undev.py"),
                          ("Needed for", "the system area (rvl.bin) when building from a folder that doesn't have one")])
        inst = info["installed"]
        rows = [("Environment", ", ".join("%s=%s" % kv for kv in inst.get("env", {}).items()) or "NDEV and REVOLUTION_SDK_ROOT aren't set")]
        for key, label in (("ndenv_HKCU", "SetNdEnv (HKCU)"), ("ndenv_HKLM", "SetNdEnv (HKLM)"),
                           ("odem_HKCU", "ODEM settings (HKCU)"), ("odem_HKLM", "ODEM settings (HKLM)")):
            if inst.get(key) is not None:
                rows.append((label, "; ".join("%s = %s" % (n, v) for n, v in inst[key]) or "(empty)"))
        if inst.get("tools"):
            rows.append(("Installed tools", ", ".join("%s %s" % (t, v or "") for t, v in inst["tools"])))
        if len(rows) == 1 and not inst.get("env"):
            rows.append(("Status", "Not installed. undev doesn't need it."))
        self.set_inst(rows)

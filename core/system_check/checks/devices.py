"""Devices: IVR app, ShuttleXpress, displays (external screen cable),
application windows on their i3 workspaces, USB stability."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from core.system_check.framework import check, fail, info, ok, skip, warn
from core.system_check.util import pids_of, run

CAT = "Devices"


@check("dev.ivr_app", CAT, "IVR application")
async def ivr_app(ctx):
    s = ctx.settings("ivr")
    if s is None:
        return skip("IVR settings unavailable")
    if ctx.uses("IVRPlugin") is False:
        return skip("IVR is not part of this setup")
    app = Path(s.app_path)
    out = []
    if not app.exists():
        out.append(fail(f"IVR app not found at {app}",
                        "The 'Instant Video Replay' plugin can't start it.",
                        "Clone TrueVAR-IVR there, or fix 'app_path' in the Instant Video Replay settings."))
    else:
        # The plugin starts it as `python <app_path>` with the core's PATH: the
        # wrong interpreter (system python instead of the venv) exits at once,
        # silently (its output goes to /dev/null).
        import shutil
        py = shutil.which("python")
        reqs = app.parent / "requirements.txt"
        mods = {"pyqt5": "PyQt5", "qasync": "qasync", "pygobject": "gi", "websockets": "websockets"}
        wanted = [mods.get(line.strip().split("=")[0].split(">")[0].lower(), None)
                  for line in (reqs.read_text().splitlines() if reqs.exists() else [])]
        wanted = [m for m in wanted if m] or ["PyQt5", "qasync", "gi", "websockets"]
        if py is None:
            out.append(fail("No 'python' command on the PATH — the IVR app can't start", "",
                            "Start the core with its venv activated (scripts/autostart_main.sh)."))
        else:
            rc, o, e = await run([py, "-c", f"import {', '.join(wanted)}"], timeout=15)
            if rc != 0:
                missing = (e.strip().splitlines() or ["?"])[-1]
                out.append(fail(f"The IVR app CRASHES AT START: {missing}",
                                f"It is started with {py}, which can't import what the IVR needs.",
                                "Start the core from its virtualenv (scripts/autostart_main.sh activates .venv), "
                                f"or install the IVR requirements for {py}: {py} -m pip install -r {reqs}"))
    rc, o, _ = await run(["ss", "-ltnH", f"sport = :{s.ws_port}"], timeout=2)
    listening = bool(o.strip())
    ivr = ctx.plugin("IVRPlugin")
    if ivr is not None and listening and getattr(ivr, "_connected", False):
        out.append(ok(f"IVR app running and connected (ws {s.ws_port})"))
    elif ivr is not None and not listening:
        out.append(fail(f"IVR app is not listening on port {s.ws_port} (not running / crashed)", "",
                        "Restart the 'Instant Video Replay' plugin."))
    elif ivr is None and not ctx.booted:
        out.append(info("IVR app starts with the tournament"))
    return out


@check("dev.shuttle", CAT, "ShuttleXpress")
async def shuttle(ctx):
    if ctx.uses("ShuttleXpressPlugin") is False:
        return skip("ShuttleXpress is not part of this setup")
    s = ctx.settings("shuttle")
    if s is None:
        return skip("Shuttle settings unavailable")
    out = []
    if not Path(s.device_path).exists():
        out.append(warn("ShuttleXpress is NOT plugged in", s.device_path,
                        "Plug it in (preferably directly into the PC or a powered hub)."))
    binary = Path(s.shuttle_go_path)
    if not binary.exists() or not os.access(binary, os.X_OK):
        out.append(fail(f"shuttle-go program missing / not executable: {binary}", "",
                        "Build it (deploy/README.md) or fix 'shuttle_go_path' in the Shuttle Xpress settings."))
    pids = pids_of("shuttle-go")
    if len(pids) > 1:
        out.append(fail(f"{len(pids)} shuttle-go processes running — causes STUCK SHIFT",
                        f"pids {', '.join(map(str, pids))}",
                        "Restart the Shuttle Xpress plugin (it stops foreign instances); run deploy/apply_fixes.sh."))
    elif not pids and ctx.plugin("ShuttleXpressPlugin") and Path(s.device_path).exists():
        out.append(warn("shuttle-go is not running although the ShuttleXpress is plugged in", "",
                        "Restart the Shuttle Xpress plugin."))
    if Path("/etc/udev/rules.d/99-shuttle-go.rules").exists() or \
            (Path.home() / ".config/systemd/user/shuttle-go.service").exists():
        out.append(warn("Old shuttle-go autostart (udev rule / user unit) still installed — starts a 2nd copy",
                        "", "Run deploy/apply_fixes.sh."))
    if not (Path.home() / ".shuttle-go.json").exists():
        out.append(warn("~/.shuttle-go.json missing — the shuttle sends nothing", "",
                        "cp deploy/shuttle-go/shuttle-go.json ~/.shuttle-go.json"))
    return out or ok("ShuttleXpress plugged in, one shuttle-go running")


async def _xrandr() -> dict[str, dict] | None:
    rc, out, _ = await run(["xrandr", "--query"], timeout=4)
    if rc != 0:
        return None
    res = {}
    for line in out.splitlines():
        m = re.match(r"^(\S+) (connected|disconnected)( primary)?\s*(\d+x\d+\+\d+\+\d+)?", line)
        if m:
            res[m.group(1)] = {"connected": m.group(2) == "connected", "active": bool(m.group(4)),
                               "geometry": m.group(4)}
    return res


@check("dev.displays", CAT, "Displays (external screen)")
async def displays(ctx):
    if not os.environ.get("DISPLAY"):
        return warn("No X display (DISPLAY not set) — windows can't be placed", "",
                    "Start the core from the desktop session (autostart), not over SSH.")
    outs = await _xrandr()
    if outs is None:
        return warn("xrandr failed — can't read displays")
    listing = ", ".join(f"{n}{'' if v['connected'] else ' (no cable)'}" for n, v in outs.items())
    uses_screen = ctx.uses("TkStrikeExternalScreenPlugin")
    s = ctx.settings("ext_screen")
    res = []
    if s is not None and uses_screen is not False:
        for role, name in (("main", s.main_display), ("external", s.external_display)):
            if name not in outs:
                res.append((fail if uses_screen else warn)(
                           f"{role.capitalize()} display '{name}' does not exist on this machine", listing,
                                f"Set {role}_display in 'TkStrike External Screen' settings to one of the outputs."))
            elif not outs[name]["connected"]:
                lvl = fail if role == "main" else warn
                res.append(lvl(f"{role.capitalize()} display {name}: NO CABLE / monitor off", listing,
                               f"Connect the {'arena screen (HDMI)' if role == 'external' else 'operator monitor'} "
                               f"to {name} and switch it on."))
    return res or ok(f"Displays: {listing}")


@check("dev.windows", CAT, "Application windows (i3 workspaces)")
async def windows(ctx):
    if not ctx.booted:
        return skip("Windows: core not booted")
    rc, out, _ = await run(["i3-msg", "-t", "get_tree"], timeout=3)
    if rc != 0:
        return skip("i3 not available")
    tree = json.loads(out)
    found: dict[str, list[str]] = {}

    def walk(node, ws=None):
        if node.get("type") == "workspace":
            ws = node.get("name")
        props = node.get("window_properties") or {}
        cls = (props.get("class") or "").lower()
        if cls:
            found.setdefault(cls, []).append(ws)
        for c in node.get("nodes", []) + node.get("floating_nodes", []):
            walk(c, ws)
    walk(tree)
    res = []
    ivr_s = ctx.settings("ivr")
    if ctx.plugin("IVRPlugin") and ivr_s:
        ws = found.get(ivr_s.window_class.lower())
        if not ws:
            res.append(fail("IVR window not found", "The IVR app is not running or has no window.",
                            "Restart the 'Instant Video Replay' plugin."))
        elif str(ivr_s.workspace) not in ws:
            res.append(warn(f"IVR window is on workspace {', '.join(map(str, ws))}, expected {ivr_s.workspace}"))
    ext = ctx.livestream_extension()
    if ext is not None:
        ws = found.get("obs")
        if not ws:
            res.append(fail("OBS window not found", "", "Restart the livestream extension plugin."))
        elif str(ext.i3_workspace) not in ws:
            res.append(info(f"OBS window is on workspace {', '.join(map(str, ws))}, expected {ext.i3_workspace}"))
    return res or ok("Application windows on their workspaces")


USB_PATTERNS = [
    (r"usb [\d-]+(?:\.[\d.]+)?: USB disconnect", "disconnects"),
    (r"usb [\d-]+(?:\.[\d.]+)?: reset ", "resets"),
    (r"over-current", "over-current (USB device draws too much power)"),
    (r"[Nn]ot enough bandwidth", "USB bandwidth exhausted (too many video devices on one bus)"),
    (r"uvcvideo.*(?:Failed|failed|error)", "capture card / camera driver errors"),
    (r"device descriptor read/\d+, error", "devices failing to enumerate (bad cable / hub)"),
]


@check("dev.usb", CAT, "USB stability (kernel log)")
async def usb(ctx):
    rc, out, err = await run(["journalctl", "-k", "-b", "--no-pager", "-o", "short-monotonic", "--since", "-2h"],
                             timeout=6)
    if rc != 0:
        rc, out, err = await run(["dmesg"], timeout=4)
    if rc != 0:
        return skip("Kernel log not readable", (err or "").strip()[:200])
    counts = {}
    last = {}
    for line in out.splitlines():
        # a descriptor-read retry while hubs power up at boot is normal (the device
        # enumerates on the next try); only later ones point at a cable / hub
        up = re.match(r"\[\s*(\d+)\.\d+\]", line)
        boot = up is not None and int(up.group(1)) < 60
        for rx, label in USB_PATTERNS:
            if boot and "enumerate" in label:
                continue
            if re.search(rx, line):
                counts[label] = counts.get(label, 0) + 1
                last[label] = line.strip()[-200:]
    res = []
    for label, n in counts.items():
        serious = label not in ("disconnects", "resets") or n >= 5
        if not serious:
            continue
        res.append((fail if "bandwidth" in label or "over-current" in label else warn)(
            f"USB: {n}× {label} in the last 2 h", f"last: {last[label]}",
            "Plug the keyboard, capture card and ShuttleXpress directly into the PC (not a passive hub); "
            "use a powered hub; video capture devices on different USB controllers (front/back ports)."))
    return res or ok("No USB problems in the kernel log (last 2 h)",
                     ", ".join(f"{n}× {l}" for l, n in counts.items()))

"""System: disk space (IVR records, /tmp shm, OBS recordings), memory, CPU
load / temperature, sleep & screen blanking, clock sync, GPU video drivers,
software versions."""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from core.system_check.framework import REPO_ROOT, check, fail, info, ok, skip, warn
from core.system_check.util import gb, nvidia_present, read, run

CAT = "System"


@check("sys.disk", CAT, "Disk space")
async def disk(ctx):
    places = {"TrueVAR core": REPO_ROOT, "/tmp (camera shm sockets)": Path("/tmp")}
    ivr = ctx.settings("ivr")
    if ivr is not None:
        places["IVR recordings"] = Path(ivr.app_path).parent / "records"
    seen, out = {}, []
    for label, path in places.items():
        p = path if path.exists() else path.parent
        try:
            st = os.statvfs(p)
        except OSError:
            continue
        dev = st.f_fsid
        free, total = st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
        if dev in seen:
            seen[dev].append(label)
            continue
        seen[dev] = [label]
        if free < 5e9:
            out.append((label, fail, free, total))
        elif free < 15e9 or free / max(total, 1) < 0.05:
            out.append((label, warn, free, total))
        else:
            out.append((label, ok, free, total))
    res = []
    for label, lvl, free, total in out:
        names = " + ".join(next(v for v in seen.values() if label in v))
        if lvl is ok:
            res.append(ok(f"{names}: {gb(free)} free of {gb(total)}"))
        else:
            res.append(lvl(f"{names}: only {gb(free)} free", f"of {gb(total)}",
                           "Free space: old IVR records (TrueVAR-IVR/records), data/highlights, OBS recordings "
                           "in the home folder, `sudo pacman -Sc`."))
    if ivr is not None:
        rec = Path(ivr.app_path).parent / "records"
        if rec.exists():
            size = sum(f.stat().st_size for f in rec.rglob("*") if f.is_file())
            res.append(info(f"IVR records folder holds {gb(size)}", str(rec)))
    return res


@check("sys.memory", CAT, "Memory")
async def memory(ctx):
    import psutil
    vm, sw = psutil.virtual_memory(), psutil.swap_memory()
    detail = f"{gb(vm.available)} available of {gb(vm.total)}, swap used {gb(sw.used)}"
    if vm.available < 1e9:
        return fail("Almost OUT OF MEMORY", detail, "Close other programs (browser tabs!) or reboot.")
    if vm.available < 2e9 or (sw.total and sw.percent > 60):
        return warn("Memory is getting low", detail, "Close programs that aren't needed.")
    return ok("Memory OK", detail)


@check("sys.cpu", CAT, "CPU load and temperature")
async def cpu(ctx):
    import asyncio
    import psutil
    def read_temps() -> dict:
        temps = {}
        try:
            for name, entries in (psutil.sensors_temperatures() or {}).items():
                for e in entries:
                    if e.current and e.current < 150:
                        temps[f"{name}/{e.label or 'temp'}"] = e.current
        except Exception:
            pass
        return temps

    async def sample_temps(n=15, every=0.2) -> list[dict]:
        # laptop sensors jump 60 <-> 92 C from one second to the next (turbo bursts):
        # one reading (or one core) says nothing: judge the package sensor's 3 s average
        out = []
        for _ in range(n):
            out.append(await asyncio.to_thread(read_temps))
            await asyncio.sleep(every)
        return out

    load, samples = await asyncio.gather(asyncio.to_thread(psutil.cpu_percent, 1.0), sample_temps())
    per_core = os.getloadavg()[0] / max(os.cpu_count() or 1, 1)
    out = []
    keys = set().union(*samples) if samples else set()
    temps = {k: sum(s[k] for s in samples if k in s) / sum(1 for s in samples if k in s) for k in keys}
    pkg = next((k for k in temps if k.startswith(("coretemp/Package", "k10temp/Tctl", "k10temp/Tdie",
                                                   "zenpower/Tdie"))), None)
    hottest = (pkg, temps[pkg]) if pkg else (max(temps.items(), key=lambda kv: kv[1]) if temps else None)
    detail = f"CPU {load:.0f} % now, 1-min load {per_core:.2f} per core" + \
             (f", {hottest[0]} {hottest[1]:.0f} °C (3 s average)" if hottest else "")
    if hottest and hottest[1] >= 95:
        out.append(fail(f"CPU OVERHEATING ({hottest[1]:.0f} °C) — it throttles: dropped frames",
                        detail, "Clean the fans / give the case air; don't put it in a closed box."))
    elif hottest and hottest[1] >= 85:
        out.append(warn(f"CPU hot ({hottest[1]:.0f} °C)", detail, "Improve airflow."))
    if load > 90 or per_core > 1.5:
        _, top, _ = await run(["ps", "-eo", "comm,%cpu", "--sort=-%cpu", "--no-headers"], timeout=3)
        top = ", ".join(" ".join(l.split()) + " %" for l in top.splitlines()[:4])
        out.append(warn(f"CPU overloaded ({load:.0f} %)", detail + "\nTop: " + top,
                        "Close other programs; check the AI cameraman / highlights slow-motion settings."))
    return out or ok("CPU load and temperature OK", detail)


@check("sys.power", CAT, "Sleep and screen blanking")
async def power(ctx):
    out = []
    for t in ("sleep", "suspend", "hibernate", "hybrid-sleep"):
        rc, o, _ = await run(["systemctl", "is-enabled", f"{t}.target"], timeout=3)
        if rc != 127 and o.strip() != "masked":
            out.append(t)
    res = []
    if out:
        res.append(warn(f"System sleep is not disabled ({', '.join(out)}.target not masked)",
                        "The unit may go to sleep in a break.", "Run deploy/apply_fixes.sh (as truevar)."))
    if os.environ.get("DISPLAY"):
        rc, o, _ = await run(["xset", "q"], timeout=3)
        if rc == 0:
            if "DPMS is Enabled" in o:
                res.append(warn("Screen power saving (DPMS) is enabled — monitors switch off",
                                "", "xset -dpms   (permanent: deploy/apply_fixes.sh)"))
            m = re.search(r"timeout:\s+(\d+)", o)
            if m and m.group(1) != "0":
                res.append(warn(f"Screensaver blanks the screen after {m.group(1)} s", "",
                                "xset s off   (permanent: deploy/apply_fixes.sh)"))
    return res or ok("No sleep, no screen blanking")


@check("sys.time", CAT, "Clock")
async def clock(ctx):
    rc, o, _ = await run(["timedatectl", "show", "-p", "NTPSynchronized", "-p", "Timezone"], timeout=3)
    if rc != 0:
        return skip("timedatectl not available")
    kv = dict(line.split("=", 1) for line in o.splitlines() if "=" in line)
    res = []
    if kv.get("NTPSynchronized") != "yes":
        res.append(warn("Clock is not synchronized (NTP)",
                        "Tournament day / schedule and the stream clock use it.",
                        "sudo timedatectl set-ntp true  (needs internet)"))
    if kv.get("Timezone") and kv["Timezone"] != "Europe/Bratislava":
        res.append(info(f"Time zone is {kv['Timezone']}"))
    return res or ok(f"Clock synchronized ({kv.get('Timezone')})")


@check("sys.gpu", CAT, "GPU video drivers (VA-API)")
async def gpu(ctx):
    nodes = sorted(Path("/dev/dri").glob("renderD*")) if Path("/dev/dri").exists() else []
    if not nodes:
        return fail("No GPU render device (/dev/dri/renderD*)", "Camera decoding (vah264dec) can't work.",
                    "GPU driver missing: install mesa / intel-media-driver.")
    rc, o, e = await run(["vainfo"], timeout=6, env={"DISPLAY": ""})
    if rc == 127:
        res = [info("vainfo not installed — VA-API not tested", "sudo pacman -S libva-utils")]
    elif rc != 0 or "VAProfileH264" not in o:
        res = [fail("VA-API does not work (no H.264 decode)", (e or o).strip()[-400:],
                    "Install the VA driver: sudo pacman -S intel-media-driver (Intel) / libva-mesa-driver (AMD).")]
    else:
        drv = re.search(r"Driver version:\s*(.+)", o)
        res = [ok("VA-API H.264 works", drv.group(1).strip() if drv else "")]
    if nvidia_present():
        res.append(info("NVIDIA GPU present"))
    return res


@check("sys.software", CAT, "Software versions")
async def software(ctx):
    parts = []
    rc, o, _ = await run(["git", "-C", str(REPO_ROOT), "log", "-1", "--format=%h %cd", "--date=short"], timeout=3)
    if rc == 0:
        parts.append(f"core {o.strip()}")
    rc, o, _ = await run(["git", "-C", str(REPO_ROOT), "status", "--porcelain"], timeout=3)
    dirty = rc == 0 and bool(o.strip())
    rc, o, _ = await run(["obs", "--version"], timeout=5)
    if rc == 0:
        parts.append(o.strip().splitlines()[-1])
    parts.append(f"kernel {os.uname().release}")
    res = [info("Versions: " + ", ".join(parts))]
    if dirty:
        res.append(info("The core has local (uncommitted) changes", "Units may differ from each other: "
                        "`git status` in the core folder."))
    if shutil.which("obs") is None and ctx.uses("LivestreamCorePlugin") is not False:
        res.append(fail("OBS is not installed", "", "Run deploy/setup_new_unit.sh"))
    return res

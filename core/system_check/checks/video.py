"""Video pipeline: GStreamer elements, scoreboard capture card, the running
pipeline, live frame rates per stage and source, the IVR recording feed."""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

from core.system_check.framework import act, check, fail, info, ok, skip, warn
from core.system_check.util import read, run

CAT = "Video pipeline"
EXPECTED_FPS = 30
SAMPLE_S = 3.0

REQUIRED_ELEMENTS = {
    # element: (needed for, fail-if-missing)
    "rtspsrc": ("IP cameras", True), "rtph264depay": ("IP cameras", True), "h264parse": ("IP cameras", True),
    "vah264dec": ("IP camera decoding on the GPU (VA-API)", True),
    "vapostproc": ("scaling IP cameras to 720p (VA-API)", True),
    "v4l2src": ("scoreboard capture card", True), "jpegdec": ("scoreboard capture card", True),
    "shmsink": ("feeding IVR / OBS", True), "shmsrc": ("IVR / OBS reading the feed", True),
    "videoconvert": ("format conversion", True), "videotestsrc": ("debug mode", False),
    "avdec_h264": ("AI cameraman CPU decoding (gst-libav)", False),
    "vah264enc": ("IVR recording encoder", False), "avimux": ("IVR recording files", False),
    "xvimagesink": ("external screen", False),
}


# ---------------------------------------------------------------------- GStreamer install

@check("video.gst_elements", CAT, "GStreamer plugins installed")
async def gst_elements(ctx):
    try:
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
        if not Gst.is_initialized():
            Gst.init(None)
        missing = [e for e in REQUIRED_ELEMENTS if Gst.ElementFactory.find(e) is None]
    except Exception as exc:
        return fail("GStreamer Python bindings (gi) not available", str(exc),
                    "Install python-gobject + gstreamer into the core's environment.")
    out = []
    for e in missing:
        why, hard = REQUIRED_ELEMENTS[e]
        pkg = ("gst-plugin-va" if e.startswith("va") else "gst-libav" if e.startswith("av")
               else "gst-plugins-good" if e in ("rtspsrc", "rtph264depay", "v4l2src", "jpegdec", "avimux")
               else "gst-plugins-bad / gst-plugins-base")
        out.append((fail if hard else warn)(f"GStreamer element '{e}' missing — needed for {why}", "",
                                            f"sudo pacman -S {pkg}  (then restart the core)"))
    if "vah264dec" in missing or "vapostproc" in missing:
        rc, o, e = await run(["vainfo"], timeout=5)
        out.append(info("vainfo output (VA-API driver)", (o or e).strip()[-600:]))
    return out or ok(f"All {len(REQUIRED_ELEMENTS)} GStreamer elements present")


# ---------------------------------------------------------------------- capture card

async def _video_devices() -> list[dict]:
    devs = []
    for d in sorted(Path("/sys/class/video4linux").glob("video*"), key=lambda p: int(p.name[5:] or 0)):
        dev = f"/dev/{d.name}"
        rc, out, _ = await run(["v4l2-ctl", "-d", dev, "--info"], timeout=3)
        caps = out.split("Device Caps", 1)[-1] if "Device Caps" in out else out
        devs.append({"dev": dev, "index": int(d.name[5:]), "name": read(d / "name") or "?",
                     "capture": "Video Capture" in caps if rc == 0 else None})
    return devs


@check("video.capture_card", CAT, "Scoreboard capture card")
async def capture_card(ctx):
    cam = ctx.settings("gstreamer")
    if cam is None:
        return skip("Camera settings unavailable")
    if not cam.is_scoreboard:
        return skip("Scoreboard capture is turned off (GStreamer is_scoreboard = false)")
    if cam.debug:
        return skip("Debug mode: test pattern instead of the capture card")
    devs = await _video_devices()
    listing = "\n".join(f"/dev/video{d['index']}: {d['name']}"
                        f"{'' if d['capture'] else ' (not a capture node)' if d['capture'] is False else ''}"
                        for d in devs) or "no video devices at all"
    want = f"/dev/video{cam.scoreboard_device}"
    dev = next((d for d in devs if d["dev"] == want), None)
    capture_nodes = [d for d in devs if d["capture"]]
    if dev is None:
        return fail(f"Scoreboard capture card NOT FOUND ({want} does not exist)", listing,
                    "Plug the HDMI→USB capture card in (directly into the PC, not a passive hub). "
                    + (f"If it is one of the devices above, set GStreamer scoreboard_device to its number."
                       if capture_nodes else ""))
    if dev["capture"] is False:
        better = ", ".join(str(d["index"]) for d in capture_nodes) or "none"
        return fail(f"{want} ('{dev['name']}') is not a video capture node", listing,
                    f"Set GStreamer scoreboard_device to a capture node: {better}.")
    out = []
    if re.search(r"webcam|integrated|facetime|hd camera", dev["name"], re.I):
        out.append(warn(f"{want} is '{dev['name']}' — looks like a webcam, not the HDMI capture card", listing,
                        "The capture card got another number (it is plugged in after the webcam?). "
                        "Set scoreboard_device to the capture card's number."))
    rc, fmts, _ = await run(["v4l2-ctl", "-d", want, "--list-formats-ext"], timeout=3)
    mjpg = fmts.split("'MJPG'", 1)[1].split("[", 1)[0] if "'MJPG'" in fmts else ""
    has_720 = "1280x720" in mjpg
    fps30 = has_720 and "30.000 fps" in mjpg.split("1280x720", 1)[1].split("Size:", 1)[0]
    if rc == 0 and not (has_720 and fps30):
        out.append(fail(f"{want} can't deliver MJPG 1280x720 @ 30 fps (what the pipeline asks for)",
                        f"MJPG modes: {' '.join(sorted(set(re.findall(r'(\d+x\d+)', mjpg)))) or 'none'}",
                        "Wrong device (see the list) or a capture card model TrueVAR doesn't support."))
    if not out:
        out.append(ok(f"Capture card {want}: {dev['name']} (MJPG 1280x720@30 supported)"))
    return out


# ---------------------------------------------------------------------- running pipeline

def _gst_plugin(ctx):
    return ctx.plugin("GStreamerCorePlugin")


def _sources(cam) -> dict[int, str]:
    src = {0: "Scoreboard"} if cam.is_scoreboard else {}
    for i in range(1, len(cam.camera_ips) + 1):
        src[i] = f"Camera {i}"
    return src


@check("video.pipeline", CAT, "Core video pipeline")
async def pipeline(ctx):
    if not ctx.booted:
        return skip("Pipeline: core not booted")
    core = _gst_plugin(ctx)
    if core is None:
        return fail("GStreamer Core Plugin is not running — no video at all",
                    "", "Attach / restart 'GStreamer Core Plugin'.")
    from gi.repository import Gst
    from core.log_hub import log_hub
    p = core.pipeline
    if p is None:
        return fail("The video pipeline is NOT running", "It failed to build or start — see GStreamer errors.",
                    "Restart 'GStreamer Core Plugin'; if it fails again the GStreamer error in the log names the cause.",
                    action=act("plugin.restart", "Restart GStreamer", name=core.name))
    _, state, _ = p.get_state(0)
    out = []
    age = time.time() - core.pipeline_started_at if core.pipeline_started_at else None
    detail = f"pipeline #{core.pipeline_generation}, running {age / 60:.0f} min" if age else ""
    if state != Gst.State.PLAYING:
        out.append(fail(f"Pipeline is {state.value_nick.upper()}, not PLAYING", detail,
                        "Restart 'GStreamer Core Plugin'.",
                        action=act("plugin.restart", "Restart GStreamer", name=core.name)))
    now = time.time()
    recent = [e for e in log_hub.since(0, limit=5000) if now - e["ts"] < 900]
    rebuilds = sum(1 for e in recent if e["source"] == "pipeline" and e["msg"].startswith("Rebuilding"))
    gst_err = [e for e in recent if e["source"] == "gst" and e["level"] == "error"]
    if gst_err:
        out.append(warn(f"{len(gst_err)} GStreamer error(s) in the last 15 min", gst_err[-1]["msg"][:300],
                        "The message names the failing element (camN_* = camera N)."))
    if rebuilds >= 3:
        out.append(warn(f"Pipeline rebuilt {rebuilds}× in the last 15 min",
                        "Every rebuild interrupts all video (stream + IVR) for a moment."))
    cam = ctx.settings("gstreamer")
    for idx, label in _sources(cam).items():
        sock = Path(cam.shm_base_dir) / f"camera{idx}_shm_socket"
        if not sock.exists():
            out.append(fail(f"{label}: shm socket {sock} missing", "IVR and OBS can't read this source.",
                            "Restart 'GStreamer Core Plugin'.",
                            action=act("plugin.restart", "Restart GStreamer", name=core.name)))
    return out or ok("Pipeline PLAYING", detail)


@check("video.frames", CAT, "Live frames per camera", timeout=15)
async def frames(ctx):
    if not ctx.booted:
        return skip("Live frames: core not booted")
    core = _gst_plugin(ctx)
    if core is None or core.pipeline is None:
        return skip("Live frames: pipeline not running (see above)")
    from gi.repository import Gst
    from plugins.core.diagnostics.monitor import _BREAK_EXPLANATION
    cam = ctx.settings("gstreamer")
    p = core.pipeline
    stages = [("camera", "cam{i}_in", "src"), ("decoded", "cam{i}_dec", "src"),
              ("processed", "tee_src{i}", "sink"), ("shm_out", "cam{i}_shm", "sink")]
    counts: dict[tuple, int] = {}
    attached = []

    def make_cb(key):
        def cb(_pad, info_):
            if info_.type & Gst.PadProbeType.BUFFER_LIST:
                lst = info_.get_buffer_list()
                counts[key] += lst.length() if lst else 1
            else:
                counts[key] += 1
            return Gst.PadProbeReturn.OK
        return cb

    sources = _sources(cam)
    for idx in sources:
        for stage, el, padname in stages:
            e = p.get_by_name(el.format(i=idx))
            pad = e.get_static_pad(padname) if e else None
            if pad is None:
                continue
            counts[(idx, stage)] = 0
            pid = pad.add_probe(Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, make_cb((idx, stage)))
            attached.append((pad, pid))
    try:
        await asyncio.sleep(SAMPLE_S)
    finally:
        for pad, pid in attached:
            pad.remove_probe(pid)

    out = []
    for idx, label in sources.items():
        fps = {st: counts[(idx, st)] / SAMPLE_S for st, *_ in stages if (idx, st) in counts}
        line = "  →  ".join(f"{st} {v:.0f} fps" for st, v in fps.items())
        q = p.get_by_name(f"cam{idx}_shmq")
        if q is not None:
            line += f";  shm queue {q.get_property('current-level-time') // 1_000_000} ms"
        dead = next((st for st, v in fps.items() if v == 0), None)
        if dead:
            src_fix = ("Check the camera (see 'IP cameras' above): power/PoE, cable." if idx and dead == "camera"
                       else "Check the HDMI cable from the scoreboard PC to the capture card and that the "
                            "scoreboard PC outputs an image." if dead == "camera"
                       else "Restart 'GStreamer Core Plugin'.")
            out.append(fail(f"{label}: NO FRAMES at stage '{dead}'", f"{_BREAK_EXPLANATION.get(dead, '')}\n{line}",
                            src_fix, action=act("plugin.restart", "Restart GStreamer", name=core.name)))
        elif min(fps.values(), default=0) < EXPECTED_FPS * 0.8:
            slow = min(fps, key=fps.get)
            out.append(warn(f"{label}: only {fps[slow]:.0f} fps at '{slow}' (expected {EXPECTED_FPS})", line,
                            "Camera frame rate setting, network congestion, or the PC is overloaded (see System)."))
        else:
            # the last stage measured: a camera framed by the AI cameraman leaves the core
            # after 'decoded' (the cameraman publishes its output), so it has no shm_out here
            last = next(reversed(fps), None)
            if last and "shm_out" not in fps:
                line += "  →  output by the AI cameraman (outside the core pipeline)"
            out.append(ok(f"{label}: {fps[last]:.0f} fps" if last else f"{label}: running", line))
    return out or skip("No sources configured")


@check("video.ivr_feed", CAT, "IVR recording feed", timeout=12)
async def ivr_feed(ctx):
    if not ctx.booted:
        return skip("IVR: core not booted")
    ivr = ctx.plugin("IVRPlugin")
    if ivr is None:
        return skip("IVR is not part of this setup")
    if not getattr(ivr, "_connected", False):
        proc = getattr(ivr._bootstrapper, "_process", None)
        dead = proc is not None and proc.returncode is not None
        return fail("IVR app is NOT connected to the core" + (f" (it exited, code {proc.returncode})" if dead else ""),
                    "Replays and recording don't work.",
                    "Restart the 'Instant Video Replay' plugin; if it exits again, read the 'IVR app' log lines.",
                    action=act("plugin.restart", "Restart IVR", name=ivr.name))
    bus = ctx.core_context.get("event_bus")
    got: list[dict] = []

    async def on_stats(data):
        got.append(data or {})

    if bus:
        bus.subscribe("ivr.diagnostics", on_stats)
        try:
            await asyncio.sleep(2.5)
        finally:
            bus.unsubscribe("ivr.diagnostics", on_stats)
    if not ivr.is_recording:
        return info("IVR connected, not recording right now",
                    "Recording starts with the next fight (NEW_FIGHT from the scoreboard) — "
                    "the recording path is checked while a fight is recorded.")
    if not got:
        return warn("IVR says it records, but sent no recording stats in 2.5 s",
                    "The IVR app may be frozen.", "Look at the IVR window; restart the IVR plugin if it hangs.",
                    action=act("plugin.restart", "Restart IVR", name=ivr.name))
    out = []
    for idx, s in sorted(got[-1].get("streams", {}).items()):
        label = s.get("label") or f"source {idx}"
        inn, enc = s.get("shm_in") or {}, s.get("encoded") or {}
        line = (f"received {inn.get('fps', 0)} fps, encoded {enc.get('fps', 0)} fps, file "
                f"{(s.get('file_bytes') or 0) / 1e6:.1f} MB (+{(s.get('file_growth') or 0) / 1e3:.0f} kB/s)")
        if s.get("error"):
            out.append(fail(f"IVR {label}: {s['error']}", line, "Restart the IVR plugin.",
                            action=act("plugin.restart", "Restart IVR", name=ivr.name)))
        elif not inn.get("fps"):
            out.append(fail(f"IVR {label}: receives NO frames from the core", line,
                            "The core writes the frames but the IVR reader stopped — restart the IVR plugin.",
                            action=act("plugin.restart", "Restart IVR", name=ivr.name)))
        elif not enc.get("fps") or not s.get("file_growth"):
            out.append(fail(f"IVR {label}: frames arrive but NOTHING is written to the file", line,
                            "Encoder or disk problem: check free disk space (System) and the IVR app log."))
        else:
            out.append(ok(f"IVR {label}: recording", line))
    return out or warn("IVR records but reports no streams")

"""OBS: process, WebSocket, configuration (browser GPU acceleration, profile,
encoder vs. GPU), scene collection, scenes / transitions, every source
(missing files, missing OBS plugins, overlay URLs), overlay pages alive and
not cached, camera image black / frozen, output / stream / replay buffer,
performance counters, and known problems in OBS's own log."""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from core.system_check.framework import REPO_ROOT, act, check, fail, info, ok, skip, warn
from core.system_check.obs_probe import OBSProbe, OBSProbeError, OBSRequestError
from core.system_check.util import (OBS_DIR, load_json, nvidia_present, obs_collection_file, obs_latest_log,
                                    obs_profile_dir, obs_user_ini, parse_ini, pids_of, process_age_s)

CAT = "OBS"
OVERLAY_DIR = REPO_ROOT / "ui" / "livestream"


# ---------------------------------------------------------------------- shared

async def obs_probe(ctx):
    """Connected OBSProbe, or the OBSProbeError (cached for the whole run)."""
    async def factory():
        s = ctx.settings("livestream")
        probe = OBSProbe(s.obs_host if s else "localhost", s.obs_port if s else 4455,
                         s.obs_password if s else "")
        await probe.connect()
        ctx.on_close(probe.close)
        return probe
    return await ctx.shared("obs", factory)


def relevance(ctx):
    """None = check OBS; else a skip Result (this setup has no livestream)."""
    if ctx.uses("LivestreamCorePlugin") is False:
        return skip("No livestream in this tournament's setup — OBS not checked")
    return None


async def need_obs(ctx, what: str):
    """(probe, None) or (None, Result to return)."""
    r = relevance(ctx)
    if r:
        return None, r
    probe = await obs_probe(ctx)
    if isinstance(probe, Exception):
        return None, skip(f"{what}: not checked, needs the OBS connection (see 'OBS WebSocket')")
    return probe, None


def expected_obs(ctx) -> dict:
    """What OBS should be loaded with: {"collection", "scenes": {key: name}, "transitions": {...}, "source": ...}."""
    ext = ctx.livestream_extension()
    s = None
    if ext is not None:
        s = ctx.orchestrator.settings_manager.get_settings(ext.name)
        collection = ext.obs_collection_name
    else:
        current = obs_user_ini().get("Basic", {}).get("SceneCollection")
        collection = None
        for key in ("tkstrike_ls", "poomsae_ls"):
            cand = ctx.settings(key)
            if cand is not None and cand.obs_collection == current:
                s, collection = cand, current
    if s is None:
        return {"collection": collection, "scenes": {}, "transitions": {}, "settings_of": None}
    d = s.model_dump()
    used = _keys_used_by(type(s))
    return {"collection": collection,
            "scenes": {k[len("obs_scene_"):]: v for k, v in d.items()
                       if k.startswith("obs_scene_") and (used is None or k[len("obs_scene_"):] in used)},
            "transitions": {k[len("obs_transition_"):]: v for k, v in d.items() if k.startswith("obs_transition_")},
            "settings_of": ext.name if ext else "the livestream extension settings"}


def _keys_used_by(settings_cls) -> set[str] | None:
    """Scene / transition keys ("main", "ivr", ...) the extension's code really
    switches to (a settings field nobody uses is no problem when missing).
    None = unknown (then every configured scene is checked)."""
    import inspect
    try:
        folder = Path(inspect.getfile(settings_cls)).parent
        code = "\n".join(f.read_text(errors="replace") for f in folder.glob("*.py") if f.name != "settings.py")
    except (TypeError, OSError):
        return None
    keys = set(re.findall(r"""["']([a-z_]+)["']""", code))
    return keys or None


def _is_local(url: str) -> bool:
    return (urlparse(url or "").hostname or "") in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}


async def _inputs_with_settings(probe) -> list[dict]:
    async def cached():
        lst = (await probe.call("GetInputList")).get("inputs", [])

        async def one(i):
            st = await probe.try_call("GetInputSettings", inputName=i["inputName"]) or {}
            return {**i, "settings": st.get("inputSettings", {})}
        return await asyncio.gather(*(one(i) for i in lst))
    if not hasattr(probe, "_inputs_cache"):
        probe._inputs_cache = asyncio.ensure_future(cached())
    return await probe._inputs_cache


# ---------------------------------------------------------------------- process / websocket / config

@check("obs.process", CAT, "OBS process")
async def process(ctx):
    r = relevance(ctx)
    if r:
        return r
    pids = pids_of("obs")
    if not pids:
        sentinel = [f for f in (OBS_DIR / ".sentinel").glob("*") if f.is_file()] if (OBS_DIR / ".sentinel").exists() else []
        extra = (f" A crash marker is left over ({len(sentinel)} file(s) in .sentinel): it is removed when "
                 "TrueVAR starts OBS.") if sentinel else ""
        if ctx.uses("LivestreamCorePlugin"):
            return fail("OBS is NOT running", "The livestream extension should have started it." + extra,
                        "Restart the livestream extension plugin from the dashboard (it starts OBS).")
        return info("OBS is not running (it starts when the livestream tournament boots)", extra.strip())
    if len(pids) > 1:
        return warn(f"{len(pids)} OBS processes running (pid {', '.join(map(str, pids))})",
                    "The core may talk to the wrong one.", "Close all OBS windows and restart the livestream plugin.")
    age = process_age_s(pids[0])
    return ok(f"OBS running (pid {pids[0]}, up {age / 60:.0f} min)" if age else f"OBS running (pid {pids[0]})")


@check("obs.websocket", CAT, "OBS WebSocket")
async def websocket(ctx):
    r = relevance(ctx)
    if r:
        return r
    s = ctx.settings("livestream")
    out = []
    cfg = load_json(OBS_DIR / "plugin_config" / "obs-websocket" / "config.json")
    if cfg is not None and s is not None:
        if not cfg.get("server_enabled"):
            out.append(fail("OBS WebSocket server is DISABLED in OBS", "TrueVAR can't control OBS at all.",
                            "OBS → Tools → WebSocket Server Settings → Enable WebSocket server."))
        if int(cfg.get("server_port", 4455)) != int(s.obs_port):
            out.append(fail(f"OBS WebSocket port is {cfg.get('server_port')}, TrueVAR uses {s.obs_port}", "",
                            "Make them equal: OBS → Tools → WebSocket Server Settings, or Livestream Core Plugin settings."))
        if cfg.get("auth_required") and cfg.get("server_password") != s.obs_password:
            out.append(fail("OBS WebSocket password differs from 'Livestream Core Plugin' → obs_password", "",
                            "Copy the password from OBS → Tools → WebSocket Server Settings → Show Connect Info "
                            "into the Livestream Core Plugin settings (or the other way round)."))
    if not pids_of("obs"):
        return out or skip("OBS not running — WebSocket not tested")
    probe = await obs_probe(ctx)
    if isinstance(probe, OBSProbeError):
        fixes = {"refused": "Enable the WebSocket server in OBS (Tools → WebSocket Server Settings) and check the port.",
                 "auth": "The password in 'Livestream Core Plugin' settings does not match OBS's WebSocket password.",
                 "timeout": "OBS is frozen or still starting — wait 30 s; if it stays, restart OBS."}
        out.append(fail(f"Can't connect to the OBS WebSocket: {probe}", "", fixes.get(probe.kind, "")))
        return out
    if isinstance(probe, Exception):
        out.append(fail(f"OBS WebSocket error: {probe}"))
        return out
    v = await probe.try_call("GetVersion") or {}
    out.append(ok(f"Connected to OBS {v.get('obsVersion', '?')} (WebSocket {v.get('obsWebSocketVersion', '?')})",
                  f"{v.get('platformDescription', '')}"))
    return out


@check("obs.config", CAT, "OBS settings on disk")
async def config(ctx):
    r = relevance(ctx)
    if r:
        return r
    if not OBS_DIR.exists():
        return fail("OBS has never been set up on this machine (~/.config/obs-studio missing)", "",
                    "Restore the OBS backup (deploy/backup_unit.sh / setup_new_unit.sh).")
    ini = obs_user_ini()
    out = []
    hw = ini.get("General", {}).get("BrowserHWAccel", "true").lower()
    if hw != "false":
        out.append(fail("Browser source HARDWARE ACCELERATION is ON",
                        "With GPU acceleration the overlay (browser sources) renders black, blank, flickers or "
                        "freezes on these units.",
                        "OBS → Settings → Advanced → Sources → untick 'Enable Browser Source Hardware Acceleration', "
                        "then restart OBS (restart the livestream extension plugin)."))
    else:
        out.append(ok("Browser source hardware acceleration is off"))
    renderer = parse_ini(OBS_DIR / "global.ini").get("Video", {}).get("Renderer")
    if renderer and renderer != "OpenGL":
        out.append(info(f"OBS renderer: {renderer}"))
    prof = obs_profile_dir()
    if prof is None:
        out.append(fail("OBS profile folder not found", f"ProfileDir in user.ini: {ini.get('Basic', {}).get('ProfileDir')}",
                        "Restore the TrueVAR OBS profile."))
    exp = expected_obs(ctx)
    if exp["collection"] and obs_collection_file(exp["collection"]) is None:
        out.append(fail(f"OBS scene collection '{exp['collection']}' does not exist on this machine",
                        "OBS will start with an empty collection.",
                        "Import it: OBS → Scene Collection → Import → ui/obs/collections/*.json."))
    return out


# ---------------------------------------------------------------------- scenes

@check("obs.scenes", CAT, "Scene collection, scenes, transitions")
async def scenes(ctx):
    probe, r = await need_obs(ctx, "Scenes")
    if r:
        return r
    out = []
    exp = expected_obs(ctx)
    cols = await probe.call("GetSceneCollectionList")
    current = cols.get("currentSceneCollectionName")
    if exp["collection"] and current != exp["collection"]:
        out.append(fail(f"OBS has collection '{current}' loaded, this tournament needs '{exp['collection']}'",
                        "Scenes, overlay and automation won't match.",
                        "Restart the livestream extension plugin (it starts OBS with the right collection)."))
    scene_list = await probe.call("GetSceneList")
    names = {s["sceneName"] for s in scene_list.get("scenes", [])}
    program = scene_list.get("currentProgramSceneName")
    for key, name in exp["scenes"].items():
        if name not in names:
            critical = key in ("main", "ivr")
            out.append((fail if critical else warn)(
                f"Scene '{name}' ({key}) does not exist in '{current}'",
                f"The automation switches to it and nothing happens. Scenes: {', '.join(sorted(names))}",
                f"Rename the scene in OBS, or set obs_scene_{key} in {exp['settings_of']} to an existing scene."))
    tr = await probe.call("GetSceneTransitionList")
    tnames = {t["transitionName"]: t for t in tr.get("transitions", [])}
    for key, name in exp["transitions"].items():
        if name not in tnames:
            out.append(warn(f"Transition '{name}' ({key}) is missing", f"Available: {', '.join(tnames)}",
                            "Add it in OBS (Scene Transitions +), or fix obs_transition_* in the extension settings."))
    col_file = obs_collection_file(current)
    col = load_json(col_file) if col_file else None
    for t in (col or {}).get("transitions", []):
        path = (t.get("settings") or {}).get("path")
        if t.get("id") == "obs_stinger_transition" and path and not Path(path).exists():
            out.append(fail(f"Stinger video of transition '{t.get('name')}' is missing: {path}",
                            "The stinger plays nothing / scene cuts look broken.",
                            f"Point it to {REPO_ROOT / 'ui/obs/assets/truevar-stinger.webm'} "
                            "(OBS → transition properties)."))
    studio = await probe.try_call("GetStudioModeEnabled") or {}
    if studio.get("studioModeEnabled"):
        out.append(fail("OBS STUDIO MODE is on",
                        "Scene switches from the automation go to the preview, not on air.",
                        "Turn off Studio Mode in OBS.", action=act("obs.studio_mode_off", "Turn Studio Mode off")))
    if not out:
        out.append(ok(f"Collection '{current}', {len(names)} scenes, on air: '{program}'"))
    else:
        out.append(info(f"On air now: '{program}'"))
    return out


# ---------------------------------------------------------------------- sources

_KIND_PLUGIN = {"gstreamer-source": "obs-gstreamer (yay -S obs-gstreamer)",
                "move_source_filter": "obs-move-transition", "move_transition": "obs-move-transition",
                "browser_source": "obs-browser (OBS build with browser support)"}


@check("obs.sources", CAT, "OBS sources (files, plugins, overlay URLs)", timeout=20)
async def sources(ctx):
    probe, r = await need_obs(ctx, "Sources")
    if r:
        return r
    out = []
    kinds = set((await probe.call("GetInputKindList", unversioned=True)).get("inputKinds", []))
    inputs = await _inputs_with_settings(probe)
    hl = ctx.settings("highlights")
    managed_media = {hl.obs_player_source} if hl else set()
    from plugins.core.gstreamer_core.plugin import SHM_FORMAT, SHM_FPS, SHM_HEIGHT, SHM_WIDTH
    import httpx

    async with httpx.AsyncClient(timeout=3) as http:
        for i in inputs:
            name, kind, st = i["inputName"], i.get("unversionedInputKind") or i["inputKind"], i["settings"]
            if kind not in kinds:
                out.append(fail(f"Source '{name}' needs the OBS plugin for '{kind}', which is not installed",
                                "The source shows nothing.", f"Install {_KIND_PLUGIN.get(kind, 'the OBS plugin providing ' + kind)}."))
                continue
            if kind == "image_source":
                f = st.get("file")
                if f and not Path(f).exists():
                    candidate = REPO_ROOT / "ui" / "obs" / "assets" / Path(f).name
                    out.append(warn(f"Image of '{name}' is missing: {f}", "The source is invisible on stream.",
                                    f"Point it to {candidate}" if candidate.exists()
                                    else "Copy the image to this machine and repoint the source."))
            elif kind == "ffmpeg_source" and st.get("is_local_file", True) and name not in managed_media:
                f = st.get("local_file")
                if f and not Path(f).exists():
                    out.append(warn(f"Media file of '{name}' is missing: {f}", "", "Repoint the media source."))
            elif kind == "gstreamer-source":
                pipe = st.get("pipeline", "")
                sock = re.search(r"socket-path=(\S+)", pipe)
                if sock and ctx.booted and not Path(sock.group(1)).exists():
                    out.append(fail(f"'{name}' reads {sock.group(1)}, which does not exist",
                                    "This OBS source shows black: the core does not write that camera.",
                                    "Check camera_ips / is_scoreboard in GStreamer settings vs. the socket this "
                                    "source reads (camera0 = scoreboard, cameraN = camera N)."))
                caps = re.search(r"video/x-raw,([^!]+)", pipe)
                if caps:
                    c = caps.group(1)
                    bad = [f"{k}={v}" for k, v in (("width", SHM_WIDTH), ("height", SHM_HEIGHT),
                                                   ("framerate", f"{SHM_FPS}/1"), ("format", SHM_FORMAT))
                           if f"{k}={v}" not in c and f"{k}=" in c]
                    if bad:
                        out.append(fail(f"'{name}' caps don't match what the core writes ({', '.join(bad)} expected)",
                                        pipe, "Garbled / green image: fix the caps in the source's pipeline."))
            elif kind == "browser_source":
                url = st.get("url", "")
                if st.get("is_local_file"):
                    continue
                if st.get("shutdown"):
                    out.append(warn(f"Browser source '{name}': 'Shutdown source when not visible' is ON",
                                    "The overlay page reloads (and loses its state) on every scene switch.",
                                    "Untick it in the source's properties."))
                if _is_local(url):
                    try:
                        resp = await http.get(url.replace("0.0.0.0", "127.0.0.1"))
                        code, cc = resp.status_code, resp.headers.get("cache-control", "")
                    except Exception as exc:
                        code, cc = f"{type(exc).__name__}", ""
                    if code != 200:
                        out.append((fail if ctx.booted else info)(
                            f"Overlay '{name}' URL answers {code}: {url}",
                            "OBS shows an empty overlay." if ctx.booted else "Overlays are served once the tournament boots.",
                            "Wrong URL in the browser source, or the livestream extension isn't attached."))
                    elif "no-cache" not in cc:
                        out.append(warn(f"Overlay '{name}' is served without Cache-Control: no-cache", url,
                                        "OBS may keep an old overlay version — the route should use NoCacheStaticFiles."))
    return out or ok(f"{len(inputs)} sources OK (files present, plugins installed, overlay URLs answer)")


# ---------------------------------------------------------------------- overlay alive / cache

@check("obs.overlay", CAT, "Overlay pages in OBS (alive, not cached)", timeout=15)
async def overlay(ctx):
    probe, r = await need_obs(ctx, "Overlay pages")
    if r:
        return r
    out = []
    inputs = await _inputs_with_settings(probe)
    local = [i for i in inputs if (i.get("unversionedInputKind") or i["inputKind"]) == "browser_source"
             and _is_local(i["settings"].get("url", "")) and not i["settings"].get("shutdown")]
    sio = getattr(getattr(ctx.app, "state", None), "sio", None) if ctx.app else None
    if sio is not None and local and ctx.booted:
        uas = [env.get("HTTP_USER_AGENT", "") for env in list(sio.environ.values())]
        obs_clients = sum(1 for ua in uas if " OBS/" in ua)
        names = ", ".join(i["inputName"] for i in local)
        if obs_clients == 0:
            out.append(fail(f"NONE of the {len(local)} overlay pages in OBS is connected to the core",
                            f"Overlay sources: {names}. The pages did not load or their JavaScript crashed "
                            "(often an old cached version) → no scores / names on stream.",
                            "Reload the overlays without cache (button). If it stays at 0: turn off browser "
                            "hardware acceleration (see above).",
                            action=act("obs.refresh_overlays", "Reload overlays (no cache)")))
        elif obs_clients < len(local):
            out.append(warn(f"Only {obs_clients} of {len(local)} overlay pages in OBS are connected",
                            f"Overlay sources: {names}.",
                            "Reload the overlays without cache.",
                            action=act("obs.refresh_overlays", "Reload overlays (no cache)")))
        else:
            out.append(ok(f"All {len(local)} overlay pages in OBS are live (connected to the core)", names))
    lp = ctx.plugin("LivestreamCorePlugin")
    guard = getattr(lp, "cache_guard", None) if lp else None
    if guard is not None:
        newest = max((p.stat().st_mtime for p in OVERLAY_DIR.rglob("*") if p.is_file()), default=0)
        last = guard.last_refresh_at
        if last is None:
            out.append(warn("OBS overlays have not been reloaded without cache since OBS connected",
                            "OBS may run an old cached overlay.", "Reload them now.",
                            action=act("obs.refresh_overlays", "Reload overlays (no cache)")))
        elif newest > last + 2:
            out.append(fail(f"Overlay files changed {time.time() - newest:.0f} s ago, AFTER OBS last reloaded them",
                            "OBS shows the OLD overlay.", "Reload them now.",
                            action=act("obs.refresh_overlays", "Reload overlays (no cache)")))
        else:
            out.append(ok(f"Overlays reloaded without cache {(time.time() - last) / 60:.0f} min ago, "
                          f"no file changed since", ", ".join(guard.last_refreshed),
                          action=act("obs.refresh_overlays", "Reload again")))
    main = next((i for i in local if "kyorugi" in i["settings"].get("url", "") or "poomsae" in i["settings"].get("url", "")), None)
    if main:
        shot = await probe.screenshot_stats(main["inputName"])
        if shot and shot["alpha"] > 250 and shot["mean"] < 6 and shot["std"] < 3:
            out.append(fail(f"Overlay '{main['inputName']}' renders as a SOLID BLACK image",
                            "Typical for a browser source GPU-acceleration problem: it covers the camera.",
                            "Turn off browser hardware acceleration (see 'OBS settings on disk'), restart OBS."))
    return out or skip("No local overlay browser sources")


# ---------------------------------------------------------------------- camera image

@check("obs.camera_image", CAT, "Camera picture in OBS (black / frozen)", timeout=12)
async def camera_image(ctx):
    probe, r = await need_obs(ctx, "Camera picture in OBS")
    if r:
        return r
    inputs = await _inputs_with_settings(probe)
    cams = [i for i in inputs if (i.get("unversionedInputKind") or i["inputKind"]) in
            ("gstreamer-source", "v4l2_input")]
    if not cams:
        return info("No camera sources in OBS")
    first = await asyncio.gather(*(probe.screenshot_stats(c["inputName"]) for c in cams))
    await asyncio.sleep(1.5)
    second = await asyncio.gather(*(probe.screenshot_stats(c["inputName"]) for c in cams))
    out = []
    for c, a, b in zip(cams, first, second):
        name = c["inputName"]
        if a is None or b is None:
            out.append(warn(f"'{name}': OBS could not render a frame", "", "The source is broken — see OBS log findings."))
            continue
        diff = sum(abs(x - y) for x, y in zip(a["pixels"], b["pixels"])) / max(len(a["pixels"]), 1)
        if b["mean"] < 10 and b["std"] < 4:
            out.append(fail(f"'{name}' is BLACK in OBS",
                            f"brightness {b['mean']:.0f}/255", "No video reaches OBS: see 'Live frames per camera' "
                            "and the OBS log findings (shmsrc errors). Restarting the livestream extension reconnects it."))
        elif b["std"] < 3:
            out.append(warn(f"'{name}' shows a uniform colour (brightness {b['mean']:.0f}) — 'no signal' screen?",
                            "", "Check the camera / capture source."))
        elif diff < 0.25:
            out.append(warn(f"'{name}' looks FROZEN (no change in 1.5 s)", f"pixel change {diff:.2f}",
                            "If the scene really moves: the feed is stuck — restart the livestream extension."))
        else:
            out.append(ok(f"'{name}': live picture", f"brightness {b['mean']:.0f}, change {diff:.1f}"))
    return out


# ---------------------------------------------------------------------- output / stream

@check("obs.output", CAT, "OBS output: encoder, video, stream key, recording, replay buffer")
async def output(ctx):
    r = relevance(ctx)
    if r:
        return r
    out = []
    prof = obs_profile_dir()
    if prof is not None:
        basic = parse_ini(prof / "basic.ini")
        mode = basic.get("Output", {}).get("Mode", "Simple")
        enc = (basic.get("AdvOut", {}).get("Encoder") if mode == "Advanced"
               else basic.get("SimpleOutput", {}).get("StreamEncoder")) or "?"
        enc_l = enc.lower()
        if "nvenc" in enc_l and not nvidia_present():
            out.append(fail(f"Stream encoder is NVENC ({enc}) but this machine has NO NVIDIA GPU",
                            "Streaming fails to start or OBS silently falls back to a slow encoder.",
                            "OBS → Settings → Output → Video Encoder: 'FFmpeg VAAPI H.264' (Intel) or x264."))
        elif "vaapi" in enc_l and not list(Path("/dev/dri").glob("renderD*")):
            out.append(fail(f"Stream encoder is VA-API ({enc}) but there is no GPU render node", "",
                            "Install the Intel/AMD VA-API driver, or use x264."))
        else:
            out.append(ok(f"Stream encoder: {enc} ({mode} output mode)"))
        se = load_json(prof / "streamEncoder.json") or {}
        if se.get("bitrate"):
            out.append(info(f"Stream bitrate {se['bitrate']} kb/s, rate control {se.get('rate_control', '?')}"))
    probe, r = await need_obs(ctx, "Video settings / stream key / replay buffer")
    if r:
        return out or r
    from plugins.core.gstreamer_core.plugin import SHM_FPS
    v = await probe.call("GetVideoSettings")
    fps = v["fpsNumerator"] / max(v["fpsDenominator"], 1)
    vdetail = f"canvas {v['baseWidth']}x{v['baseHeight']} → output {v['outputWidth']}x{v['outputHeight']} @ {fps:g} fps"
    if abs(fps - SHM_FPS) > 0.01 and abs(fps - 2 * SHM_FPS) > 0.01:
        out.append(warn(f"OBS runs at {fps:g} fps, cameras deliver {SHM_FPS} fps", vdetail,
                        "Juddery video: OBS → Settings → Video → Common FPS = 30."))
    elif (v["baseWidth"], v["baseHeight"]) != (1280, 720):
        out.append(warn(f"OBS canvas is {v['baseWidth']}x{v['baseHeight']}, overlays are built for 1280x720", vdetail,
                        "OBS → Settings → Video → Base (Canvas) Resolution 1280x720."))
    else:
        out.append(ok("OBS video settings", vdetail))

    svc = await probe.try_call("GetStreamServiceSettings") or {}
    key = (svc.get("streamServiceSettings") or {}).get("key", "")
    bc = ctx.core_context.get("scheduled_broadcast") if ctx.booted else None
    if bc and bc.get("stream_key") and key != bc["stream_key"]:
        out.append(fail("OBS stream key is NOT the key of this court's YouTube broadcast",
                        f"Broadcast: {bc.get('title')} ({bc.get('youtube_url')})",
                        "Restart the livestream extension plugin (it writes the key into OBS)."))
    elif not key:
        out.append((fail if ctx.booted and ctx.core_context.get("tournament") is not None else warn)(
            "OBS has NO stream key",
            "No scheduled YouTube broadcast was found for this tournament + court (see the livestream log).",
            "Create / schedule the broadcast for this court on the website, then restart the livestream plugin."))
    elif bc:
        out.append(ok(f"Stream key matches broadcast '{bc.get('title')}'"))

    rec = await probe.try_call("GetRecordDirectory") or {}
    rdir = rec.get("recordDirectory")
    if rdir and not Path(rdir).is_dir():
        out.append(warn(f"OBS recording folder does not exist: {rdir}", "",
                        "OBS → Settings → Output → Recording Path."))
    if ctx.plugin("HighlightsPlugin") is not None:
        try:
            rb = await probe.call("GetReplayBufferStatus")
            if not rb.get("outputActive"):
                out.append(fail("OBS replay buffer is NOT running — highlights can't be cut", "",
                                "Start it (button).", action=act("obs.start_replay_buffer", "Start replay buffer")))
            else:
                out.append(ok("Replay buffer running (highlights)"))
        except OBSRequestError as exc:
            out.append(fail("Replay buffer is not enabled in the OBS profile", str(exc),
                            "Restart the livestream extension (Highlights enables it before OBS starts), or "
                            "OBS → Settings → Output → Replay Buffer → Enable."))
    return out


@check("obs.performance", CAT, "OBS performance and stream health")
async def performance(ctx):
    probe, r = await need_obs(ctx, "OBS performance")
    if r:
        return r
    s = await probe.call("GetStats")
    out = []

    def ratio(a, b):
        return (a / b * 100) if b else 0.0

    render = ratio(s.get("renderSkippedFrames", 0), s.get("renderTotalFrames", 0))
    encode = ratio(s.get("outputSkippedFrames", 0), s.get("outputTotalFrames", 0))
    detail = (f"{s.get('activeFps', 0):.1f} fps, render {s.get('averageFrameRenderTime', 0):.1f} ms/frame, "
              f"OBS CPU {s.get('cpuUsage', 0):.0f} %, RAM {s.get('memoryUsage', 0):.0f} MB, "
              f"disk free {s.get('availableDiskSpace', 0) / 1024:.1f} GB")
    if render > 1:
        out.append(warn(f"{render:.1f} % of frames skipped by the RENDERER (GPU overloaded)", detail,
                        "Too many / heavy sources, or browser acceleration problems; close other GPU programs."))
    if encode > 1:
        out.append(warn(f"{encode:.1f} % of frames skipped by the ENCODER", detail,
                        "Encoder overloaded: lower the bitrate/preset or use the hardware encoder."))
    if s.get("activeFps", 30) < 28:
        out.append(warn(f"OBS renders only {s.get('activeFps', 0):.1f} fps", detail, "PC overloaded (see System)."))
    st = await probe.try_call("GetStreamStatus") or {}
    if st.get("outputActive"):
        sdetail = (f"live {st.get('outputTimecode', '')}, sent {st.get('outputBytes', 0) / 1e9:.2f} GB, "
                   f"dropped {st.get('outputSkippedFrames', 0)}/{st.get('outputTotalFrames', 0)} frames")
        cong = st.get("outputCongestion", 0) or 0
        if st.get("outputReconnecting"):
            out.append(fail("Stream is RECONNECTING — the YouTube stream is down right now", sdetail,
                            "Internet uplink lost: check the internet cable / router."))
        elif cong > 0.2:
            out.append(warn(f"Stream network congestion {cong * 100:.0f} %", sdetail,
                            "The upload is too slow for the bitrate: lower it or use a better uplink."))
        else:
            out.append(ok("Streaming", sdetail))
    else:
        out.append(info("Not streaming right now"))
    if not any(x.status.value in ("warn", "fail") for x in out):
        out.insert(0, ok("OBS performance", detail))
    return out


# ---------------------------------------------------------------------- OBS log

# (regex, severity, title template ({0} = match, {1}.. groups), fix)
LOG_PATTERNS = [
    (r"pulse-input: An error occurred while getting the source info", "fail",
     "An OBS audio source could not open its device (not connected, or not ready yet when OBS opened it)",
     "See the 'Audio' section: it names the source and whether the device is missing or just not captured "
     "(then Reconnect fixes it; the core's audio guard does it by itself)."),
    (r"MP: Failed to open media: '(.+)'", "warn", "Media file could not be opened: {1}", "Repoint the media source."),
    (r"\[obs-gstreamer\] (.+?): (Failed to read from shmsrc|Internal data stream error)", "fail",
     "'{1}' lost the camera feed from the core ({2})",
     "Happens when the core pipeline restarts: OBS does not reconnect by itself — restart the livestream extension."),
    (r"Not running on NVIDIA GPU, falling back to non-texture encoder", "warn",
     "NVENC is used but OBS renders on another GPU (extra copy per frame)", "Use the encoder of the GPU OBS renders on."),
    (r"NVENC.*(?:failed|error)|nvenc.*InitializeEncoder failed", "fail", "NVENC encoder error", "Switch the encoder (OBS → Output)."),
    (r"Number of skipped frames due to encoding lag: (\d+) \(([\d.]+)%\)", "pct",
     "Encoder lag: {2} % frames skipped in an earlier output", "Lower bitrate / faster preset / hardware encoder."),
    (r"Number of lagged frames due to rendering lag/stalls: (\d+) \(([\d.]+)%\)", "pct",
     "Rendering lag: {2} % frames lagged", "GPU overloaded (browser acceleration, too many sources)."),
    (r"RTMP_Connect\w*, failed|Connection to (rtmps?://\S+) failed|Could not access the specified channel or stream key",
     "fail", "Stream could not connect to YouTube", "Check internet, firewall (port 1935) and the stream key."),
    (r"Reconnecting in \d+ seconds", "warn", "The stream dropped and reconnected", "Unstable internet uplink."),
    (r"[Mm]ax audio buffering reached|audio buffering hit the maximum", "warn",
     "Audio buffering maxed out — audio will be delayed / crackle", "An audio device has bad timestamps (often unstable USB audio): "
     "replug it into the PC directly, restart OBS."),
    (r"(?:GPU process|gpu_process).*(?:crash|exit|fail)", "fail", "The browser (overlay) GPU process crashed",
     "Turn off browser hardware acceleration."),
    (r"Failed to (?:load|open) (?:image|texture)|image_source: failed", "warn", "An image could not be loaded: {0}",
     "Fix the image path."),
    (r"v4l2-input: .*(?:failed|Unable)", "warn", "A V4L2 video device in OBS failed: {0}", "Replug the device."),
]
LOG_BENIGN = re.compile(r"aja|decklink|portal|av1|Failed to load 'en-US' text|Failed to initialize module|"
                        r"No capture sources available|vaapi_device_\w+_supported|Could not register app ID|"
                        r"Failed to find '.*\.ini'|qt\.|xdg|Could not find any|dbus", re.I)


# Logged by every OBS session at its end when the core stops first (the shm
# sockets disappear): not a problem when it only happens right before exit.
SHUTDOWN_NOISE = re.compile(r"\[obs-gstreamer\].*(Failed to read from shmsrc|Internal data stream error)")
SHUTDOWN_WINDOW_S = 20

# obs-gstreamer rebuilds its own pipeline ~3 s after losing the shm feed and logs
# this when it does: a drop followed by it was a reconnect, not a lost camera.
FEED_DROP = re.compile(r"\[obs-gstreamer\] (.+?): (?:Failed to read from shmsrc|Internal data stream error)")
FEED_RESTART = re.compile(r"\[obs-gstreamer\] (.+?): Pipeline construction is invalid")


def _ts(line: str):
    m = re.match(r"^(\d\d):(\d\d):(\d\d)\.\d+: ", line)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else None


def scan_obs_log(text: str, session_ended: bool = False) -> list[dict]:
    """Known problems in an OBS log. session_ended: OBS has exited, so errors
    in its last seconds that only mean "the core went away" are dropped."""
    found: dict[str, dict] = {}
    other: dict[str, int] = {}
    lines = text.splitlines()
    end_ts = next((t for t in map(_ts, reversed(lines)) if t is not None), None)
    recovered: dict[str, bool] = {}           # obs-gstreamer source -> came back after its last drop
    for line in lines:
        msg = line.split(": ", 1)[1] if _ts(line) is not None else line
        if (m := FEED_RESTART.search(msg)):
            recovered[m.group(1)] = True
            continue
        if (m := FEED_DROP.search(msg)):
            recovered[m.group(1)] = False
        if session_ended and end_ts is not None and SHUTDOWN_NOISE.search(msg):
            t = _ts(line)
            if t is not None and (end_ts - t) % 86400 <= SHUTDOWN_WINDOW_S:
                continue
        if "MP: Failed to open media" in msg and "/data/highlights/" in msg:
            continue          # highlights player: the plugin empties its clip folder at every start
        matched = False
        for rx, sev, title, fix in LOG_PATTERNS:
            m = re.search(rx, msg)
            if not m:
                continue
            matched = True
            if sev == "pct":
                if float(m.group(2)) < 1:
                    break
                sev = "warn"
            t = title.format(m.group(0), *m.groups())
            e = found.setdefault(t, {"title": t, "severity": sev, "fix": fix, "count": 0, "last": ""})
            e["count"] += 1
            e["last"] = line.strip()
            break
        if not matched and re.search(r"\b(error|failed|fatal)\b", msg, re.I) and not LOG_BENIGN.search(msg):
            other[msg.strip()[:200]] = other.get(msg.strip()[:200], 0) + 1
    res = list(found.values())
    for e in res:                              # feed drops the source reconnected from: info only
        m = FEED_DROP.search(e["last"])
        if m and recovered.get(m.group(1)):
            e["severity"], e["fix"] = "info", ""
            e["title"] = (f"'{m.group(1)}' lost the camera feed when the core pipeline restarted and "
                          f"reconnected by itself")
    res = list({e["title"]: e for e in res}.values())   # shmsrc + stream-error lines = one event
    if other:
        res.append({"title": f"{sum(other.values())} other error line(s) in the OBS log", "severity": "info",
                    "fix": "", "count": sum(other.values()),
                    "last": "\n".join(f"{n}× {m}" for m, n in sorted(other.items(), key=lambda x: -x[1])[:8])})
    return res


@check("obs.log", CAT, "Problems in OBS's own log")
async def obs_log(ctx):
    r = relevance(ctx)
    if r:
        return r
    log = obs_latest_log()
    if log is None:
        return skip("No OBS log file")
    running = bool(pids_of("obs"))
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(log.stat().st_mtime))
    scope = "current OBS session" if running else f"last OBS session ({when}, OBS not running now)"
    found = await asyncio.to_thread(lambda: scan_obs_log(log.read_text(errors="replace"), not running))
    out = []
    for f in found:
        level = {"fail": fail, "warn": warn, "info": info}[f["severity"]]
        if not running and level is fail:
            level = warn
        kw = {"fix": f["fix"]} if level is not info else {}
        out.append(level(f"OBS log: {f['title']}" + (f" ({f['count']}×)" if f["count"] > 1 else ""),
                         f"{scope}; last: {f['last']}", **kw))
    return out or ok(f"No known problems in the {scope} log", str(log))

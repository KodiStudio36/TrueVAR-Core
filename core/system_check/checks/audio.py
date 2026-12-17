"""Audio: does sound really reach the stream?

  1. every OBS audio source points to an audio device that EXISTS on this
     machine (device ids differ per unit / USB port / serial number),
     the device is not muted at system level and something is plugged in;
  2. in OBS the source is not muted, the volume isn't ~0, it goes to the
     stream's audio track, and it is part of the scene that is on air;
  3. a live level measurement: is there an actual signal (not silence)?
"""
from __future__ import annotations

import array
import asyncio
import difflib
import json
import re
import time

from core.system_check.checks.obs import expected_obs, need_obs, obs_probe, relevance
from core.system_check.framework import act, check, fail, info, ok, skip, warn
from core.system_check.util import (pids_of, db, fmt_db, load_json, obs_collection_file, obs_profile_dir, obs_user_ini,
                                    parse_ini, run)

CAT = "Audio"
AUDIO_KINDS = {"pulse_input_capture", "pulse_output_capture", "alsa_input_capture", "jack_input_client"}
SILENCE_DB = -90.0     # digital silence: nothing connected / muted at the device
QUIET_DB = -60.0


# ---------------------------------------------------------------------- data

async def os_sources(ctx) -> list[dict] | Exception:
    async def factory():
        rc, out, err = await run(["pactl", "-f", "json", "list", "sources"], timeout=4)
        if rc != 0:
            raise RuntimeError(err.strip() or f"pactl exit {rc}")
        rc2, default, _ = await run(["pactl", "get-default-source"], timeout=2)
        srcs = json.loads(out)
        for s in srcs:
            s["_default"] = s.get("name") == default.strip()
        return srcs
    return await ctx.shared("pactl_sources", factory)


async def obs_audio_inputs(ctx) -> tuple[list[dict], str]:
    """[{name, kind, device_id}] of OBS's audio capture sources, and where it was read from."""
    probe = await obs_probe(ctx) if relevance(ctx) is None else None
    if probe is not None and not isinstance(probe, Exception):
        from core.system_check.checks.obs import _inputs_with_settings
        inputs = await _inputs_with_settings(probe)
        return ([{"name": i["inputName"], "kind": i.get("unversionedInputKind") or i["inputKind"],
                  "device_id": i["settings"].get("device_id", "default")}
                 for i in inputs if (i.get("unversionedInputKind") or i["inputKind"]) in AUDIO_KINDS],
                "running OBS")
    exp = expected_obs(ctx)
    f = obs_collection_file(exp["collection"]) if exp["collection"] else obs_collection_file()
    col = load_json(f) if f else None
    if not col:
        return [], "no OBS collection found"
    return ([{"name": s["name"], "kind": s["id"], "device_id": (s.get("settings") or {}).get("device_id", "default")}
             for s in col.get("sources", []) if s.get("id") in AUDIO_KINDS],
            f"collection file {f.name} (OBS not connected)")


async def capture_state(ctx, inputs: list[dict]) -> dict | None:
    """{input: {"state": ok|missing|not_capturing|wrong_device, ...}} from the
    OBS recording streams PulseAudio/PipeWire sees; None if OBS isn't running.
    (OBS's own meters can't tell: a dead input still reports silent levels.)"""
    if not pids_of("obs"):
        return None
    from core.infrastructure.obs_audio_guard import diagnose, pulse_snapshot

    async def factory():
        return diagnose(inputs, await asyncio.to_thread(pulse_snapshot))
    res = await ctx.shared("obs_capture_state", factory)
    return None if isinstance(res, Exception) else res


def _volume_pct(src: dict) -> int | None:
    try:
        vols = [int(str(v.get("value_percent", "0")).rstrip("%")) for v in (src.get("volume") or {}).values()]
        return max(vols) if vols else None
    except ValueError:
        return None


def _device_key(device_id: str) -> str:
    """'alsa_input.usb-KTMicro_KT_USB_Audio_2024-05-20-0000-0000-0000--00.mono-fallback'
    -> 'usb-ktmicro': bus + vendor, the part that stays the same when the same
    model is on another unit / USB port / has another serial."""
    core = device_id.split(".", 1)[1] if "." in device_id else device_id
    m = re.match(r"(usb|pci|bluez)-([A-Za-z0-9]+)", core)
    return f"{m.group(1)}-{m.group(2)}".lower() if m else ""


def similar_device(device_id: str, candidates: list[str]) -> list[str]:
    """Same bus + vendor first, else a close spelling (USB only: a PCI
    on-board card is never 'the same device' as a USB interface)."""
    key = _device_key(device_id)
    same = [c for c in candidates if key and _device_key(c) == key]
    if same:
        return same[:1]
    if key.startswith("usb-"):
        usb = [c for c in candidates if _device_key(c).startswith("usb-")]
        return difflib.get_close_matches(device_id, usb, n=1, cutoff=0.75)
    return []


def _is_mic(name: str) -> bool:
    return any(w in name.lower() for w in ("mic", "mikro", "comment", "voice"))


# ---------------------------------------------------------------------- checks

@check("audio.devices", CAT, "Audio devices (system level)")
async def devices(ctx):
    r = relevance(ctx)
    if r:
        return r
    srcs = await os_sources(ctx)
    if isinstance(srcs, Exception):
        return fail(f"Can't list audio devices: {srcs}", "", "Is PipeWire/PulseAudio running for this user?")
    inputs, origin = await obs_audio_inputs(ctx)
    real = [s for s in srcs if not s["name"].endswith(".monitor")]
    listing = "\n".join(f"{s['name']}  ({s.get('description', '')}, {s.get('state', '?')})" for s in real) or "none"
    if not inputs:
        return info(f"No audio capture sources in OBS ({origin})", f"Audio inputs on this machine:\n{listing}")
    by_name = {s["name"]: s for s in srcs}
    default = next((s for s in srcs if s.get("_default")), None)
    capture = await capture_state(ctx, inputs) or {}
    out = []
    for i in inputs:
        dev_id = i["device_id"]
        s = default if dev_id == "default" else by_name.get(dev_id)
        if s is None:
            guess = similar_device(dev_id, [x["name"] for x in real])
            out.append(fail(f"'{i['name']}': its audio device is NOT CONNECTED / not found",
                            f"OBS uses {dev_id}\nAudio inputs on this machine:\n{listing}",
                            ("Plug the device in. " if not guess else "") +
                            (f"Most likely the same device under another id: in OBS → '{i['name']}' → Properties → "
                             f"Device → choose '{by_name[guess[0]].get('description', guess[0])}'."
                             if guess else "Then pick it in OBS → right-click the source → Properties → Device."),
                            data={"device_id": dev_id, "suggestion": guess[0] if guess else None}))
            continue
        label = f"'{i['name']}' → {s.get('description') or s['name']}"
        port = next((p for p in s.get("ports", []) if p.get("name") == s.get("active_port")), None)
        vol = _volume_pct(s)
        if s.get("mute"):
            out.append(fail(f"{label}: MUTED at system level", "",
                            f"pactl set-source-mute {s['name']} 0   (or unmute it in pavucontrol)"))
        elif port and port.get("availability") == "not available":
            out.append(fail(f"{label}: nothing is plugged into '{port.get('description', port['name'])}'",
                            "The input jack reports no plug.", "Plug the microphone / cable into that input."))
        elif capture.get(i["name"], {}).get("state") in ("not_capturing", "wrong_device"):
            c = capture[i["name"]]
            how = ("OBS has no recording stream on it" if c["state"] == "not_capturing"
                   else f"OBS records this source from {c['actual']}")
            out.append(fail(f"{label}: connected, but OBS is NOT capturing from it",
                            f"{how} — the device was not ready when OBS opened it (or it was replugged). "
                            "The stream has no sound from this source.",
                            "Click Reconnect (= selecting another device in OBS and back). The core's audio "
                            "guard does this by itself within ~10 s while the livestream plugin runs.",
                            action=act("obs.rebind_audio", f"Reconnect '{i['name']}'", input=i["name"])))
        elif vol is not None and vol < 20:
            out.append(warn(f"{label}: system input volume only {vol} %", "",
                            f"pactl set-source-volume {s['name']} 100%"))
        else:
            out.append(ok(f"{label}: present", f"state {s.get('state')}, volume {vol} %"))
    return out


async def _reachable_sources(probe, scene: str, seen=None) -> dict[str, bool]:
    """source name -> enabled on the whole path from `scene` (nested scenes / groups followed)."""
    seen = seen if seen is not None else set()
    if scene in seen:
        return {}
    seen.add(scene)
    res: dict[str, bool] = {}
    items = (await probe.try_call("GetSceneItemList", sceneName=scene) or {}).get("sceneItems", [])
    for it in items:
        name, enabled = it["sourceName"], it.get("sceneItemEnabled", True)
        res[name] = res.get(name, False) or enabled
        nested = None
        if it.get("isGroup"):
            nested = (await probe.try_call("GetGroupSceneItemList", sceneName=name) or {}).get("sceneItems", [])
            for g in nested:
                res[g["sourceName"]] = res.get(g["sourceName"], False) or (enabled and g.get("sceneItemEnabled", True))
        elif it.get("sourceType") == "OBS_SOURCE_TYPE_SCENE" or it.get("inputKind") is None:
            for k, v in (await _reachable_sources(probe, name, seen)).items():
                res[k] = res.get(k, False) or (enabled and v)
    return res


def _stream_track() -> tuple[int, int]:
    """(stream audio track 1-6, recording tracks bitmask) from the OBS profile."""
    prof = obs_profile_dir()
    basic = parse_ini(prof / "basic.ini") if prof else {}
    if basic.get("Output", {}).get("Mode") == "Advanced":
        adv = basic.get("AdvOut", {})
        return int(adv.get("TrackIndex", 1) or 1), int(adv.get("RecTracks", 1) or 1)
    return 1, 1


@check("audio.obs_inputs", CAT, "Audio sources in OBS (mute, volume, track, on air)")
async def obs_inputs(ctx):
    probe, r = await need_obs(ctx, "OBS audio sources (mute, track, scene)")
    if r:
        return r
    inputs, _ = await obs_audio_inputs(ctx)
    if not inputs:
        return warn("OBS has no microphone / audio capture source", "The stream carries only the sources' own audio.")
    track, rec_mask = _stream_track()
    exp = expected_obs(ctx)
    program = (await probe.call("GetCurrentProgramScene")).get("currentProgramSceneName")
    main = exp["scenes"].get("main")
    reach_prog = await _reachable_sources(probe, program)
    reach_main = await _reachable_sources(probe, main) if main and main != program else reach_prog
    out = []
    for i in inputs:
        n = i["name"]
        mute = (await probe.try_call("GetInputMute", inputName=n) or {}).get("inputMuted")
        vol = (await probe.try_call("GetInputVolume", inputName=n) or {}).get("inputVolumeDb", 0.0)
        tracks = (await probe.try_call("GetInputAudioTracks", inputName=n) or {}).get("inputAudioTracks", {})
        bal = (await probe.try_call("GetInputAudioBalance", inputName=n) or {}).get("inputAudioBalance", 0.5)
        offs = (await probe.try_call("GetInputAudioSyncOffset", inputName=n) or {}).get("inputAudioSyncOffset", 0)
        problems = []
        if mute:
            problems.append(fail(f"'{n}' is MUTED in OBS", "The stream has no sound from it.",
                                 "Unmute it in the OBS audio mixer (button).",
                                 action=act("obs.unmute", f"Unmute '{n}'", input=n)))
        elif vol is not None and vol < -40:
            problems.append(warn(f"'{n}' volume in OBS is {vol:.0f} dB (practically silent)", "",
                                 "Raise its fader in the OBS audio mixer."))
        if tracks and not tracks.get(str(track), True):
            problems.append(fail(f"'{n}' is not on audio track {track}, which the STREAM uses",
                                 f"Tracks on: {', '.join(k for k, v in tracks.items() if v) or 'none'}",
                                 f"OBS → Edit → Advanced Audio Properties → tick track {track} for '{n}'.",
                                 action=act("obs.enable_track", f"Put '{n}' on track {track}", input=n, track=track)))
        if main and main in (exp["scenes"].values()) and not reach_main.get(n):
            problems.append(fail(f"'{n}' is NOT in the '{main}' scene (or is hidden there)",
                                 "Audio is only streamed from sources in the scene on air.",
                                 f"Add '{n}' (or the audio scene that contains it) to '{main}' and make it visible."))
        elif not reach_prog.get(n):
            problems.append(warn(f"'{n}' is not part of the scene on air now ('{program}')",
                                 "No sound from it while this scene is shown."))
        if bal is not None and (bal <= 0.05 or bal >= 0.95):
            problems.append(warn(f"'{n}' balance is fully {'left' if bal < 0.5 else 'right'}",
                                 "One stereo channel is silent.", "Advanced Audio Properties → Balance to center."))
        if offs and abs(offs) > 500:
            problems.append(info(f"'{n}' has an audio sync offset of {offs} ms"))
        out.extend(problems or [ok(f"'{n}': unmuted, {vol:.0f} dB, track {track}, in the scene on air")])
    return out


async def _parec_peak(device: str, seconds: float = 1.5) -> float | None:
    """Peak level (dBFS) recorded straight from a system audio device."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "parec", "-d", device, "--raw", "--format=s16le", "--channels=1", "--rate=16000",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return None
    buf = bytearray()
    end = time.monotonic() + seconds
    try:
        while time.monotonic() < end:
            try:
                chunk = await asyncio.wait_for(proc.stdout.read(8192), max(end - time.monotonic(), 0.05))
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            buf += chunk
    finally:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
    if len(buf) < 2000:
        return None
    samples = array.array("h", bytes(buf[: len(buf) // 2 * 2])[3200:])   # skip the first 0.1 s
    peak = max((abs(x) for x in samples), default=0)
    return db(peak / 32768)


@check("audio.levels", CAT, "Live audio signal (is there sound?)", timeout=12)
async def levels(ctx):
    r = relevance(ctx)
    if r:
        return r
    inputs, origin = await obs_audio_inputs(ctx)
    if not inputs:
        return skip("No audio sources to measure")
    probe = await obs_probe(ctx)
    measured: dict[str, dict] = {}
    how = ""
    srcs = await os_sources(ctx)
    present = {s["name"] for s in srcs} if not isinstance(srcs, Exception) else None
    if present is not None:
        for i in inputs:
            if i["device_id"] != "default" and i["device_id"] not in present:
                measured[i["name"]] = "missing"
    if not isinstance(probe, Exception):
        meters = await probe.sample_meters(3.0)
        how = "OBS audio meters, 3 s, before the OBS fader"
        capture = await capture_state(ctx, inputs) or {}
        for i in inputs:
            if measured.get(i["name"]) == "missing":
                continue
            if capture.get(i["name"], {}).get("state") in ("not_capturing", "wrong_device"):
                measured[i["name"]] = "not_capturing"
                continue
            m = meters.get(i["name"])
            measured[i["name"]] = None if not m or not m["samples"] else {
                "peak_db": db(m["input_peak"]), "channels": [db(c) for c in m["channels"]]}
    else:
        how = "recorded directly from the device, 1.5 s (OBS not connected)"

        async def one(i):
            if measured.get(i["name"]) == "missing":
                return i["name"], "missing"
            pk = await _parec_peak(i["device_id"] if i["device_id"] != "default" else "@DEFAULT_SOURCE@")
            return i["name"], None if pk is None else {"peak_db": pk, "channels": []}
        for name, v in await asyncio.gather(*(one(i) for i in inputs)):
            measured[name] = v
    out = []
    for i in inputs:
        n, m = i["name"], measured.get(i["name"])
        if m == "missing":
            out.append(skip(f"'{n}': device missing — not measured (see 'Audio devices')"))
            continue
        if m == "not_capturing":
            out.append(skip(f"'{n}': OBS is not capturing it — not measured (see 'Audio devices')"))
            continue
        if m is None:
            out.append(warn(f"'{n}': NO audio data at all from this source", how,
                            "OBS can't capture the device (missing / busy / wrong format) — see 'Audio devices'."))
            continue
        pk = m["peak_db"]
        detail = f"peak {fmt_db(pk)} ({how})"
        if pk <= SILENCE_DB:
            lvl = fail if _is_mic(n) else warn
            out.append(lvl(f"'{n}': DEAD SILENCE — no signal at all", detail,
                           "Microphone switched off / its cable unplugged / muted on the mixer or the interface, "
                           "or the wrong input of the audio interface." if _is_mic(n) else
                           "No sound on this input: is the cable plugged in and is the source (e.g. scoreboard PC) "
                           "actually playing sound?"))
        elif pk < QUIET_DB:
            out.append(warn(f"'{n}': very quiet ({fmt_db(pk)})", detail,
                            "Gain too low on the device / interface, or only background noise (nobody speaking)."))
        elif pk > -0.5:
            out.append(warn(f"'{n}': CLIPPING (peak {fmt_db(pk)})", detail, "Lower the gain on the device / interface."))
        else:
            chans = m["channels"]
            if len(chans) == 2 and min(chans) <= SILENCE_DB < max(chans):
                out.append(info(f"'{n}': signal on one stereo channel only ({'left' if chans[0] > chans[1] else 'right'})",
                                detail + " — a mono mic on a stereo input: the stream has it on one side only "
                                         "unless the source is set to mono (Advanced Audio Properties → Mono)."))
            else:
                out.append(ok(f"'{n}': signal present", detail))
    return out


@check("audio.sync", CAT, "Audio / video sync calibration")
async def sync(ctx):
    r = relevance(ctx)
    if r:
        return r
    from plugins.core.av_calibration.plugin import load_state
    st = load_state()
    how = "TrueVAR PE → tournament → court → A/V sync (phone in front of the main camera, next to the mic)."
    if st.get("offset_ms") is None:
        return warn("A/V sync was never calibrated on this unit",
                    "The audio offsets in OBS are whatever the scene collection came with.", how)
    when = st.get("calibrated_at", "?").replace("T", " ")
    probe = await obs_probe(ctx)
    if isinstance(probe, Exception):
        return info(f"Calibrated audio offset {st['offset_ms']} ms ({when})", "OBS not connected: not compared.")
    inputs, _ = await obs_audio_inputs(ctx)
    off = {}
    for i in inputs:
        if i["kind"] == "pulse_input_capture":
            v = await probe.try_call("GetInputAudioSyncOffset", inputName=i["name"]) or {}
            off[i["name"]] = v.get("inputAudioSyncOffset", 0)
    wrong = {n: v for n, v in off.items() if v != st["offset_ms"]}
    if wrong:
        return warn(f"Audio offset in OBS differs from this unit's calibration ({st['offset_ms']} ms, {when})",
                    ", ".join(f"'{n}': {v} ms" for n, v in wrong.items()),
                    "Restart the livestream extension (the offset is re-applied when OBS starts), or calibrate again: "
                    + how)
    return ok(f"Audio offset {st['offset_ms']} ms = calibration of {when}",
              f"measured delay {st.get('delay_ms')} ms ({st.get('quality')})")

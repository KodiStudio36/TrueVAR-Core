"""Fixes the operator can start with a button next to a finding. Each does
one small, safe thing and returns a message for the dashboard."""
from core.system_check.checks.obs import obs_probe
from core.system_check.framework import action
from core.system_check.obs_probe import OBSProbeError


async def _obs(ctx):
    probe = await obs_probe(ctx)
    if isinstance(probe, Exception):
        raise RuntimeError(f"OBS not reachable: {probe}")
    return probe


@action("obs.refresh_overlays")
async def refresh_overlays(ctx, args):
    lp = ctx.plugin("LivestreamCorePlugin")
    guard = getattr(lp, "cache_guard", None) if lp else None
    if guard is not None and guard.obs.connected:
        names = await guard.refresh("system check")
    else:
        from core.system_check.checks.obs import _inputs_with_settings, _is_local
        probe = await _obs(ctx)
        names = []
        for i in await _inputs_with_settings(probe):
            st = i["settings"]
            if (i.get("unversionedInputKind") or i["inputKind"]) == "browser_source" and \
                    not st.get("is_local_file") and _is_local(st.get("url", "")):
                if await probe.try_call("PressInputPropertiesButton", inputName=i["inputName"],
                                        propertyName="refreshnocache") is not None:
                    names.append(i["inputName"])
    return f"Reloaded without cache: {', '.join(names) or 'no overlay sources found'}"


@action("obs.unmute")
async def unmute(ctx, args):
    probe = await _obs(ctx)
    await probe.call("SetInputMute", inputName=args["input"], inputMuted=False)
    return f"'{args['input']}' unmuted"


@action("obs.rebind_audio")
async def rebind_audio(ctx, args):
    """Same as selecting another device in OBS and back: OBS reopens the device."""
    import asyncio
    from core.infrastructure.obs_audio_guard import pulse_snapshot, toggle_target
    probe = await _obs(ctx)
    name = args["input"]
    dev = (await probe.call("GetInputSettings", inputName=name)).get("inputSettings", {}).get("device_id", "default")
    snap = await asyncio.to_thread(pulse_snapshot)
    await probe.call("SetInputSettings", inputName=name, inputSettings={"device_id": toggle_target(dev, snap)}, overlay=True)
    await asyncio.sleep(0.4)
    await probe.call("SetInputSettings", inputName=name, inputSettings={"device_id": dev}, overlay=True)
    await asyncio.sleep(1.0)
    from core.infrastructure.obs_audio_guard import diagnose
    state = diagnose([{"name": name, "device_id": dev}], await asyncio.to_thread(pulse_snapshot))[name]["state"]
    if state != "ok":
        raise RuntimeError(f"OBS still does not capture '{name}' ({state}) — replug the device or restart OBS")
    return f"'{name}' reconnected — OBS captures from the device again"


@action("obs.enable_track")
async def enable_track(ctx, args):
    probe = await _obs(ctx)
    await probe.call("SetInputAudioTracks", inputName=args["input"], inputAudioTracks={str(args["track"]): True})
    return f"'{args['input']}' now on audio track {args['track']}"


@action("obs.start_replay_buffer")
async def start_replay_buffer(ctx, args):
    probe = await _obs(ctx)
    await probe.call("StartReplayBuffer")
    return "Replay buffer started"


@action("obs.studio_mode_off")
async def studio_mode_off(ctx, args):
    probe = await _obs(ctx)
    await probe.call("SetStudioModeEnabled", studioModeEnabled=False)
    return "Studio Mode turned off"


@action("plugin.restart")
async def restart_plugin(ctx, args):
    if ctx.orchestrator is None:
        raise RuntimeError("Core not running")
    await ctx.orchestrator.restart_plugin(args["name"])
    return f"Plugin '{args['name']}' restarted"


__all__ = ["OBSProbeError"]

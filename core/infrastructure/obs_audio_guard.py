"""Keeps OBS's audio inputs actually capturing from their devices.

OBS's PulseAudio input (also used on PipeWire) opens its device ONCE, when
the source is created / its device changes. If the device is not ready at
that moment (USB audio still initializing when OBS starts, replugged
during the session, PipeWire restarted) OBS logs "pulse-input: An error
occurred while getting the source info!" and never retries: the source
stays silent although the microphone is selected and connected. Setting the
same device again does nothing; only switching to another device and back
makes OBS reopen it — which is what the operator had to do by hand.

The guard checks, right after every OBS connection and then every
CHECK_INTERVAL_S, that every OBS audio input whose device exists has an
OBS recording stream on that device (pactl source-outputs: application
"OBS", media.name = the source's name). If not, it does that device switch.
The volume meters can't tell: OBS reports (silent) levels for dead inputs too.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from typing import Optional

from core.log_hub import log_hub

AUDIO_KINDS = ("pulse_input_capture", "pulse_output_capture")
CHECK_INTERVAL_S = 10.0
AFTER_CONNECT_S = 3.0
RETRY_BACKOFF_S = (0, 20, 60, 300)      # wait before the 1st, 2nd, 3rd, later rebind of one input


# ---------------------------------------------------------------------- pulse snapshot (pure data)

@dataclass
class PulseSnapshot:
    sources: dict[int, str] = field(default_factory=dict)       # index -> name (monitors included)
    default_source: str = ""
    streams: list[dict] = field(default_factory=list)          # OBS recording streams: {"name", "source"}

    @property
    def source_names(self) -> set[str]:
        return set(self.sources.values())


def _pactl_json(*args) -> list:
    out = subprocess.run(["pactl", "-f", "json", *args], capture_output=True, text=True, timeout=4)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or f"pactl {' '.join(args)} failed")
    return json.loads(out.stdout or "[]")


def _obs_pids() -> set[str]:
    pids = set()
    for e in os.listdir("/proc"):
        if e.isdigit():
            try:
                with open(f"/proc/{e}/comm") as f:
                    if f.read().strip() == "obs":
                        pids.add(e)
            except OSError:
                pass
    return pids


def pulse_snapshot() -> PulseSnapshot:
    """Audio sources and OBS's recording streams, from PulseAudio / pipewire-pulse."""
    sources = {s["index"]: s["name"] for s in _pactl_json("list", "sources")}
    default = subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True,
                             timeout=3).stdout.strip()
    pids = _obs_pids()
    streams = []
    for o in _pactl_json("list", "source-outputs"):
        p = o.get("properties", {})
        if p.get("application.process.id") in pids or p.get("application.name") == "OBS":
            streams.append({"name": p.get("media.name", ""), "source": sources.get(o.get("source"), "")})
    return PulseSnapshot(sources, default, streams)


def diagnose(inputs: list[dict], snap: PulseSnapshot) -> dict[str, dict]:
    """inputs: [{"name", "device_id"}] -> {name: {"state", "device", "actual"}}
        ok            OBS records from the device
        missing       the device is not connected (nothing to fix here)
        not_capturing device connected, OBS has no stream on it   -> rebind
        wrong_device  OBS records this source from another device -> rebind
    """
    res = {}
    for i in inputs:
        dev = i.get("device_id") or "default"
        target = snap.default_source if dev == "default" else dev
        own = [s for s in snap.streams if s["name"] == i["name"]]
        if target not in snap.source_names:
            res[i["name"]] = {"state": "missing", "device": target, "actual": None}
        elif any(s["source"] == target for s in own) or \
                (not own and any(s["source"] == target for s in snap.streams)):
            res[i["name"]] = {"state": "ok", "device": target, "actual": target}
        elif own:
            res[i["name"]] = {"state": "wrong_device", "device": target, "actual": own[0]["source"]}
        else:
            res[i["name"]] = {"state": "not_capturing", "device": target, "actual": None}
    return res


# ---------------------------------------------------------------------- OBS side (sync, run in a thread)

def obs_audio_inputs(obs) -> list[dict]:
    """[{"name", "device_id"}] of OBS's PulseAudio inputs (enabled ones)."""
    res = []
    for kind in AUDIO_KINDS:
        for i in (obs.try_call("GetInputList", inputKind=kind) or {}).get("inputs", []):
            st = (obs.try_call("GetInputSettings", inputName=i["inputName"]) or {}).get("inputSettings", {})
            res.append({"name": i["inputName"], "device_id": st.get("device_id", "default")})
    return res


def rebind(obs, name: str, device_id: str, other: str, pause_s: float = 0.4) -> None:
    """Switch the input to `other` and back to `device_id`: OBS reopens the device
    only when device_id changes (re-setting the same value does nothing)."""
    obs.call("SetInputSettings", inputName=name, inputSettings={"device_id": other}, overlay=True)
    time.sleep(pause_s)
    obs.call("SetInputSettings", inputName=name, inputSettings={"device_id": device_id}, overlay=True)


def toggle_target(device_id: str, snap: PulseSnapshot) -> str:
    """A device_id different from `device_id` to switch through."""
    if device_id != "default":
        return "default"
    return snap.default_source or next(iter(snap.source_names), "default")


# ---------------------------------------------------------------------- guard

class OBSAudioGuard:
    def __init__(self, obs, logger, interval_s: float = CHECK_INTERVAL_S,
                 after_connect_s: float = AFTER_CONNECT_S, snapshot=pulse_snapshot,
                 switch_pause_s: float = 0.4, settle_s: float = 1.0):
        self.obs = obs
        self.logger = logger
        self.interval_s = interval_s
        self.after_connect_s = after_connect_s
        self._snapshot = snapshot
        self.switch_pause_s = switch_pause_s      # between "other device" and "back"
        self.settle_s = settle_s                  # before checking that OBS reopened it
        self._task: Optional[asyncio.Task] = None
        self._attempts: dict[str, list[float]] = {}     # input -> rebind times (current problem)
        self._reported: dict[str, str] = {}             # input -> last state written to the log
        self.last: dict[str, dict] = {}                 # latest diagnosis (system check / API)

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self):
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _run(self):
        seen_client = None
        while True:
            try:
                client = self.obs.client if self.obs.connected else None
                if client is None:
                    await asyncio.sleep(1.0)
                    continue
                if client is not seen_client:                 # new OBS (start / restart)
                    seen_client = client
                    self._attempts.clear()
                    self._reported.clear()
                    await asyncio.sleep(self.after_connect_s)
                await self.check_and_fix()
                await asyncio.sleep(self.interval_s)
            except asyncio.CancelledError:
                raise
            except Exception as exc:                          # never let the guard die
                self.logger.error("OBS audio guard failed", exception=exc)
                await asyncio.sleep(self.interval_s)

    async def check_and_fix(self) -> dict[str, dict]:
        """One pass: diagnose every input, rebind the broken ones (with backoff),
        then diagnose again. Returns the final diagnosis."""
        inputs = await asyncio.to_thread(obs_audio_inputs, self.obs)
        if not inputs:
            self.last = {}
            return {}
        snap = await asyncio.to_thread(self._snapshot)
        diag = diagnose(inputs, snap)
        rebound: set[str] = set()
        now = time.monotonic()
        for i in inputs:
            d = diag[i["name"]]
            if d["state"] not in ("not_capturing", "wrong_device"):
                self._attempts.pop(i["name"], None)
                continue
            tries = self._attempts.setdefault(i["name"], [])
            wait = RETRY_BACKOFF_S[min(len(tries), len(RETRY_BACKOFF_S) - 1)]
            if tries and now - tries[-1] < wait:
                continue
            tries.append(now)
            why = ("OBS is not capturing from it" if d["state"] == "not_capturing"
                   else f"OBS records it from {d['actual']}")
            log_hub.push("audio", f"'{i['name']}': device {d['device']} is connected but {why} — "
                                  f"reconnecting (attempt {len(tries)})", level="warning")
            try:
                await asyncio.to_thread(rebind, self.obs, i["name"], i["device_id"],
                                        toggle_target(i["device_id"], snap), self.switch_pause_s)
                rebound.add(i["name"])
            except Exception as exc:
                log_hub.push("audio", f"'{i['name']}': reconnect failed: {exc}", level="error")
        if rebound:
            await asyncio.sleep(self.settle_s)
            snap = await asyncio.to_thread(self._snapshot)
            diag = diagnose(inputs, snap)
        self._report(diag, rebound)
        for name, d in diag.items():          # fixed: a later drop-out is retried at once again
            if d["state"] == "ok":
                self._attempts.pop(name, None)
        self.last = diag
        return diag

    def _report(self, diag: dict[str, dict], rebound: set[str]):
        """Log state changes only (not every pass)."""
        for name, d in diag.items():
            tries = len(self._attempts.get(name, []))
            key = d["state"] if d["state"] in ("ok", "missing") else ("stuck" if tries >= 3 else "fixing")
            prev = self._reported.get(name)
            if key == "ok" and name in rebound:
                log_hub.push("audio", f"'{name}': reconnected — OBS captures from {d['device']} again")
            if key == prev:
                continue
            self._reported[name] = key
            if key == "ok" and prev in ("missing", "stuck") and name not in rebound:
                log_hub.push("audio", f"'{name}': capturing from {d['device']} again")
            elif key == "missing":
                log_hub.push("audio", f"'{name}': audio device {d['device']} is NOT connected — "
                                      f"it is reconnected automatically when it appears", level="error")
            elif key == "stuck":
                log_hub.push("audio", f"'{name}': OBS still does not capture from {d['device']} after "
                                      f"{tries} reconnects — replug the device / restart OBS", level="error")

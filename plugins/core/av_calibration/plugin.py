"""A/V sync calibration with the operator's phone (TrueVAR PE).

The phone, held in front of the main camera next to the microphone, flashes
its screen and beeps at the same instants (analysis.PATTERN_MS). OBS's own
output is recorded (replay buffer, or a short recording), the flashes are
found in the picture and the beeps in the sound: the difference is how
much the audio must be delayed. Measured on what really goes out on stream
(camera + network + decoding + OBS + audio interface), on this unit.

Phone and core never talk directly — both only need internet. Realtime
Database, /tournaments/{tid}/courts/{court}/av_calibration/:
    (the court's station — OperatorLinkPlugin, …/station, written when it
     changes — carries this plugin's part: obs, streaming, replay_buffer, scene, inputs + offsets,
     busy, calibrated)
    request   app:  {id, pattern_ms, flash_ms, tone_hz, tone_ms, by, at}
    status    core: {id, state, message, at}
              accepted → ready (play now) → analyzing → done | error;
              applied after an apply
    played    app:  {id}  the pattern has been played
    result    core: {id, delay_ms, quality, current_offset_ms, proposed_offset_ms,
                     inputs, audio, video, message}
    apply     app:  {id, offset_ms}  set this offset on OBS's audio inputs
Operators may already read/write tournaments/$tid/courts/$court (RTDB rules),
so no rule change is needed. The calibrated offset is also kept in
data/av_calibration.json and re-applied every time OBS starts.
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.log_hub import log_hub
from plugins.base_plugin import BasePlugin, PluginState
from plugins.core.av_calibration import analysis
from plugins.core.av_calibration.settings import AVCalibrationSettings

STATE_FILE = Path(__file__).resolve().parents[3] / "data" / "av_calibration.json"   # this unit's offset
AUDIO_KINDS = ("pulse_input_capture",)            # microphones / interfaces (not desktop audio)
OBS_OFFSET_RANGE_MS = (-950, 20000)               # what OBS accepts
POLL_S = 1.0
REQUEST_MAX_AGE_S = 120


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def proposed_offset(current_ms: int, delay_ms: float) -> int:
    """New sync offset: the picture is delay_ms later than the sound → delay the sound that much more."""
    lo, hi = OBS_OFFSET_RANGE_MS
    return int(max(lo, min(hi, round(current_ms + delay_ms))))


class _AnalyzeBody(BaseModel):
    path: str
    pattern_ms: Optional[list[int]] = None


class AVCalibrationPlugin(BasePlugin):
    dependencies = ["LivestreamCorePlugin", "OperatorLinkPlugin"]

    def __init__(self, core_context: dict, logger):
        super().__init__(core_context, logger)
        self._task: Optional[asyncio.Task] = None
        self._busy: Optional[str] = None           # request id being worked on
        self._seen: set[str] = set()
        self._applied: set[str] = set()
        self._last_result: Optional[dict] = None
        self._obs_client = None

    @property
    def name(self) -> str: return "AV Calibration"

    @property
    def requires_internet(self) -> bool: return True

    @property
    def settings_schema(self): return AVCalibrationSettings

    # ------------------------------------------------------------------ helpers

    def _settings(self) -> AVCalibrationSettings:
        return self.core_context["settings_manager"].get_settings(self.name)

    @property
    def obs(self):
        return self.core_context.get("obs_adapter")

    def _ref(self, path: str = ""):
        t, court = self.core_context.get("tournament"), self.core_context.get("court_id")
        full = f"tournaments/{t.id}/courts/{court}/av_calibration" + (f"/{path}" if path else "")
        db = self.core_context["db"]
        if hasattr(type(db), "rtdb_reference"):
            return db.rtdb_reference(full)
        from firebase_admin import db as rtdb
        return rtdb.reference(full, app=getattr(db, "app", None))

    async def _rtdb(self, fn):
        return await asyncio.to_thread(fn)

    async def _obs_call(self, request: str, **data):
        return await asyncio.to_thread(self.obs.call, request, **data)

    async def _obs_try(self, request: str, **data):
        return await asyncio.to_thread(self.obs.try_call, request, **data)

    async def _publish_state(self, rid: str, state: str, message: str = "", **extra):
        log_hub.push("audio", f"A/V calibration: {state}{' — ' + message if message else ''}",
                     level="error" if state == "error" else "info")
        await self._rtdb(lambda: self._ref("status").set(
            {"id": rid, "state": state, "message": message, "at": {".sv": "timestamp"}, **extra}))

    async def _audio_inputs(self) -> dict[str, int]:
        """OBS microphone / audio-interface inputs -> current sync offset (ms)."""
        out = {}
        for kind in AUDIO_KINDS:
            lst = (await self._obs_try("GetInputList", inputKind=kind) or {}).get("inputs", [])
            for i in lst:
                off = await self._obs_try("GetInputAudioSyncOffset", inputName=i["inputName"]) or {}
                out[i["inputName"]] = int(off.get("inputAudioSyncOffset", 0))
        return out

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        t, court = self.core_context.get("tournament"), self.core_context.get("court_id")
        if t is None or not court:
            self.set_status(PluginState.WAITING, "No tournament / court: calibration needs the online mode")
            return
        self.core_context["av_calibration"] = self
        # requests left over from before this start are never run
        node = await self._rtdb(lambda: self._ref().get()) or {}
        for key in ("request", "apply"):
            rid = (node.get(key) or {}).get("id")
            if rid:
                (self._seen if key == "request" else self._applied).add(rid)
        self.core_context.setdefault("station_providers", {})["av_calibration"] = self.station_info
        self._task = asyncio.create_task(self._run())
        self._station_changed()
        self.set_status(PluginState.ACTIVE, "Waiting for TrueVAR PE")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self.core_context.get("station_providers", {}).pop("av_calibration", None)

    async def on_settings_changed(self, new_settings) -> None:
        pass                                    # read on every use

    # ------------------------------------------------------------------ loop

    async def _run(self):
        while True:
            try:
                await asyncio.sleep(POLL_S)
                await self._reapply_on_new_obs()
                if not self._settings().enabled or self._busy:
                    continue
                node = await self._rtdb(lambda: self._ref().get()) or {}
                apply = node.get("apply") or {}
                if apply.get("id") and apply["id"] not in self._applied:
                    self._applied.add(apply["id"])
                    await self._apply(apply)
                req = node.get("request") or {}
                if req.get("id") and req["id"] not in self._seen:
                    self._seen.add(req["id"])
                    age = time.time() - (req.get("at") or 0) / 1000
                    if age > REQUEST_MAX_AGE_S:
                        continue
                    self._busy = req["id"]
                    self._station_changed()
                    asyncio.create_task(self._calibrate_guarded(req))
            except asyncio.CancelledError:
                raise
            except Exception as exc:                # never let the loop die (network blips)
                self.logger.warning("A/V calibration loop error", error=str(exc))
                await asyncio.sleep(5)

    async def station_info(self) -> dict:
        """This plugin's part of the court station (OperatorLinkPlugin publishes it)."""
        obs = self.obs
        connected = bool(obs and obs.connected)
        info = {"obs": connected, "busy": bool(self._busy), "calibrated": load_state() or None}
        if connected:
            stream = await self._obs_try("GetStreamStatus") or {}
            rb = await self._obs_try("GetReplayBufferStatus") or {}
            scene = await self._obs_try("GetCurrentProgramScene") or {}
            info.update(streaming=bool(stream.get("outputActive")), replay_buffer=bool(rb.get("outputActive")),
                        scene=scene.get("currentProgramSceneName"), inputs=await self._audio_inputs())
        return info

    def _station_changed(self):
        link = self.core_context.get("operator_link")
        if link is not None:
            link.publish_soon()

    # ------------------------------------------------------------------ calibration

    async def _calibrate_guarded(self, req: dict):
        rid = req["id"]
        try:
            await self._calibrate(req)
        except Exception as exc:
            self.logger.error("A/V calibration failed", exception=exc)
            try:
                await self._publish_state(rid, "error", str(exc))
            except Exception:
                pass
        finally:
            self._busy = None
            self._station_changed()

    async def _calibrate(self, req: dict):
        rid = req["id"]
        s = self._settings()
        if not (self.obs and self.obs.connected):
            raise RuntimeError("OBS is not running / not connected on this TrueVAR")
        await self._publish_state(rid, "accepted", "Preparing OBS")
        inputs = await self._audio_inputs()
        if not inputs:
            raise RuntimeError("OBS has no microphone / audio input to calibrate")

        rb = await self._obs_try("GetReplayBufferStatus")
        method = None
        if rb and rb.get("outputActive"):
            method = "replay_buffer"
        else:
            rec = await self._obs_try("GetRecordStatus") or {}
            if rec.get("outputActive"):
                raise RuntimeError("OBS is already recording — stop that recording first")
            await self._obs_call("StartRecord")
            method = "recording"
        try:
            await asyncio.sleep(1.0)              # a little dark lead-in before the pattern
            await self._publish_state(rid, "ready", "Play the pattern now", method=method,
                               max_delay_ms=int(s.max_delay_s * 1000))
            played = await self._wait_played(rid, s.played_timeout_s)
            if not played:
                raise RuntimeError("The phone did not finish the pattern in time")
            await self._publish_state(rid, "analyzing", "Recording the delayed picture…")
            await asyncio.sleep(s.max_delay_s + 0.5)
            path = await self._save(method)
        except BaseException:
            if method == "recording":
                await self._obs_try("StopRecord")
            raise
        try:
            await self._publish_state(rid, "analyzing", "Finding the flashes and beeps…")
            m = await asyncio.to_thread(
                analysis.analyze_file, path, req.get("pattern_ms") or analysis.PATTERN_MS,
                int(req.get("flash_ms") or analysis.FLASH_MS), float(req.get("tone_hz") or analysis.TONE_HZ),
                int(req.get("tone_ms") or analysis.TONE_MS))
        finally:
            Path(path).unlink(missing_ok=True)

        current = Counter(inputs.values()).most_common(1)[0][0]
        result = {"id": rid, "at": {".sv": "timestamp"}, "quality": m.quality, "message": m.message,
                  "delay_ms": m.delay_ms, "current_offset_ms": current, "inputs": inputs,
                  "proposed_offset_ms": None if m.delay_ms is None else proposed_offset(current, m.delay_ms),
                  "audio": _track(m.audio), "video": _track(m.video), "method": method}
        result = _jsonable(result)
        self._last_result = result
        await self._rtdb(lambda: self._ref("result").set(result))
        if m.quality == "failed":
            await self._publish_state(rid, "error", m.message)
        else:
            await self._publish_state(rid, "done", m.message)
            log_hub.push("audio", f"A/V calibration: {m.message} → proposed audio offset "
                                  f"{result['proposed_offset_ms']} ms (now {current} ms, {m.quality})")

    async def _wait_played(self, rid: str, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            await asyncio.sleep(0.5)
            played = await self._rtdb(lambda: self._ref("played").get()) or {}
            if played.get("id") == rid:
                return True
            req = await self._rtdb(lambda: self._ref("request").get()) or {}
            if req.get("id") != rid:              # cancelled / replaced on the phone
                return False
        return False

    async def _save(self, method: str) -> str:
        if method == "recording":
            out = await self._obs_call("StopRecord")
            path = out.get("outputPath")
            for _ in range(40):                   # OBS finishes the file
                if path and Path(path).exists():
                    await asyncio.sleep(0.5)
                    return path
                await asyncio.sleep(0.25)
            raise RuntimeError("OBS did not write the recording")
        before = (await self._obs_try("GetLastReplayBufferReplay") or {}).get("savedReplayPath")
        await self._obs_call("SaveReplayBuffer")
        end = time.monotonic() + 15
        while time.monotonic() < end:
            await asyncio.sleep(0.25)
            path = (await self._obs_try("GetLastReplayBufferReplay") or {}).get("savedReplayPath")
            if path and path != before and Path(path).exists():
                await asyncio.sleep(0.5)
                return path
        raise RuntimeError("OBS did not save the replay buffer")

    # ------------------------------------------------------------------ apply

    async def _apply(self, apply: dict):
        rid = apply["id"]
        try:
            offset = int(apply["offset_ms"])
            lo, hi = OBS_OFFSET_RANGE_MS
            if not lo <= offset <= hi:
                raise ValueError(f"offset {offset} ms is outside what OBS accepts ({lo}…{hi} ms)")
            before = await self.apply_offset(offset)
            result = self._last_result if self._last_result and self._last_result.get("id") == rid else {}
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(json.dumps({
                "offset_ms": offset, "delay_ms": result.get("delay_ms"), "quality": result.get("quality"),
                "calibrated_at": datetime.now().isoformat(timespec="seconds"), "by": apply.get("by"),
            }, indent=2))
            await self._publish_state(rid, "applied", f"Audio offset {offset} ms set on {', '.join(before) or 'no inputs'}",
                               before=before)
            self._station_changed()
        except Exception as exc:
            await self._publish_state(rid, "error", f"Could not apply: {exc}")

    async def apply_offset(self, offset_ms: int) -> dict[str, int]:
        """Sets offset_ms on every OBS microphone / audio-interface input; returns the previous offsets."""
        if not (self.obs and self.obs.connected):
            raise RuntimeError("OBS is not connected")
        before = await self._audio_inputs()
        for name in before:
            await self._obs_call("SetInputAudioSyncOffset", inputName=name, inputAudioSyncOffset=int(offset_ms))
        log_hub.push("audio", f"Audio sync offset {offset_ms} ms set on {', '.join(before)} "
                              f"(was {', '.join(f'{v} ms' for v in before.values())})")
        return before

    async def _reapply_on_new_obs(self):
        """A new OBS (start / restart): give its inputs this unit's calibrated offset."""
        obs = self.obs
        client = obs.client if obs and obs.connected else None
        if client is None or client is self._obs_client:
            return
        self._obs_client = client
        st = load_state()
        if not (self._settings().reapply_on_start and st.get("offset_ms") is not None):
            return
        await asyncio.sleep(3.0)
        inputs = await self._audio_inputs()
        if any(v != st["offset_ms"] for v in inputs.values()):
            await self.apply_offset(st["offset_ms"])

    # ------------------------------------------------------------------ API

    def get_router(self) -> APIRouter:
        router = APIRouter(prefix="/api/av-calibration", tags=["A/V Calibration"])

        @router.get("/status", summary="Calibrated offset of this unit, last result, busy")
        async def status():
            return {"calibrated": load_state() or None, "last_result": self._last_result, "busy": self._busy}

        @router.post("/analyze", summary="Debug: analyze a recording file (pattern played into it)")
        async def analyze(body: _AnalyzeBody):
            try:
                m = await asyncio.to_thread(analysis.analyze_file, body.path, body.pattern_ms)
            except analysis.AnalysisError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            return _jsonable(m.to_dict())

        return router


def _jsonable(obj):
    """numpy numbers -> plain JSON numbers (Firebase can't encode numpy)."""
    return json.loads(json.dumps(obj, default=float))


def _track(t: analysis.TrackResult) -> dict:
    return {"found": t.found, "pulses": t.pulses, "total": t.total, "spread_ms": t.spread_ms,
            "contrast": t.contrast, "problem": t.problem}

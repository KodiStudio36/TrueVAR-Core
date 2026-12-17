"""End-to-end demo of the Highlights PLUGIN (not the prototype) in real OBS.

Runs the production code paths together, against a throw-away copy of the
stream's OBS setup where the camera is the test video:
    real OBSAdapter (replay buffer enabled in the profile before OBS starts)
    real universal ScoreboardListener on UDP, fed by the scoreboard emulator in
        step with the video
    HighlightsEngine + TkStrikeStreamAutomation (the livestream flows)
    a small web server on :8000 for the overlay pages + socket.io

Script (match 248, round 2 of the test video):
    head kicks 72.8 / 192.8 / 207.3+208.6 / 237.0 → clips
    256.6 round ends → 45 s break: results, round highlights, stinger back 2 s
          before the break clock ends
    304   winner → winner, stats, match highlights best first
    345   next fight loaded → highlights interrupted, stinger back to main

    python -m scripts.highlights_prototype.plugin_demo [--video PATH] [--fast-slowmo]

Your OBS profile / scene collection selection is restored when it ends.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import shutil
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path

import socketio
import uvicorn
from fastapi import FastAPI

from core.adapters.obs_adapter import OBSAdapter
from core.domain.ports.overlay_broadcaster_port import OverlayBroadcaster
from core.event_bus import EventBus
from core.infrastructure.no_cache_static_files import NoCacheStaticFiles
from plugins.tkstrike.highlights.engine import HighlightsEngine
from plugins.tkstrike.highlights.settings import HighlightsSettings
from plugins.tkstrike.listener.universal.listener import ScoreboardListener
from plugins.tkstrike.livestream_extension.automation import TkStrikeStreamAutomation
from plugins.tkstrike.livestream_extension.settings import TkStrikeSettings
from scripts.highlights_prototype import obs_control as oc
from scripts.highlights_prototype import sender as snd
from scripts.highlights_prototype import timeline_147
from scripts.highlights_prototype.timeline import CLOCK_STOPS, TIMELINE

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent / "output" / "plugin_demo"
OBS_DIR = Path.home() / ".config" / "obs-studio"
NAME, DIR_NAME = "TrueVAR HL Demo", "TrueVAR_HL_Demo"
SAVED = OUT / "previous_selection.json"
DEFAULT_VIDEO = Path.home() / "Downloads" / "Majstrovstvá Slovenskej republiky 2026 Kyorugi Court 2_23804_24240.mp4"
VIDEO_147 = Path.home() / "Downloads" / "Majstrovstvá Slovenskej republiky 2026 Kyorugi Court 1_24278_24780.mp4"
BREAK_S = 45
UDP_PORT = 9998

# Round 2 goes to blue here (1-1), so the scoreboard runs a break instead of
# waiting for the winner; the winner (red, PTF) comes after the break.
DEMO_TIMELINE = [(t, n, {"winner": "blue"} if n == "end_round" else a)
                 for t, n, a in TIMELINE if t < 260] + [
    (304.0, "win", {"corner": "red", "decision": "PTF"}),
    (345.0, "load", next(a for t, n, a in TIMELINE if n == "load" and t > 300)),
]


def log(msg: str):
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


class Log:
    """Logger port (info / warning / error with keyword extras)."""

    def __init__(self, tag):
        self.tag = tag

    def _w(self, lvl, msg, **k):
        extra = f"  {k}" if k else ""
        log(f"[{self.tag}] {lvl}{msg}{extra}")

    def info(self, msg, **k): self._w("", msg, **k)
    def warning(self, msg, **k): self._w("WARN ", msg, **k)
    def error(self, msg, **k): self._w("ERROR ", msg, **k)
    def debug(self, msg, **k): pass


# ── OBS files: a demo profile + collection, the user's selection kept ──────
def make_obs_files(video: Path):
    prof = OBS_DIR / "basic" / "profiles" / DIR_NAME
    if prof.exists():
        shutil.rmtree(prof)
    shutil.copytree(OBS_DIR / "basic" / "profiles" / "TrueVAR", prof)
    ini = prof / "basic.ini"
    lines = []
    for line in ini.read_text().splitlines():
        if line.startswith("Name="):
            line = f"Name={NAME}"
        if line.startswith("RecRB="):
            line = "RecRB=false"                    # the adapter must turn it on
        lines.append(line)
    ini.write_text("\n".join(lines) + "\n")

    col = json.loads((OBS_DIR / "basic" / "scenes" / "TrueVAR_Kyorugi.json").read_text())
    col["name"] = NAME
    for s in col["sources"]:
        if s["name"] == "Main Camera":                 # the shm camera → the test video
            s["id"] = s["versioned_id"] = "ffmpeg_source"
            s["settings"] = {"local_file": str(video), "is_local_file": True, "looping": False,
                             "restart_on_activate": False, "close_when_inactive": False,
                             "clear_on_media_end": False, "hw_decode": False}
            s["filters"] = []
    for s in col["sources"]:                           # the 640x360 test video fills the canvas
        if s["id"] == "scene":
            for item in s["settings"].get("items", []):
                if item["name"] == "Main Camera":
                    item.update(pos={"x": 0.0, "y": 0.0}, scale={"x": 2.0, "y": 2.0}, align=5)
                    for k in [k for k in item if k.endswith("_rel") or k == "scale_ref"]:
                        del item[k]
    (OBS_DIR / "basic" / "scenes" / f"{DIR_NAME}.json").write_text(json.dumps(col, indent=1))


def select_demo():
    cur = oc.read_current_selection()
    if cur.get("Profile") == NAME and SAVED.exists():           # a crashed run: heal first
        cur = json.loads(SAVED.read_text())
    SAVED.write_text(json.dumps(cur))
    oc.restore_selection({"Profile": NAME, "ProfileDir": DIR_NAME,
                          "SceneCollection": NAME, "SceneCollectionFile": f"{DIR_NAME}.json"})
    return cur


# ── the sender, with a real 45 s break ────────────────────────────────────
class DemoScoreboard(snd.VideoSyncedScoreboard):
    def _reset(self):
        super()._reset()
        self._brk_left = None
        self._brk_t = None

    def _advance_clock(self, t):
        super()._advance_clock(t)
        if self._brk_left is not None and t - self._brk_t >= 1.0 and self._brk_left > 0:
            self._brk_t += 1.0
            self._brk_left -= 1
            self.emu.send(f"brk;{self.emu.clock_fmt(self._brk_left)}")

    def _do(self, action, a):
        if action == "end_round":
            self.emu.break_time = self.break_s
        super()._do(action, a)
        if action == "end_round" and self.emu.in_break:
            self._brk_left, self._brk_t = self.break_s, self.video_t
        if action in ("win", "load"):
            self._brk_left = None


class ObsShim:
    def __init__(self, adapter):
        self.a = adapter

    async def acall(self, name, **d):
        return self.a.call(name, **d)


async def main(args):
    video = Path(args.video)
    OUT.mkdir(parents=True, exist_ok=True)
    shots = OUT / "shots"
    shutil.rmtree(shots, ignore_errors=True)
    shots.mkdir()
    if oc.obs_running():
        raise SystemExit("OBS is running — close it first.")
    make_obs_files(video)
    saved = select_demo()
    cfg = json.loads((ROOT / "config/plugins/Livestream Core Plugin.json").read_text())
    obs = OBSAdapter(cfg.get("obs_host", "localhost"), cfg.get("obs_port", 4455),
                     cfg.get("obs_password", ""), Log("obs"))
    proc = None
    server = None
    try:
        # 1. replay buffer enabled in the profile by the adapter, before OBS starts
        obs.profile_requirements.update(replay_buffer=True, replay_buffer_seconds=30)
        obs._apply_profile_requirements()
        rb = [l for l in (OBS_DIR / "basic/profiles" / DIR_NAME / "basic.ini").read_text().splitlines()
              if l.startswith("RecRB")]
        log(f"profile after the adapter: {rb}")

        # 2. overlay web server (:8000) + socket.io
        sio = socketio.AsyncServer(async_mode="asgi", cors_allowed_origins="*")
        broadcaster = OverlayBroadcaster(sio)
        app = FastAPI()
        engine_ref = {}

        @app.get("/api/highlights/info")
        async def info():
            e = engine_ref.get("e")
            return (e.on_air if e else None) or {"visible": False}

        app.mount("/overlay", NoCacheStaticFiles(directory=str(ROOT / "ui/livestream"), html=True))
        server = uvicorn.Server(uvicorn.Config(socketio.ASGIApp(sio, other_asgi_app=app),
                                               host="127.0.0.1", port=8000, log_level="warning"))
        server_task = asyncio.create_task(server.serve())

        # 3. OBS
        for f in (OBS_DIR / ".sentinel").glob("*"):
            f.unlink(missing_ok=True)
        proc = subprocess.Popen(["obs", "--profile", NAME, "--collection", NAME,
                                 "--disable-missing-files-check", "--disable-shutdown-check"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        if not await obs.connect():
            raise SystemExit("OBS websocket not reachable")
        obs.call("SetCurrentProgramScene", sceneName="Main Scene")
        obs.call("TriggerMediaInputAction", inputName="Main Camera",
                 mediaAction="OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PAUSE")

        # 4. bus, listener, highlights, automation
        bus = EventBus()
        loop = asyncio.get_running_loop()

        def on_event(name, d=None):
            if name not in ("PAUSE", "RESUME"):
                log(f"EVENT {name} {json.dumps(d, ensure_ascii=False, default=str)[:120] if d else ''}")
            loop.create_task(bus.publish(f"scoreboard.{name}", d or {}))

        listener = ScoreboardListener(
            Log("listener"), lambda d: loop.create_task(bus.publish("scoreboard.stable_update", d)),
            lambda clk: loop.create_task(bus.publish("scoreboard.clock_update", {"clk": clk})), on_event)
        listener.logger = Log("listener")
        await listener.connect_to_hardware("0.0.0.0", UDP_PORT, log_callback=lambda line: None,
                                           error_callback=lambda m: log(f"UDP: {m}"))

        hs = HighlightsSettings(clips_dir=str(OUT / "clips"), video_delay_s=0.0,
                                slow_motion_quality="fast" if args.fast_slowmo else "smooth")
        engine = HighlightsEngine(obs, broadcaster, hs, Log("highlights"))
        reels = OUT / "reels"
        shutil.rmtree(reels, ignore_errors=True)
        reels.mkdir()
        prepare = engine.prepare

        async def prepare_and_keep(scope, ready_by):          # a copy of every reel that airs
            reel = await prepare(scope, ready_by)
            if reel:
                n = len(list(reels.glob("*.mp4"))) + 1
                shutil.copy(reel.file, reels / f"{n}_{scope}_{sender.video_t:05.1f}s.mp4")
                log("REEL " + " | ".join(f"#{c.id} {c.kind} {c.technique} R{c.round}" for c in reel.clips)
                    + f"  = {reel.duration:.1f} s")
            return reel
        engine.prepare = prepare_and_keep
        engine_ref["e"] = engine
        engine.start()
        ts = TkStrikeSettings()
        automation = TkStrikeStreamAutomation(obs, broadcaster, ts, Log("automation"))
        automation.highlights = lambda: engine
        automation._current_scene = "main"
        subs = [
            ("scoreboard.stable_update", engine.on_stable),
            ("scoreboard.clock_update", engine.on_clock),
            ("scoreboard.NEW_FIGHT", engine.on_new_fight),
            ("scoreboard.START_ROUND", engine.on_start_round),
            ("scoreboard.START_BREAK", engine.on_start_break),
            ("scoreboard.WIN", engine.on_win),
            ("scoreboard.BLUE_SCORE", lambda d: engine.on_score("blue", d)),
            ("scoreboard.RED_SCORE", lambda d: engine.on_score("red", d)),
            ("scoreboard.SCORE_CORRECTION", engine.on_correction),
            ("scoreboard.PAUSE", engine.on_pause),
            ("scoreboard.RESUME", engine.on_resume),
            ("scoreboard.ROUND_END", engine.on_round_end),
            ("scoreboard.GAMJEOM", engine.on_gamjeom),
            ("scoreboard.stable_update", automation.on_stable_update),
            ("scoreboard.clock_update", automation.on_clock_update),
            ("scoreboard.NEW_FIGHT", automation.on_new_fight),
            ("scoreboard.START_FIGHT", automation.on_start_fight),
            ("scoreboard.START_ROUND", automation.on_start_round),
            ("scoreboard.START_BREAK", automation.on_start_break),
            ("scoreboard.WIN", automation.on_win),
        ]
        bus.subscribe_many(subs)
        for _ in range(40):                                   # scene + replay buffer ready
            if engine.obs_ready and engine.replay_buffer_active:
                break
            await asyncio.sleep(0.5)
        log(f"highlights ready: scene={engine.obs_ready} replay buffer={engine.replay_buffer_active} "
            f"auto video delay would be {engine._detect_video_delay():.1f} s")

        # 5. play the video, the scoreboard follows it
        snd.TIMELINE[:] = timeline_147.TIMELINE if args.match == "147" else DEMO_TIMELINE
        snd.CLOCK_STOPS[:] = timeline_147.CLOCK_STOPS if args.match == "147" else CLOCK_STOPS
        snd.oc.IN_CAMERA = "Main Camera"
        sender = DemoScoreboard(ObsShim(obs), ("127.0.0.1", UDP_PORT), log)
        sender.break_s = timeline_147.BREAK_S if args.match == "147" else BREAK_S
        if args.record:
            obs.try_call("SetRecordDirectory", recordDirectory=str(OUT))
            obs.call("StartRecord")
        if args.start:
            obs.call("SetMediaInputCursor", inputName="Main Camera", mediaCursor=int(args.start * 1000))
        obs.call("TriggerMediaInputAction", inputName="Main Camera",
                 mediaAction="OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PLAY")
        sender.start()

        # 6. watch: log every program-scene change, screenshots while highlights are on air
        last_scene, next_shot, n = None, 0.0, 0
        end_at = args.until
        fight_reel_seen = False
        ended_at = None
        while sender.video_t < end_at:
            await asyncio.sleep(0.25)
            scene = (obs.try_call("GetCurrentProgramScene") or {}).get("currentProgramSceneName")
            if scene == hs.obs_scene_highlights and engine.on_air and engine.on_air.get("scope") == "fight":
                fight_reel_seen = True
            if fight_reel_seen and scene != hs.obs_scene_highlights and scene != last_scene:
                log(f"ON AIR ▶ {scene}   (video {sender.video_t:.1f} s) — match highlights over")
                await asyncio.sleep(3)
                break
            if sender.media_state == "OBS_MEDIA_STATE_ENDED" and not fight_reel_seen:
                ended_at = ended_at or time.monotonic()
                if time.monotonic() - ended_at > 90:
                    log("Video ended 90 s ago and no match highlights aired")
                    break
            if scene != last_scene:
                left = engine.break_seconds_left()
                log(f"ON AIR ▶ {scene}   (video {sender.video_t:.1f} s"
                    + (f", break left {left:.1f} s" if left is not None else "") + ")")
                last_scene = scene
            if scene == hs.obs_scene_highlights and time.monotonic() >= next_shot:
                next_shot = time.monotonic() + 3.0
                r = obs.try_call("GetSourceScreenshot", sourceName=scene, imageFormat="jpg",
                                 imageWidth=960, imageCompressionQuality=80)
                if r and r.get("imageData"):
                    n += 1
                    (shots / f"{n:02d}_{sender.video_t:05.1f}.jpg").write_bytes(
                        base64.b64decode(r["imageData"].split(",", 1)[1]))
        log("Demo finished")
        if args.record:
            r = obs.try_call("StopRecord") or {}
            log(f"RECORDING {r.get('outputPath')}")
        await sender.stop()
        bus.unsubscribe_many(subs)
        automation.shutdown()
        await engine.stop()
        await listener.disconnect()
    finally:
        try:
            await obs.shutdown()
        except Exception:
            pass
        if proc and proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                proc.kill()
        oc.restore_selection(saved)
        log(f"OBS selection restored: {oc.read_current_selection()}")
        if server:
            server.should_exit = True
            await asyncio.sleep(0.5)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--match", choices=["248", "147"], default="248",
                   help="147: the full 2-round fight (Court 1 video, --video defaults to it)")
    p.add_argument("--record", action="store_true", help="record the OBS program output")
    p.add_argument("--video", default=str(DEFAULT_VIDEO))
    p.add_argument("--fast-slowmo", action="store_true", help="blend instead of motion interpolation")
    p.add_argument("--start", type=float, default=0.0, help="start the video here (s)")
    p.add_argument("--until", type=float, default=372.0, help="stop at this video time (s)")
    args = p.parse_args()
    if args.match == "147":
        if args.video == str(DEFAULT_VIDEO):
            args.video = str(VIDEO_147)
        if args.until == 372.0:
            args.until = 600.0
    asyncio.run(main(args))

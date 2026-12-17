"""Highlights prototype: test video in OBS → UDP scoreboard packets → the
universal listener → highlighter → replay buffer clips → reel in OBS.

    cd TrueVAR-core
    .venv/bin/python -m scripts.highlights_prototype            # demo with the test video
    .venv/bin/python -m scripts.highlights_prototype --live     # real scoreboard, no video script

Then open http://127.0.0.1:8095 (it opens by itself) for the cuts.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import json

import webbrowser
from datetime import datetime
from pathlib import Path

import uvicorn

from core.event_bus import EventBus
from plugins.tkstrike.listener.universal.listener import ScoreboardListener
from plugins.tkstrike.listener.universal.parser import ScoreboardParser
from plugins.tkstrike.listener.universal.plugin import _event_summary
from scripts.highlights_prototype import obs_control as oc
from scripts.highlights_prototype.highlighter import Highlighter, Settings
from scripts.highlights_prototype.panel import build_app
from scripts.highlights_prototype.sender import VideoSyncedScoreboard

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
DEFAULT_VIDEO = Path.home() / "Downloads" / \
    "Majstrovstvá Slovenskej republiky 2026 Kyorugi Court 2_23804_24240.mp4"
EVENTS = ["NEW_FIGHT", "START_FIGHT", "START_ROUND", "START_BREAK", "WIN", "BLUE_SCORE", "RED_SCORE",
          "SCORE_CORRECTION", "PAUSE", "RESUME", "ROUND_END", "IVR", "IVR_DECISION", "IVR_CLOSED",
          "RESYNC", "MEDICAL_START", "MEDICAL_END"]


class App:
    def __init__(self, args):
        self.args = args
        self.out_dir = Path(args.out).resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.logs: collections.deque[str] = collections.deque(maxlen=400)
        self.bus = EventBus()
        self.listener: ScoreboardListener | None = None
        self.sender: VideoSyncedScoreboard | None = None
        self.state: dict = {}
        cfg = json.loads((ROOT / "config/plugins/Livestream Core Plugin.json").read_text())
        self.obs = oc.OBS(cfg.get("obs_host", "localhost"), cfg.get("obs_port", 4455),
                          cfg.get("obs_password", ""), self.log)
        self.highlighter = Highlighter(
            self.bus, self.obs, self.out_dir, self.log,
            Settings(pre_roll=args.pre, post_roll=args.post, max_clips=args.max_clips,
                     slowmo=not args.no_slowmo, slow_factor=args.slow_factor,
                     slow_interp=args.slow_interp),
            video_time=lambda: self.sender.video_t if self.sender else None)

    def log(self, msg: str):
        line = f"{datetime.now():%H:%M:%S} {msg}"
        self.logs.append(line)
        print(line, flush=True)

    # ── listener (the real universal listener + parser, in-process) ───────
    async def start_listener(self):
        loop = asyncio.get_running_loop()
        bus = self.bus

        def on_stable(d):
            self.state = d
            loop.create_task(bus.publish("scoreboard.stable_update", d))

        def on_clock(clk):
            self.state["clk"] = clk
            loop.create_task(bus.publish("scoreboard.clock_update", {"clk": clk}))

        def on_event(name, d=None):
            d = {} if d is None else d
            if name in EVENTS:
                self.log(f"EVENT {_event_summary(name, d)}")
            loop.create_task(bus.publish(f"scoreboard.{name}", d))

        def on_log(msg, level="info"):
            if level != "info":
                self.log(f"listener {level}: {msg}")

        self.listener = ScoreboardListener(self.log, on_stable, on_clock, on_event, on_log=on_log)
        self.listener.logger = _Quiet(self.log)
        ok = await self.listener.connect_to_hardware(
            "0.0.0.0", self.args.udp_port, log_callback=lambda line: None,
            error_callback=lambda m: self.log(f"UDP: {m}"))
        if not ok:
            raise SystemExit(f"Could not bind UDP {self.args.udp_port} — is TrueVAR-core's listener "
                             f"running? Stop it or pass --udp-port.")
        self.log(f"Universal listener on UDP 0.0.0.0:{self.args.udp_port}")

    async def restart_listener(self):
        """Fresh scoreboard state on the SAME socket (rebinding the port right
        after closing it can fail: the close only completes on a later loop turn)."""
        self.highlighter.stop_replay()
        old = self.listener.parser if self.listener else None
        if old is None:
            await self.start_listener()
            return
        fresh = ScoreboardParser(old.on_stable_update, old.on_clock_update, old.on_event_trigger,
                                 on_log=old.on_log, settle_s=old.settle_s,
                                 bonus_window_s=old.bonus_window_s,
                                 start_fight_on_sensor_test=old.start_fight_on_sensor_test)
        self.listener.parser = fresh
        if self.listener.protocol:
            self.listener.protocol.parser = fresh
        self.state = {}
        self.log("Scoreboard state reset (listener keeps its socket)")

    def status(self) -> dict:
        d = self.state or {}
        rnd = d.get("round")
        score = None
        try:
            score = {c: d[c]["points"][rnd - 1]["points"] for c in ("blue", "red")}
        except (KeyError, IndexError, TypeError):
            pass
        match = ""
        if d.get("match_id"):
            match = f"#{d['match_id']} {d.get('category_raw', '')} · " \
                    f"{d.get('blue', {}).get('name', '')} vs {d.get('red', {}).get('name', '')}"
        win = d.get("win")
        return {"video_t": self.sender.video_t if self.sender else None, "match": match, "round": rnd,
                "clk": d.get("clk"), "score": score,
                "state": f"WIN {win.upper()}" if win else d.get("state", "")}

    # ── lifecycle ─────────────────────────────────────────────────────────
    async def run(self):
        a = self.args
        if not a.live and not Path(a.video).exists():
            raise SystemExit(f"Video not found: {a.video}")
        if a.attach:
            self.log("Attaching to the running OBS (its profile must have the replay buffer enabled)")
        else:
            if oc.obs_running():
                raise SystemExit("OBS is already running. Close it first (the prototype starts its own "
                                 "OBS with a separate profile), or pass --attach.")
            oc.heal_selection()
            oc.prepare_files(self.out_dir / "raw")
            self.obs.launch()
        await asyncio.to_thread(self.obs.connect)
        await asyncio.to_thread(self.obs.build_scenes, Path(a.video).resolve())
        await asyncio.to_thread(self.obs.ensure_replay_buffer)

        await self.start_listener()
        self.highlighter.subscribe()
        if not a.live:
            self.sender = VideoSyncedScoreboard(self.obs, ("127.0.0.1", a.udp_port), self.log,
                                                on_restart=self.restart_listener)
            self.sender.start()
            await self.obs.acall("TriggerMediaInputAction", inputName=oc.IN_CAMERA,
                                 mediaAction="OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART")
        else:
            await self.obs.acall("TriggerMediaInputAction", inputName=oc.IN_CAMERA,
                                 mediaAction="OBS_WEBSOCKET_MEDIA_INPUT_ACTION_STOP")

        server = uvicorn.Server(uvicorn.Config(build_app(self), host="127.0.0.1", port=a.panel_port,
                                               log_level="warning"))
        url = f"http://127.0.0.1:{a.panel_port}"
        self.log(f"Panel: {url}   (Ctrl+C to stop)")
        if not a.no_browser:
            asyncio.get_running_loop().call_later(1.5, webbrowser.open, url)
        try:
            await server.serve()
        finally:
            await self.shutdown()

    async def shutdown(self):
        self.log("Shutting down")
        self.highlighter.stop_replay()
        self.highlighter.unsubscribe()
        if self.sender:
            await self.sender.stop()
        if self.listener:
            await self.listener.disconnect()
        if not self.args.attach:
            await asyncio.to_thread(self.obs.shutdown)


class _Quiet:
    """Logger port for ScoreboardListener: only warnings and errors reach the log."""

    def __init__(self, log):
        self._log = log

    def info(self, *a, **k):
        pass

    debug = info

    def warning(self, msg, **k):
        self._log(f"listener warning: {msg} {k or ''}".rstrip())

    def error(self, msg, **k):
        self._log(f"listener error: {msg} {k or ''}".rstrip())


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--video", default=str(DEFAULT_VIDEO), help="test video (the camera stand-in)")
    p.add_argument("--live", action="store_true",
                   help="no scripted scoreboard: listen to a real scoreboard / the emulator")
    p.add_argument("--udp-port", type=int, default=9998, help="universal listener UDP port")
    p.add_argument("--panel-port", type=int, default=8095)
    p.add_argument("--out", default=str(HERE / "output"), help="clips, reels, replay buffer files")
    p.add_argument("--pre", type=float, default=6.0, help="seconds before the score in a clip")
    p.add_argument("--post", type=float, default=2.0, help="seconds after the score in a clip")
    p.add_argument("--max-clips", type=int, default=4, help="clips per break reel")
    p.add_argument("--no-slowmo", action="store_true", help="air the clips at real speed")
    p.add_argument("--slow-factor", type=float, default=0.4, help="slow-motion speed (0.4 = 40 %%)")
    p.add_argument("--slow-interp", choices=["mci", "blend", "none"], default="mci",
                   help="slow-motion frames: mci = motion-interpolated (smooth, CPU heavy), "
                        "blend = cross-faded, none = repeated")
    p.add_argument("--attach", action="store_true", help="use an OBS that is already running")
    p.add_argument("--no-browser", action="store_true")
    args = p.parse_args()
    try:
        asyncio.run(App(args).run())
    except KeyboardInterrupt:
        pass




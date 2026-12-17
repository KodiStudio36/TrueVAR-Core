"""Plays the scoreboard script along with the video in OBS.

The video position comes from OBS (GetMediaInputStatus of the camera Media
Source), so the UDP packets stay in step with what is on air even if OBS
stalls. Packets are built by scripts/scoreboard_emulator's Emulator (TkStrike
Gen3 sequences, as recorded from the real system) and go out as real UDP to
the universal listener.
"""
from __future__ import annotations

import asyncio

from scripts.scoreboard_emulator.emulator import Emulator
from scripts.highlights_prototype import obs_control as oc
from scripts.highlights_prototype.timeline import CLOCK_STOPS, TIMELINE

POLL_S = 0.05


class VideoSyncedScoreboard:
    def __init__(self, obs: oc.OBS, target: tuple[str, int], log, system: str = "gen3",
                 on_restart=None):
        self.obs = obs
        self.target = target
        self.system = system
        self.log = log
        self.on_restart = on_restart        # async callback: video jumped back to the start
        self.video_t = 0.0
        self.media_state = ""
        self._task: asyncio.Task | None = None
        self._reset()

    def _reset(self):
        self.emu = Emulator(self.target, system=self.system, clock_thread=False)
        self.emu.bonus_delay = 1.0
        self._next = 0                      # index into TIMELINE
        self._clock_run_s = 0.0             # running clock time since the round started
        self._last_t = None
        self._round_live = False

    # ── clock model: runs except inside CLOCK_STOPS ───────────────────────
    @staticmethod
    def _stopped(t: float) -> bool:
        return any(a <= t < b for a, b in CLOCK_STOPS)

    def _advance_clock(self, t: float):
        e = self.emu
        if self._last_t is None or not self._round_live:
            self._last_t = t
            return
        prev, self._last_t = self._last_t, t
        stopped_now, stopped_before = self._stopped(t), self._stopped(prev)
        if stopped_now and not stopped_before and e.running:
            e.stop()                                        # clk;MM:SS;stop
        elif not stopped_now and stopped_before and not e.running:
            e.start()                                       # clk;MM:SS;start
        if not stopped_now and e.running:
            self._clock_run_s += t - prev
            while self._clock_run_s >= 1.0 and e.clock > 0:
                self._clock_run_s -= 1.0
                e.clock -= 1
                e.send(f"clk;{e.clock_fmt(e.clock)}")

    # ── actions ───────────────────────────────────────────────────────────
    def _do(self, action: str, a: dict):
        e = self.emu
        if action == "load":
            e.load(a)
            self._round_live = False
        elif action == "round1_result":
            e.r("blue", 1)["score"], e.r("red", 1)["score"] = a["blue"], a["red"]
            e.round_wins[0] = int({"blue": "1", "red": "2"}[a["winner"]])
            e.send(e.p_wrd(), e.p_s11())
        elif action == "start_round":
            e.rnd = a["round"] - 1
            e.next_round()                                  # rnd;2 + clk;02:00;start
            self._round_live = True
            self._clock_run_s = 0.0
        elif action == "score":
            if "bonus_delay" in a:
                e.bonus_delay = a["bonus_delay"]
            e.score(a["corner"], a["tech"])
        elif action == "gamjeom":
            e.gamjeom(a["corner"], a.get("delta", +1))
        elif action == "ivr_turn":
            # an accepted video replay makes the corner's last plain kick of
            # that kind a turning one (score only, sent with the decision)
            with e.lock:
                r = e.r(a["corner"])
                kick = next(k for k in reversed(r["kicks"]) if k["tech"] == a["kick"] and not k["turned"])
                kick["turned"] = True
                r[kick["tech"]] -= 1
                r[f"rot_{kick['tech']}"] += 1
                r["score"] += e.bonus(kick["tech"])
            e.ivr(a["corner"], "accept")
        elif action == "ivr_request":
            e.ivr(a["corner"], "request")
        elif action == "ivr_accept":
            # the accepted challenge brought a gam-jeom (sent with the decision)
            g = a.get("gamjeom")
            if g:
                e.r(g)["gj"] += 1
                e.r(oc_other(g))["score"] += 1
            e.ivr(a["corner"], "accept")
        elif action == "end_round":
            self._round_live = False
            e.end_round(a["winner"])
        elif action == "win":
            e.win(a["corner"], a["decision"])
        self.log(f"UDP ▶ {action} {a.get('corner', a.get('id', ''))} {a.get('tech', '')}".rstrip())

    # ── loop ──────────────────────────────────────────────────────────────
    def start(self):
        self._task = asyncio.create_task(self._run())

    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def restart_video(self):
        """Back to 0:00 with a fresh scoreboard (and a fresh listener)."""
        self._reset()
        self.video_t = 0.0              # so the poll loop does not see a jump back and reset again
        if self.on_restart:
            await self.on_restart()
        await self.obs.acall("TriggerMediaInputAction", inputName=oc.IN_CAMERA,
                             mediaAction="OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART")

    async def _run(self):
        self.log(f"Scoreboard sender → UDP {self.target[0]}:{self.target[1]} ({self.system})")
        while True:
            await asyncio.sleep(POLL_S)
            try:
                st = await self.obs.acall("GetMediaInputStatus", inputName=oc.IN_CAMERA)
            except Exception:
                continue
            self.media_state = st.get("mediaState", "")
            cursor = st.get("mediaCursor")
            if cursor is None:
                continue
            t = cursor / 1000.0
            if t + 2.0 < self.video_t:                      # jumped back (restart from OBS)
                self.log("Video jumped back — restarting the scoreboard")
                self.video_t = t
                self._reset()
                if self.on_restart:
                    await self.on_restart()
            self.video_t = t
            self._advance_clock(t)
            while self._next < len(TIMELINE) and TIMELINE[self._next][0] <= t:
                _, action, args = TIMELINE[self._next]
                self._next += 1
                try:
                    self._do(action, dict(args))
                except Exception as exc:
                    self.log(f"Sender error on {action}: {exc}")


def oc_other(corner: str) -> str:
    return "red" if corner == "blue" else "blue"


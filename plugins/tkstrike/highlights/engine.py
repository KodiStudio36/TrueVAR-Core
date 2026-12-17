"""Highlights engine: cuts the best moments out of the OBS replay buffer, keeps
the clips of the fight, and plays them back as one reel.

What is cut (clips.KIND / TIER — the order they rank in)
    turning    turning head / body kicks — always
    flurry     kicks right after each other (clips.FLURRY_GAP_S): a double
               kick or both fighters kicking at once, body kicks included —
               always (a body kick not cut on its own joins it)
    kicks      head kicks — always
    punches    always, but only scored while the clock runs (a point the
               operator adds during a stop shows nothing)
    body kicks fillers: only while the round has fewer than
               min_highlights_per_round kick / punch clips, at most
               max_trunks_per_round; deleted once the round has enough
    gam-jeom   filler, real speed — only a clear one: the clock stopped
               for at most gamjeom_max_stop_s and started again within
               gamjeom_resume_s of the gam-jeom (no discussion, no IVR);
               the clip: the foul (just before the stop) + the referee's signal
    decision   the referee showing the round winner (ROUND_END) — filler,
               real speed, always last in a reel
A reel holds every kick and punch that fits; body kicks, gam-jeoms, then
decisions are added only while it is shorter than min_reel_s. Two punches
never play back to back while another clip can go between them.

Who does what
  • this engine   — clips (cut, slow motion, merge, void, delete), the reel,
                    the "Highlights Scene" content and its badge overlay.
  • the livestream automation (TkStrikeStreamAutomation) — WHEN to play and
                    the scene switches (stinger in / out), inside its killable
                    flows, so a new round / new fight / IVR stops the reel.

Clip life cycle
    technique scored ─(post-roll + video delay)→ SaveReplayBuffer → ffmpeg cut
      → ready  (+ slow-motion version rendered in the background, niced)
    another technique within merge_gap → same clip (cut once, both): a clip
      is saved only merge_gap after its last technique (its video still ends
      post-roll after it)
    turning bonus later → the clip becomes a turning kick (a body kick that
      was not cut is cut then, while it is still in the replay buffer)
    the point is taken away (correction / IVR) → clip voided, files deleted
    the main view was not on air (IVR scene, operator) → no clip
    new fight loaded → clips of earlier fights deleted (keep_previous_fights)
    core start → the working folder is emptied
"""
from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path
from typing import Callable, Optional

from plugins.tkstrike.highlights import media
from plugins.tkstrike.highlights.clips import (FLURRY_GAP_S, KICKS, REFEREE_KINDS, Clip, Moment, is_main,
                                                plan_break, plan_fight, short_name)
from plugins.tkstrike.highlights.settings import HighlightsSettings

_TECH_BY_P_TYPE = {"1": "punch", "2": "trunk", "3": "head", "4": "turning_trunk", "5": "turning_head",
                   "6": "turning_head"}
_POINTS = {"punch": 1, "trunk": 2, "head": 3, "turning_trunk": 4, "turning_head": 5}
_TURNED = {"trunk": "turning_trunk", "head": "turning_head"}
_BONUS_WINDOW_S = 20.0        # a turning bonus for a body kick that was not cut
SCENE_POLL_S = 0.5
OBS_CHECK_S = 5.0
SAVE_TIMEOUT_S = 10.0
SLOW_RENDERS = 2              # at the same time (each mostly one CPU core, nice 19)


def clock_seconds(clk: str) -> Optional[float]:
    """'0:45' / '00:45' / '45' / '0:04.3' → seconds."""
    try:
        parts = [float(p) for p in str(clk).strip().split(":")]
    except ValueError:
        return None
    if not parts or len(parts) > 3:
        return None
    s = 0.0
    for p in parts:
        s = s * 60 + p
    return s


class Reel:
    """A joined file of clips, ready to play, and where each clip sits in it."""

    def __init__(self, scope: str, clips: list[Clip], file: str, plays: list[tuple]):
        self.scope = scope                     # round / fight
        self.clips = clips
        self.file = file
        self.starts: list[float] = []
        self.slow: list[Optional[tuple[float, float]]] = []
        acc = 0.0
        for _, dur, span in plays:
            self.starts.append(acc)
            self.slow.append((acc + span[0], acc + span[1]) if span else None)
            acc += dur
        self.duration = acc

    def index_at(self, cursor: float) -> int:
        return max(i for i, s in enumerate(self.starts) if s <= cursor + 0.05)


class HighlightsEngine:
    def __init__(self, obs, broadcaster, settings: HighlightsSettings, logger):
        self.obs = obs
        self.broadcaster = broadcaster
        self.s = settings
        self.logger = logger
        self.dir = Path(settings.clips_dir).resolve()
        self.clips: list[Clip] = []
        self.state: dict = {}                       # last scoreboard.stable_update
        self.on_air: Optional[dict] = None          # what the badge shows (GET /info)
        self.video_delay = max(0.0, settings.video_delay_s)
        self.overlay_delay = 0.0                    # Render Delay of the overlay: a hide shows this much later
        self.obs_ready = False
        self.replay_buffer_active = False
        self.last_error: Optional[str] = None

        self._in_break = False
        self._break_ends: Optional[float] = None    # monotonic
        self._paused_since: Optional[float] = None  # monotonic: the fight clock stopped
        self._skipped_trunks: list[Moment] = []     # body kicks not cut (a turning bonus may follow)
        self._gamjeom: Optional[Moment] = None      # given during this stop; cut if the fight goes on soon
        self._gamjeoms: dict[str, list[Moment]] = {"blue": [], "red": []}   # given this round, in order
        self._scene_log: list[tuple[float, str]] = []   # (since, program scene)
        self._next_id = 1
        self._reel_n = 0
        self._tasks: set[asyncio.Task] = set()
        self._save_tasks: dict[int, asyncio.Task] = {}
        self._slow_tasks: dict[int, asyncio.Task] = {}
        self._save_lock = asyncio.Lock()
        self._slow_sem = asyncio.Semaphore(SLOW_RENDERS)
        self._watch: Optional[asyncio.Task] = None
        self._obs_client = None

    # ══════════════════════════════════════════════════════════════ lifecycle
    def start(self):
        if self.dir.exists():
            shutil.rmtree(self.dir, ignore_errors=True)
        (self.dir / "reels").mkdir(parents=True, exist_ok=True)
        self._watch = asyncio.create_task(self._watch_obs())

    async def stop(self):
        tasks = [t for t in (self._watch, *self._tasks, *self._save_tasks.values(),
                             *self._slow_tasks.values()) if t and not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.obs and self.obs.connected:
            self.obs.try_call("StopReplayBuffer")

    def apply_settings(self, s: HighlightsSettings):
        """Live change (toggles, timings). The folder / OBS names need a restart."""
        slow_on = s.slow_motion and not self.s.slow_motion
        self.s = s
        if s.video_delay_s >= 0:
            self.video_delay = s.video_delay_s
        if slow_on:
            for c in self.clips:
                if c.is_ready and c.slow_motion and not c.slow_file:
                    self._render_slow(c)

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    # ══════════════════════════════════════════════════════════════ OBS
    async def _watch_obs(self):
        """Keeps the scene, the replay buffer and the program-scene log up to date,
        also across OBS restarts (the livestream extension reboots OBS)."""
        next_check = 0.0
        while True:
            try:
                obs = self.obs
                if not (obs and obs.connected and obs.client):
                    self.obs_ready = self.replay_buffer_active = False
                elif obs.client is not self._obs_client:
                    self._obs_client = obs.client
                    self.obs_ready = False
                    self._setup_obs()
                    next_check = 0.0
                if self.obs_ready:
                    self._log_scene()
                    if time.monotonic() >= next_check:
                        next_check = time.monotonic() + OBS_CHECK_S
                        self._ensure_replay_buffer()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._error(f"OBS check failed: {e}")
            await asyncio.sleep(SCENE_POLL_S)

    def _setup_obs(self):
        try:
            self._ensure_scene()
            self.overlay_delay = self._detect_video_delay()
            if self.s.video_delay_s < 0:
                self.video_delay = self.overlay_delay
            self.obs_ready = True
            self.logger.info(f"Highlights ready in OBS (video delay {self.video_delay:.1f} s)")
        except Exception as e:
            self._error(f"Highlights scene setup failed: {e}")

    def _ensure_replay_buffer(self):
        st = self.obs.try_call("GetReplayBufferStatus")
        if st is None:
            self.replay_buffer_active = False
            self._error("OBS has no replay buffer — it is enabled in the profile at the next OBS start "
                        "(restart the livestream extension)")
            return
        if not st.get("outputActive"):
            if self.obs.try_call("StartReplayBuffer") is None:
                self.replay_buffer_active = False
                self._error("OBS replay buffer could not be started (restart the livestream extension)")
                return
            self.logger.info("OBS replay buffer started")
        self.replay_buffer_active = True
        if self.last_error and "replay buffer" in self.last_error:
            self.last_error = None

    def _log_scene(self):
        r = self.obs.try_call("GetCurrentProgramScene") or {}
        name = r.get("currentProgramSceneName") or r.get("sceneName")
        if name and (not self._scene_log or self._scene_log[-1][1] != name):
            self._scene_log.append((time.monotonic(), name))
            self._scene_log = self._scene_log[-50:]

    def main_on_air_since(self, t0: float) -> Optional[float]:
        """Latest moment ≥ t0 from which the main scene stayed on air until now
        (None: it is not on air now)."""
        if not self._scene_log:
            return t0                                 # nothing known: trust it
        since, name = self._scene_log[-1]
        if name != self.s.obs_scene_main:
            return None
        return max(t0, since + 1.0)                   # + the stinger

    def _detect_video_delay(self) -> float:
        """The overlay browser source is delayed with Render Delay filters to
        match the camera: their sum is how late the camera is."""
        r = self.obs.try_call("GetSourceFilterList", sourceName=self.s.obs_overlay_delay_source) or {}
        ms = sum(f.get("filterSettings", {}).get("delay_ms", 0) for f in r.get("filters", [])
                 if f.get("filterKind") == "gpu_delay" and f.get("filterEnabled", True))
        return ms / 1000.0

    def _ensure_scene(self):
        o, s = self.obs, self.s
        scenes = {x["sceneName"] for x in o.call("GetSceneList")["scenes"]}
        if s.obs_scene_highlights not in scenes:
            o.call("CreateScene", sceneName=s.obs_scene_highlights)
            self.logger.info(f"OBS scene '{s.obs_scene_highlights}' created")
        video = o.call("GetVideoSettings")
        w, h = video["baseWidth"], video["baseHeight"]
        items = {i["sourceName"]: i["sceneItemId"]
                 for i in o.call("GetSceneItemList", sceneName=s.obs_scene_highlights)["sceneItems"]}
        inputs = {i["inputName"] for i in o.call("GetInputList")["inputs"]}

        def add(source: str, kind: Optional[str] = None, settings: Optional[dict] = None) -> int:
            if source in items:
                if kind and settings:
                    o.call("SetInputSettings", inputName=source, inputSettings=settings)
                return items[source]
            if source in inputs or kind is None:
                sid = o.call("CreateSceneItem", sceneName=s.obs_scene_highlights,
                             sourceName=source)["sceneItemId"]
            else:
                sid = o.call("CreateInput", sceneName=s.obs_scene_highlights, inputName=source,
                              inputKind=kind, inputSettings=settings or {})["sceneItemId"]
            items[source] = sid
            return sid

        def full_screen(sid: int):
            o.call("SetSceneItemTransform", sceneName=s.obs_scene_highlights, sceneItemId=sid,
                   sceneItemTransform={"positionX": 0, "positionY": 0, "alignment": 5,
                                       "boundsType": "OBS_BOUNDS_SCALE_INNER", "boundsAlignment": 0,
                                       "boundsWidth": w, "boundsHeight": h})

        shared = [n for n in s.obs_shared_sources if n in inputs or n in scenes]
        # bottom → top: shared sources that sit under the video (audio, background),
        # the player, the badge, then the rest (watermark)
        under = [n for n in shared if n.lower().startswith(("audio", "background"))]
        over = [n for n in shared if n not in under]
        for n in under:
            self._copy_from_main(n, add(n))
        full_screen(add(s.obs_player_source, "ffmpeg_source", {
            "is_local_file": True, "looping": False, "restart_on_activate": False,
            "close_when_inactive": False, "clear_on_media_end": False, "hw_decode": False}))
        full_screen(add(s.obs_overlay_source, "browser_source", {
            "url": s.overlay_url, "width": w, "height": h, "reroute_audio": True}))
        for n in over:
            self._copy_from_main(n, add(n))

    def _copy_from_main(self, source: str, sid: int):
        """Same position / size as in the main scene."""
        o, s = self.obs, self.s
        try:
            main_id = o.call("GetSceneItemId", sceneName=s.obs_scene_main, sourceName=source)["sceneItemId"]
            t = o.call("GetSceneItemTransform", sceneName=s.obs_scene_main,
                       sceneItemId=main_id)["sceneItemTransform"]
        except Exception:
            return
        keep = ("positionX", "positionY", "rotation", "scaleX", "scaleY", "alignment", "boundsType",
                "boundsAlignment", "boundsWidth", "boundsHeight", "cropLeft", "cropRight", "cropTop",
                "cropBottom")
        t = {k: v for k, v in t.items() if k in keep}
        if t.get("boundsType") == "OBS_BOUNDS_NONE":
            t = {k: v for k, v in t.items() if not k.startswith("bounds")}
        o.call("SetSceneItemTransform", sceneName=s.obs_scene_highlights, sceneItemId=sid,
               sceneItemTransform=t)

    def _error(self, msg: str):
        if msg != self.last_error:
            self.logger.warning(msg)
        self.last_error = msg

    # ══════════════════════════════════════════════════════════════ scoreboard
    async def on_stable(self, d: dict):
        self.state = d or {}

    async def on_new_fight(self, d: dict):
        if d:
            self.state = d
        self._in_break = False
        self._paused_since = None
        self._gamjeom = None
        self._gamjeoms = {"blue": [], "red": []}
        self._skipped_trunks.clear()
        self._forget_old_fights(str(self.state.get("match_id", "")))

    async def on_start_round(self, d: dict):
        self._in_break = False
        self._paused_since = None
        self._gamjeom = None
        self._gamjeoms = {"blue": [], "red": []}

    async def on_start_break(self, d: dict):
        self._in_break = True
        self._paused_since = None
        self._gamjeom = None
        self._break_ends = time.monotonic() + self.s.break_length_s

    async def on_win(self, d: dict):
        self._in_break = False

    async def on_pause(self, d: dict):
        if self._paused_since is None:
            self._paused_since = time.monotonic()

    async def on_resume(self, d: dict):
        now, stopped = time.monotonic(), self._paused_since
        self._paused_since = None
        m, self._gamjeom = self._gamjeom, None
        if m is None or stopped is None or not self.s.enabled:
            return
        if now - m.t <= self.s.gamjeom_max_stop_s and now - m.given <= self.s.gamjeom_resume_s:
            c = self._new_clip(m, pre=self.s.gamjeom_pre_s, post=0.5)
            self.logger.info(f"Highlight #{c.id}: {m.corner} gam-jeom R{m.round} {m.clock}")
        else:
            self.logger.info(f"Highlights: {m.corner} gam-jeom not clear (stop {now - m.t:.0f} s, "
                             f"restart {now - m.given:.0f} s after it) — no clip")

    async def on_gamjeom(self, d: dict):
        """A gam-jeom: kept for the restart of the clock (on_resume decides).
        One taken away removes its clip."""
        d = d or {}
        corner, delta = d.get("corner"), int(d.get("delta") or 0)
        rnd = int(d.get("round") or self.state.get("round") or 1)
        if delta < 0:
            self._remove_gamjeom(corner, rnd)
            return
        if delta <= 0 or corner not in self._gamjeoms:
            return
        now = time.monotonic()
        m = Moment(corner=corner, tech="gamjeom", points=0, round=rnd, clock=str(self.state.get("clk", "")),
                   t=self._paused_since or now, given=now)
        self._gamjeoms[corner].append(m)          # every one: a removal takes away the last one given
        clear = self.s.enabled and self.s.capture_gamjeoms and d.get("via") != "ivr" and not self._in_break \
            and self._paused_since is not None and now - self._paused_since <= self.s.gamjeom_max_stop_s
        self._gamjeom = m if clear else None

    def _remove_gamjeom(self, corner: str, rnd: int):
        """The last gam-jeom given to `corner` was taken away: its clip goes
        (none when that one was not cut — an earlier one keeps its clip)."""
        given = self._gamjeoms.get(corner) or []
        if not given:
            return
        m = given.pop()
        if self._gamjeom is m:
            self._gamjeom = None
        for c in self._round_clips(rnd):
            if c.kind == "gamjeom" and m in c.moments:
                self._void(c, "the gam-jeom was taken away")

    def _live(self, now: float) -> bool:
        """The clock runs (or stopped only just now): the judges scored it in
        the exchange, not the operator afterwards."""
        if self._in_break:
            return False
        return self._paused_since is None or now - self._paused_since <= self.s.paused_grace_s

    async def on_round_end(self, d: dict):
        """The round winner is known: the referee shows it — a filler shot."""
        d = d or {}
        if not (self.s.enabled and self.s.capture_decisions):
            return
        winner = d.get("winner")
        if winner not in ("blue", "red"):
            return
        rnd = int(d.get("round") or self.state.get("round") or 1)
        mid = str(self.state.get("match_id", ""))
        if any(c.kind == "decision" and c.round == rnd and c.match_id == mid and not c.voided
               for c in self.clips):
            return
        m = Moment(corner=winner, tech="decision", points=0, round=rnd, clock="", t=time.monotonic())
        c = self._new_clip(m, pre=self.s.decision_pre_s, post=self.s.decision_post_s)
        self.logger.info(f"Highlight #{c.id}: round {rnd} decision ({winner})")

    async def on_clock(self, d: dict):
        left = clock_seconds((d or {}).get("clk", ""))
        if self._in_break:
            if left is not None:
                self._break_ends = time.monotonic() + left
        elif left == 0 and self._paused_since is None:
            # the round's time is up: from here on it counts as a stopped clock
            # (the scoreboard announces no pause: the officials' corrections after
            # the buzzer show nothing)
            self._paused_since = time.monotonic()

    def break_seconds_left(self) -> Optional[float]:
        if not self._in_break or self._break_ends is None:
            return None
        return self._break_ends - time.monotonic()

    def _athlete(self, corner: str) -> str:
        f = self.state.get(corner) or {}
        return short_name(f.get("name") or f.get("short_name") or corner.upper())

    def _round_clips(self, rnd: int) -> list[Clip]:
        mid = str(self.state.get("match_id", ""))
        return [c for c in self.clips if c.match_id == mid and c.round == rnd and not c.voided
                and c.status != "failed"]

    def _new_clip(self, m: Moment, pre: float, post: float) -> Clip:
        c = Clip(id=self._next_id, match_id=str(self.state.get("match_id", "")), round=m.round,
                 corner=m.corner, athlete=self._athlete(m.corner), moments=[m], pre_s=pre, post_s=post)
        self._next_id += 1
        self.clips.append(c)
        self._schedule_save(c)
        return c

    def _wants(self, tech: str, rnd: int) -> bool:
        """Is a new clip of this technique wanted now?"""
        if tech == "punch":
            return self.s.capture_punches
        if tech != "trunk":
            return True
        if not self.s.capture_trunks:
            return False
        clips = self._round_clips(rnd)
        main = sum(1 for c in clips if is_main(c.kind))
        trunks = sum(1 for c in clips if c.kind == "trunk")
        return main < self.s.min_highlights_per_round and trunks < self.s.max_trunks_per_round

    async def on_score(self, corner: str, d: dict):
        if not self.s.enabled:
            return
        d = d or {}
        tech = d.get("tech") if d.get("tech") in _POINTS else _TECH_BY_P_TYPE.get(str(d.get("p_type")))
        if tech is None:
            return
        corner = d.get("corner") or corner
        rnd = int(d.get("round") or self.state.get("round") or 1)
        if d.get("bonus"):                       # judges made an earlier kick a turning one
            self._upgrade_turning(corner, rnd, tech, int(d.get("points") or 2))
            return
        now = time.monotonic()
        m = Moment(corner=corner, tech=tech, points=int(d.get("points") or _POINTS[tech]),
                   round=rnd, clock=str(self.state.get("clk", "")), t=now)
        if not self._live(now):
            self.logger.info(f"Highlights: {corner} {tech} scored while the clock was stopped — no clip")
            return
        for c in self.clips:                     # right after another technique: same clip
            if c.status == "pending" and c.round == rnd and c.kind not in REFEREE_KINDS \
                    and now - c.moments[-1].t <= self.s.merge_gap_s \
                    and now - c.moments[0].t + c.pre_s + c.post_s < self.s.replay_buffer_s - 3:
                c.moments.append(m)
                if c.corner != corner and self._athlete(corner) not in c.athlete:
                    c.athlete = f"{c.athlete} / {self._athlete(corner)}"
                self._schedule_save(c)
                self._drop_spare_trunks(rnd)
                return
        # body kicks not cut just before this kick: the same exchange
        chain = self._chain_before(m) if tech in KICKS else []
        if not self._wants(tech, rnd) and not chain:
            if tech == "trunk":
                self._skipped_trunks = [x for x in self._skipped_trunks if now - x.t <= _BONUS_WINDOW_S] + [m]
            return
        for x in chain:
            self._skipped_trunks.remove(x)
        c = self._new_clip(m, pre=self.s.pre_roll_s, post=self.s.post_roll_s)
        c.moments[:0] = chain
        if any(x.corner != corner for x in chain):
            other = self._athlete("red" if corner == "blue" else "blue")
            c.athlete = f"{c.athlete} / {other}"
        self.logger.info(f"Highlight #{c.id}: {corner} {tech} R{rnd} {m.clock}"
                         + (f" ({c.technique})" if chain else ""))
        self._drop_spare_trunks(rnd)

    def _chain_before(self, m: Moment) -> list[Moment]:
        """Body kicks not cut right before `m` (each within FLURRY_GAP_S of the next)."""
        chain, t = [], m.t
        for x in reversed(self._skipped_trunks):
            if x.round != m.round or t - x.t > FLURRY_GAP_S:
                break
            chain.insert(0, x)
            t = x.t
        if m.t - (chain[0].t if chain else m.t) + self.s.pre_roll_s + self.s.post_roll_s \
                >= self.s.replay_buffer_s - 3:
            return []
        return chain

    def _drop_spare_trunks(self, rnd: int):
        """The round has enough kicks / punches: its body-kick fillers go."""
        clips = self._round_clips(rnd)
        if sum(1 for c in clips if is_main(c.kind)) < self.s.min_highlights_per_round:
            return
        for c in clips:
            if c.kind == "trunk":
                self._void(c, "enough better highlights in the round")

    def _upgrade_turning(self, corner: str, rnd: int, tech: str, points: int):
        """The judges made a kick turning: the most recent one of that kind —
        in a clip, or a body kick that was not cut (then it is cut now, it is
        still in the replay buffer)."""
        base = tech.replace("turning_", "") if tech.startswith("turning_") else None
        bases = [base] if base in _TURNED else list(_TURNED)
        now = time.monotonic()
        found = [(m, c) for c in self.clips if c.round == rnd and not c.voided
                 for m in c.moments if m.corner == corner and m.tech in bases]
        found += [(m, None) for m in self._skipped_trunks
                  if m.corner == corner and m.round == rnd and m.tech in bases and now - m.t <= _BONUS_WINDOW_S]
        if not found:
            return
        m, c = max(found, key=lambda x: x[0].t)
        m.tech, m.points = _TURNED[m.tech], m.points + points
        if c is None:
            self._skipped_trunks.remove(m)
            c = self._new_clip(m, pre=self.s.pre_roll_s, post=self.s.post_roll_s)
            self.logger.info(f"Highlight #{c.id}: {corner} {m.tech} R{rnd} {m.clock} (late)")
        self._drop_spare_trunks(rnd)

    async def on_correction(self, d: dict):
        d = d or {}
        undo, corner = d.get("undo"), d.get("corner")
        if str(undo).startswith("gamjeom_"):          # Gen2: a gam-jeom taken away
            self._remove_gamjeom(undo.split("_", 1)[1], int(d.get("round") or self.state.get("round") or 1))
            return
        if undo not in _POINTS:
            return
        rnd = int(d.get("round") or self.state.get("round") or 0)
        base = undo.replace("turning_", "")
        for c in reversed(self.clips):
            if c.voided or c.kind in REFEREE_KINDS or (rnd and c.round != rnd):
                continue
            if undo.startswith("turning_"):
                ms = [m for m in c.moments if m.corner == corner and m.tech == undo]
            else:
                ms = [m for m in c.moments if m.corner == corner and m.tech in (base, _TURNED.get(base))]
            if not ms:
                continue
            if undo.startswith("turning_"):
                ms[-1].tech, ms[-1].points = base, max(_POINTS[base], ms[-1].points - 2)
            else:
                c.moments.remove(ms[-1])
                if not c.moments:
                    self._void(c, "the point was taken away")
            return

    def _void(self, c: Clip, why: str):
        c.voided = True
        for task in (self._save_tasks.get(c.id), self._slow_tasks.get(c.id)):
            if task and not task.done():
                task.cancel()
        self._delete_files(c)
        self.logger.info(f"Highlight #{c.id} removed: {why}")

    def _delete_files(self, c: Clip):
        for f in c.files():
            Path(f).unlink(missing_ok=True)

    def _forget_old_fights(self, current: str):
        fights = list(dict.fromkeys(c.match_id for c in self.clips if c.match_id != current))
        keep = set(fights[-self.s.keep_previous_fights:]) if self.s.keep_previous_fights else set()
        gone = [c for c in self.clips if c.match_id != current and c.match_id not in keep]
        for c in gone:
            for task in (self._save_tasks.pop(c.id, None), self._slow_tasks.pop(c.id, None)):
                if task and not task.done():
                    task.cancel()
            self._delete_files(c)
        if gone:
            self.clips = [c for c in self.clips if c not in gone]
            self.logger.info(f"{len(gone)} highlight clip(s) of earlier fights deleted")

    # ══════════════════════════════════════════════════════════════ cutting
    def _schedule_save(self, c: Clip):
        old = self._save_tasks.get(c.id)
        if old and not old.done():
            old.cancel()
        self._save_tasks[c.id] = asyncio.create_task(self._save_later(c))

    async def _save_later(self, c: Clip):
        wait = c.post_s if c.kind in REFEREE_KINDS else max(c.post_s, self.s.merge_gap_s)
        await asyncio.sleep(wait + self.video_delay)
        c.status = "saving"                       # no more merging from here on
        try:
            async with self._save_lock:
                await self._save(c)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            c.status = "failed"
            self._error(f"Highlight #{c.id} not saved: {e}")

    async def _save(self, c: Clip):
        if not self.replay_buffer_active:
            raise RuntimeError("OBS replay buffer is not running")
        save_t = time.monotonic()
        first = c.moments[0].t + self.video_delay             # first kick on air
        start = min(first - c.pre_s, save_t - 2.0)
        start = max(start, save_t - (self.s.replay_buffer_s - 1))
        on_air = self.main_on_air_since(start)
        # the main view must show the run-up (1.5 s, or the whole lead-in when shorter)
        if on_air is None or on_air > first - min(1.5, c.pre_s):
            c.status = "failed"
            self.logger.info(f"Highlight #{c.id} skipped: the main view was not on air")
            return
        length = save_t - on_air
        # only to post-roll after the last technique (the save waited the merge
        # gap); a gam-jeom clip keeps all up to the restart: the referee's signal
        # is cut out of it afterwards (_foul_and_signal)
        keep = length if c.kind == "gamjeom" else min(length, c.moments[-1].t + self.video_delay + c.post_s - on_air)
        before = (self.obs.try_call("GetLastReplayBufferReplay") or {}).get("savedReplayPath")
        self.obs.call("SaveReplayBuffer")
        raw = await self._wait_new_replay(before)
        out = self.dir / f"m{c.match_id or 'x'}_r{c.round}_{c.id:03d}.mp4"
        try:
            await media.cut_tail(raw, str(out), length, keep)
        finally:
            Path(raw).unlink(missing_ok=True)
        if c.voided:
            out.unlink(missing_ok=True)
            return
        c.file, c.duration = str(out), await media.duration(out) or keep
        c.marks = [round(m.t + self.video_delay - on_air, 2) for m in c.moments]
        if c.kind == "gamjeom":
            await self._foul_and_signal(c)
        c.status = "ready"
        self.logger.info(f"Highlight #{c.id} saved ({c.duration:.1f} s)")
        if self.s.slow_motion and c.slow_motion:
            self._render_slow(c)

    async def _foul_and_signal(self, c: Clip):
        """A gam-jeom clip: the foul (up to 1 s after the clock stopped), then
        straight to the referee giving the gam-jeom (1 s before, 1.5 s after) —
        the talk in between is cut out."""
        stop, given = c.marks[0], c.marks[0] + (c.moments[0].given - c.moments[0].t)
        foul = (max(0.0, stop - c.pre_s), min(c.duration, stop + 1.0))
        signal = (max(foul[1], given - 1.0), min(c.duration, given + 1.5))
        parts = [foul, signal] if signal[0] - foul[1] > 0.5 else [(foul[0], signal[1])]
        parts = [(a, b) for a, b in parts if b - a > 0.2]
        if not parts or sum(b - a for a, b in parts) >= c.duration - 0.3:
            return
        tmp = str(Path(c.file).with_name(Path(c.file).stem + "_gj.mp4"))
        try:
            length = await media.keep_parts(c.file, tmp, parts)
        except Exception as e:
            self._error(f"Highlight #{c.id}: gam-jeom cut failed: {e}")
            Path(tmp).unlink(missing_ok=True)
            return
        Path(tmp).replace(c.file)
        c.duration = await media.duration(c.file) or length

    async def _wait_new_replay(self, before: Optional[str]) -> str:
        end = time.monotonic() + SAVE_TIMEOUT_S
        while time.monotonic() < end:
            await asyncio.sleep(0.25)
            path = (self.obs.try_call("GetLastReplayBufferReplay") or {}).get("savedReplayPath")
            if path and path != before and Path(path).exists():
                await asyncio.sleep(0.3)          # let OBS finish the file
                return path
        raise RuntimeError("OBS did not save the replay buffer")

    def _render_slow(self, c: Clip):
        if c.id in self._slow_tasks and not self._slow_tasks[c.id].done():
            return
        self._slow_tasks[c.id] = asyncio.create_task(self._slow(c))

    async def _slow(self, c: Clip):
        async with self._slow_sem:
            if c.voided or not c.is_ready:
                return
            out = str(Path(c.file).with_name(Path(c.file).stem + "_slow.mp4"))
            try:
                span = await media.make_slow(c.file, out, c.focus_marks(), c.duration, self.s.slow_factor,
                                             self.s.slow_motion_quality)
            except asyncio.CancelledError:
                Path(out).unlink(missing_ok=True)
                raise
            except Exception as e:
                self._error(f"Highlight #{c.id}: slow motion failed: {e}")
                return
            if c.voided:
                Path(out).unlink(missing_ok=True)
                return
            c.slow_file, c.slow_duration, c.slow_span = out, await media.duration(out), span

    # ══════════════════════════════════════════════════════════════ reels
    def clips_for(self, scope: str) -> list[Clip]:
        mid = str(self.state.get("match_id", ""))
        rnd = int(self.state.get("round") or 0)
        return [c for c in self.clips if c.match_id == mid and (scope == "fight" or c.round == rnd)]

    async def prepare(self, scope: str, ready_by: float) -> Optional[Reel]:
        """Waits (until `ready_by`, monotonic) for clips still being cut and slow
        versions still rendering, chooses the clips and joins them into one file.
        scope: "round" (a break: this round, as many as fit before the stinger
        back) or "fight" (after the winner: all clips, best first)."""
        if not self.s.enabled:
            return None
        await self._wait_for(lambda: [t for c in self.clips_for(scope)
                                      for t in (self._save_tasks.get(c.id),) if t and not t.done()],
                             ready_by)
        if self.s.slow_motion:
            await self._wait_for(lambda: [t for c in self.clips_for(scope)
                                          for t in (self._slow_tasks.get(c.id),) if t and not t.done()],
                                 ready_by)
        clips = self.clips_for(scope)
        if scope == "round":
            left = self.break_seconds_left()
            # the reel starts after the stats (ready_by), the pause and the stinger
            starts_in = max(0.0, ready_by - time.monotonic()) + self.stats_gap()
            budget = (left if left is not None else self.s.break_length_s) - starts_in \
                - self.s.return_before_break_end_s - 1.0
            if budget < self.s.min_clip_time_s:
                return None
            chosen = plan_break(clips, budget, self.s.slow_motion, self.s.min_reel_s, fill=self.s.fill_break)
        else:
            chosen = plan_fight(clips, self.state.get("win") or None, self.s.slow_motion, self.s.min_reel_s)
        if not chosen:
            return None
        plays = [c.playable(self.s.slow_motion) for c in chosen]
        self._reel_n += 1
        # A name never used before, also across restarts: OBS does not reopen
        # a media source whose local_file is unchanged, so a "reel001.mp4"
        # made again after a restart (the player still holding the deleted
        # one from the last session) stays empty on air.
        reel_file = self.dir / "reels" / f"reel_{time.strftime('%Y%m%d_%H%M%S')}_{self._reel_n:03d}.mp4"
        await media.join([p[0] for p in plays], str(reel_file), str(reel_file.with_suffix(".txt")))
        reel = Reel(scope, chosen, str(reel_file), plays)
        self.logger.info(f"Highlights reel ({scope}): {len(chosen)} clip(s), {reel.duration:.0f} s")
        return reel

    @staticmethod
    async def _wait_for(pending: Callable[[], list], until: float):
        while (tasks := pending()) and time.monotonic() < until:
            await asyncio.wait(tasks, timeout=max(0.05, until - time.monotonic()))

    def cue(self, reel: Reel):
        """Loads the reel into the player, from the start (call right before the
        switch: the stinger runs over the start of the first clip, which is
        why the least important clip opens the reel — clips.arrange)."""
        self.obs.call("SetInputSettings", inputName=self.s.obs_player_source,
                      inputSettings={"local_file": reel.file, "is_local_file": True})
        self.obs.call("TriggerMediaInputAction", inputName=self.s.obs_player_source,
                      mediaAction="OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART")

    async def wait_loaded(self, reel: Reel, timeout: float = 2.0) -> bool:
        """After cue(): True once OBS has opened the reel (it reports its
        duration). False → nothing would show, the reel must not go on air."""
        until = time.monotonic() + timeout
        while True:
            st = self.obs.try_call("GetMediaInputStatus", inputName=self.s.obs_player_source) or {}
            if (st.get("mediaDuration") or 0) > 0:
                return True
            if time.monotonic() >= until:
                self.logger.warning(f"Highlights: OBS did not load {reel.file} ({st}) — reel skipped")
                return False
            await asyncio.sleep(0.1)

    def stats_gap(self) -> float:
        """Wait after the stats are told to hide, before the stinger: the
        overlay shows the hide only after its Render Delay, then the pause."""
        return self.overlay_delay + self.s.gap_after_stats_s

    async def play(self, reel: Reel, stop_when: Callable[[], bool] = lambda: False):
        """Follows the player until the reel ends or stop_when() is true, keeping
        the badge on the clip on screen. Scene switches are the caller's."""
        began, shown, slow_on = time.monotonic(), -1, False
        try:
            while time.monotonic() - began < reel.duration + 5:
                if stop_when():
                    return
                st = self.obs.try_call("GetMediaInputStatus", inputName=self.s.obs_player_source) or {}
                cur = (st.get("mediaCursor") or 0) / 1000.0
                if st.get("mediaState") == "OBS_MEDIA_STATE_ENDED" or \
                        (cur >= reel.duration - 0.15 and time.monotonic() - began > 1.0):
                    return
                idx = reel.index_at(cur)
                span = reel.slow[idx]
                slow = bool(span) and span[0] <= cur < span[1]
                if idx != shown or slow != slow_on:
                    shown, slow_on = idx, slow
                    await self._badge(reel, idx, slow)
                await asyncio.sleep(0.1)
        finally:
            # nothing awaited here: when cancelled, the caller's stinger back
            # must happen before the next flow runs
            self.on_air = None
            self._spawn(self._emit("highlight_info", {"visible": False}))
            self.discard(reel, later=3.0)       # the stinger still shows its last frame

    def discard(self, reel: Reel, later: float = 0.0):
        self._spawn(self._drop_later(reel.file, later))

    async def _badge(self, reel: Reel, idx: int, slow: bool):
        c = reel.clips[idx]
        if c.kind == "decision":
            title = f"{c.athlete}  ·  ROUND {c.round} WON"
        elif c.kind == "gamjeom":
            title = f"{c.athlete}  ·  GAM-JEOM"
        else:
            title = f"{c.athlete}  ·  {c.technique}  +{c.points}"
        bits = [f"ROUND {c.round}"]
        if c.moments and c.moments[0].clock:
            bits.append(c.moments[0].clock)
        bits.append("SLOW MOTION" if slow else "REPLAY")
        if len(reel.clips) > 1:
            bits.append(f"{idx + 1}/{len(reel.clips)}")
        self.on_air = {"visible": True, "corner": c.corner, "title": title, "sub": "  ·  ".join(bits),
                       "slow": slow, "scope": reel.scope, "index": idx + 1, "count": len(reel.clips),
                       "header": "MATCH HIGHLIGHTS" if reel.scope == "fight" else f"ROUND {c.round} HIGHLIGHTS"}
        await self._emit("highlight_info", self.on_air)

    async def _drop_later(self, path: str, delay: float):
        await asyncio.sleep(delay)
        Path(path).unlink(missing_ok=True)
        Path(path).with_suffix(".txt").unlink(missing_ok=True)

    async def _emit(self, event: str, data: dict):
        if not self.broadcaster:
            return
        try:
            await self.broadcaster.emit_to_namespace(event, {"event": "update", "data": data})
        except Exception as e:
            self.logger.warning(f"Overlay emit '{event}' failed: {e}")

    # ══════════════════════════════════════════════════════════════ status
    def status(self) -> dict:
        return {
            "enabled": self.s.enabled, "slow_motion": self.s.slow_motion,
            "obs_ready": self.obs_ready, "replay_buffer": self.replay_buffer_active,
            "video_delay_s": self.video_delay, "error": self.last_error, "on_air": self.on_air,
            "break_seconds_left": self.break_seconds_left(),
            "clips": [{"id": c.id, "match_id": c.match_id, "round": c.round, "corner": c.corner,
                       "athlete": c.athlete, "kind": c.kind, "technique": c.technique, "points": c.points,
                       "status": "voided" if c.voided else c.status, "duration": round(c.duration, 1),
                       "slow": bool(c.slow_file)} for c in self.clips],
        }

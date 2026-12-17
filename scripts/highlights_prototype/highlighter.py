"""Highlights: head-kick clips from the OBS replay buffer, played back in the
break (and after the fight), plus on-demand replays of any saved cut.

Works purely on core EventBus events (scoreboard.*), the same ones the
universal listener publishes inside TrueVAR-core, so this class can move into
a core plugin (plugins/tkstrike/highlights) unchanged.

Flow
----
BLUE_SCORE / RED_SCORE with p_type 3 (head) or 6 (turning head)
    -> wait post_roll, SaveReplayBuffer, cut the last pre_roll+post_roll s
       with ffmpeg (re-encoded: exact cut, every clip the same format)
    -> kicks closer than merge_gap become one clip
turning bonus (bonus=True)  -> relabel the clip that holds that kick
SCORE_CORRECTION undo head  -> the kick was taken away (IVR): void its clip
START_BREAK                 -> reel of this round's clips (max_clips)
WIN                         -> reel of the fight's clips not aired yet
START_ROUND / RESUME / NEW_FIGHT / IVR -> any reel on air stops, back to live
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from scripts.highlights_prototype import obs_control as oc

HEAD_TYPES = {"3": "HEAD KICK", "6": "TURNING HEAD KICK"}


@dataclass
class Settings:
    pre_roll: float = 6.0          # seconds kept before the score arrives
    post_roll: float = 2.0         # ... and after it
    merge_gap: float = 4.0         # kicks closer than this share one clip
    max_clips: int = 4             # per break
    break_delay: float = 3.0       # into the break before the reel (live: after the round results)
    win_delay: float = 4.0
    buffer_s: float = 25.0         # replay buffer length (profile RecRBTime)
    # Slow motion: the aired clip is lead_in s real speed, then slow_before s before the
    # score .. slow_after s after it at slow_factor, then tail s real speed.
    slowmo: bool = True
    slow_factor: float = 0.4
    lead_in: float = 0.8
    slow_before: float = 1.0       # the kick lands ~0.2-0.5 s before the score arrives
    slow_after: float = 0.9       # impact + reaction stay slow
    tail: float = 0.5
    slow_interp: str = "mci"       # mci: motion-interpolated (smooth, ~30 s CPU/clip), blend, none
    slow_wait: float = 30.0        # a reel waits this long for slow versions, then airs real speed


@dataclass
class Moment:
    corner: str
    tech: str                      # head / turning_head
    points: int
    round: int
    clock: str
    t: float                       # time.monotonic() when the score arrived
    video_t: float | None = None


@dataclass
class Clip:
    id: int
    match_id: str
    match_label: str
    round: int
    corner: str
    athlete: str
    moments: list[Moment] = field(default_factory=list)
    status: str = "pending"        # pending / saving / ready / failed
    file: str = ""
    thumb: str = ""
    duration: float = 0.0
    created: str = ""
    voided: bool = False
    aired: bool = False
    note: str = ""
    marks: list[float] = field(default_factory=list)   # score times inside the master clip (s)
    slow_file: str = ""
    slow_duration: float = 0.0
    slow_span: list[float] = field(default_factory=list)  # slow-motion part inside slow_file (s)

    @property
    def label(self) -> str:
        heads = self.moments
        pts = sum(m.points for m in heads)
        tech = "TURNING HEAD KICK" if any(m.tech == "turning_head" for m in heads) else "HEAD KICK"
        n = f"{len(heads)}× " if len(heads) > 1 else ""
        return f"{self.corner.upper()} · {self.athlete} — {n}{tech} +{pts}"

    def to_json(self) -> dict:
        d = asdict(self)
        d["label"] = self.label
        return d


class Highlighter:
    def __init__(self, bus, obs: oc.OBS, out_dir: Path, log, settings: Settings | None = None,
                 video_time=None):
        self.bus, self.obs, self.log = bus, obs, log
        self.s = settings or Settings()
        self.out = out_dir
        self.clip_dir = out_dir / "clips"
        self.raw_dir = out_dir / "raw"
        self.reel_dir = out_dir / "reels"
        for d in (self.clip_dir, self.raw_dir, self.reel_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.video_time = video_time or (lambda: None)
        self.state: dict = {}
        self.clips: list[Clip] = []
        self._pending: list[Clip] = []
        self._save_tasks: dict[int, asyncio.Task] = {}
        self._save_lock = asyncio.Lock()
        self._flow: asyncio.Task | None = None
        self.on_air: dict | None = None     # what the reel is showing (for the panel)
        self._toast_task: asyncio.Task | None = None
        self._reel_n = 0
        self._slow_tasks: dict[int, asyncio.Task] = {}
        self._slow_sem: asyncio.Semaphore | None = None
        self._load_index()

    # ── wiring ────────────────────────────────────────────────────────────
    def subscribe(self):
        self.bus.subscribe_many(self._subs())
        if self.s.slowmo:                   # cuts saved before slow motion existed
            for c in self.clips:
                if c.status == "ready" and not (c.slow_file and Path(c.slow_file).exists()):
                    self._schedule_slow(c)

    def unsubscribe(self):
        self.bus.unsubscribe_many(self._subs())

    def _subs(self):
        return [
            ("scoreboard.stable_update", self._on_stable),
            ("scoreboard.NEW_FIGHT", self._on_new_fight),
            ("scoreboard.BLUE_SCORE", self._on_score),
            ("scoreboard.RED_SCORE", self._on_score),
            ("scoreboard.SCORE_CORRECTION", self._on_correction),
            ("scoreboard.START_BREAK", self._on_break),
            ("scoreboard.WIN", self._on_win),
            ("scoreboard.START_ROUND", self._interrupt),
            ("scoreboard.IVR", self._interrupt),
            # the clock restarts: live action again (and the replay buffer must
            # record the fight, not the reel)
            ("scoreboard.RESUME", self._interrupt),
        ]

    # ── persistence (so "replay all cuts" survives a restart) ─────────────
    def _index_path(self) -> Path:
        return self.out / "clips.json"

    def _load_index(self):
        p = self._index_path()
        if not p.exists():
            return
        try:
            for d in json.loads(p.read_text()):
                moments = [Moment(**m) for m in d.pop("moments", [])]
                d.pop("label", None)
                c = Clip(**d, moments=moments)
                if c.status == "ready" and Path(c.file).exists():
                    if c.slow_file and not Path(c.slow_file).exists():
                        c.slow_file, c.slow_span = "", []
                    self.clips.append(c)
        except Exception as e:
            self.log(f"Could not read {p}: {e}")
        if self.clips:
            self.log(f"{len(self.clips)} saved clips loaded from {p}")

    def _save_index(self):
        data = [c.to_json() for c in self.clips if c.status == "ready"]
        self._index_path().write_text(json.dumps(data, indent=1, ensure_ascii=False))

    # ── scoreboard events ─────────────────────────────────────────────────
    async def _on_stable(self, d: dict):
        self.state = d

    async def _on_new_fight(self, d: dict):
        self.state = d
        await self._interrupt({})
        self.log(f"Fight #{d.get('match_id')} loaded — new clips go to this match")

    def _athlete(self, corner: str) -> str:
        f = self.state.get(corner) or {}
        name = f.get("name") or f.get("short_name") or corner.upper()
        parts = name.split()
        return f"{parts[0][0]}. {' '.join(parts[1:])}" if len(parts) > 1 else name

    def _match_label(self) -> str:
        d = self.state
        return f"#{d.get('match_id', '?')} {d.get('category_raw', '')} " \
               f"{self._athlete('blue')} vs {self._athlete('red')}".strip()

    async def _on_score(self, d: dict):
        p_type = str(d.get("p_type"))
        if p_type not in HEAD_TYPES:
            return
        corner, now = d.get("corner"), time.monotonic()
        rnd = int(d.get("round") or self.state.get("round") or 1)
        if d.get("bonus"):                 # judges turned an earlier head kick
            self._upgrade_turning(corner, rnd, int(d.get("points") or 0))
            return
        m = Moment(corner=corner, tech=d.get("tech", "head"), points=int(d.get("points") or 3),
                   round=rnd, clock=str(self.state.get("clk", "")), t=now, video_t=self.video_time())
        for c in self._pending:            # a kick right after another: same clip
            if c.status == "pending" and now - c.moments[-1].t <= self.s.merge_gap and \
                    now - c.moments[0].t + self.s.pre_roll + self.s.post_roll < self.s.buffer_s - 2:
                c.moments.append(m)
                if c.corner != corner:
                    c.athlete = f"{c.athlete} / {self._athlete(corner)}"
                self._schedule_save(c)
                self.log(f"Head kick {corner} merged into clip #{c.id}")
                return
        c = Clip(id=self._next_id(), match_id=str(self.state.get("match_id", "")),
                 match_label=self._match_label(), round=rnd, corner=corner,
                 athlete=self._athlete(corner), moments=[m])
        self._pending.append(c)
        self.clips.append(c)
        self._schedule_save(c)
        self.log(f"Head kick {corner.upper()} {c.athlete} R{rnd} {m.clock} → clip #{c.id} "
                 f"in {self.s.post_roll:.0f} s")

    def _next_id(self) -> int:
        return max((c.id for c in self.clips), default=0) + 1

    def _upgrade_turning(self, corner, rnd, points):
        for c in reversed(self.clips):
            if c.corner == corner and c.round == rnd and not c.voided:
                for m in reversed(c.moments):
                    if m.tech == "head":
                        m.tech, m.points = "turning_head", m.points + points
                        self.log(f"Clip #{c.id}: turning bonus → {c.label}")
                        self._save_index()
                        return

    async def _on_correction(self, d: dict):
        undo, corner = d.get("undo"), d.get("corner")
        if undo not in ("head", "turning_head"):
            return
        rnd = int(d.get("round") or 0)
        for c in reversed(self.clips):
            if c.round != rnd or c.voided:
                continue
            ms = [m for m in c.moments if m.corner == corner]
            if not ms:
                continue
            if undo == "turning_head":
                ms[-1].tech = "head"
                self.log(f"Clip #{c.id}: turning bonus removed → {c.label}")
            else:
                c.moments.remove(ms[-1])
                if not c.moments:
                    c.voided = True
                    c.note = "point taken away (score correction / IVR)"
                    self.log(f"Clip #{c.id} voided: the head kick was taken away")
            self._save_index()
            return

    async def _on_break(self, d: dict):
        rnd = int(self.state.get("round") or 0)
        mid = str(self.state.get("match_id", ""))
        self._auto_reel(lambda c: c.match_id == mid and c.round == rnd, self.s.break_delay,
                        f"break after round {rnd}")

    async def _on_win(self, d: dict):
        mid = str(d.get("match_id") or self.state.get("match_id", ""))
        self._auto_reel(lambda c: c.match_id == mid, self.s.win_delay, "end of the fight")

    def _auto_reel(self, select, delay, reason):
        async def flow():
            await asyncio.sleep(delay)
            await self._wait_saves(5.0)
            chosen = [c for c in self.clips if c.status == "ready" and not c.voided
                      and not c.aired and select(c)]
            if len(chosen) > self.s.max_clips:      # prefer turning kicks, then the latest
                chosen.sort(key=lambda c: (any(m.tech == "turning_head" for m in c.moments),
                                           c.moments[0].t))
                chosen = sorted(chosen[-self.s.max_clips:], key=lambda c: c.id)
            if not chosen:
                self.log(f"No highlights for the {reason}")
                return
            await self._reel(chosen, f"Highlights — {reason}", mark_aired=True)
        self._start_flow(flow())

    async def _interrupt(self, d: dict):
        if self._flow and not self._flow.done():
            self.log("Live action — highlights stopped")
            self._flow.cancel()

    # ── saving clips ──────────────────────────────────────────────────────
    def _schedule_save(self, c: Clip):
        old = self._save_tasks.get(c.id)
        if old and not old.done():
            old.cancel()
        self._save_tasks[c.id] = asyncio.create_task(self._save_later(c))

    async def _save_later(self, c: Clip):
        await asyncio.sleep(self.s.post_roll)
        c.status = "saving"                 # no more merging from here on
        try:
            async with self._save_lock:
                await self._save(c)
        except Exception as e:
            c.status, c.note = "failed", str(e)
            self.log(f"Clip #{c.id} failed: {e}")
        finally:
            if c in self._pending:
                self._pending.remove(c)

    async def _wait_saves(self, timeout: float):
        tasks = [t for t in self._save_tasks.values() if not t.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)

    async def _save(self, c: Clip):
        save_t = time.monotonic()
        length = min(save_t - c.moments[0].t + self.s.pre_roll, self.s.buffer_s - 1)
        last = await asyncio.to_thread(self.obs.try_call, "GetLastReplayBufferReplay")
        before = (last or {}).get("savedReplayPath")
        await self.obs.acall("SaveReplayBuffer")
        raw = await self._wait_new_replay(before)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = self.clip_dir / f"clip{c.id:03d}_m{c.match_id}_r{c.round}_{c.corner}_{stamp}.mp4"
        await _run("ffmpeg", "-v", "error", "-y", "-sseof", f"-{length:.2f}", "-i", raw,
                   "-vf", "scale=1280:720,fps=30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                   "-pix_fmt", "yuv420p", "-g", "30", "-c:a", "aac", "-ar", "48000", "-ac", "2",
                   "-b:a", "160k", "-movflags", "+faststart", str(out))
        thumb = out.with_suffix(".jpg")
        kick_at = max(0.0, min(self.s.pre_roll - 0.8, length - 0.5))   # the kick lands ~here
        await _run("ffmpeg", "-v", "error", "-y", "-ss", f"{kick_at:.2f}",
                   "-i", str(out), "-frames:v", "1", "-vf", "scale=320:-2", str(thumb))
        c.duration = await _duration(out)
        c.file, c.thumb = str(out), str(thumb)
        c.created = datetime.now().isoformat(timespec="seconds")
        c.marks = [round(length - (save_t - m.t), 3) for m in c.moments]
        c.status = "ready"
        Path(raw).unlink(missing_ok=True)
        self._save_index()
        self.log(f"Clip #{c.id} saved ({c.duration:.1f} s): {c.label}")
        self._toast(f"● HIGHLIGHT SAVED  #{c.id}  {c.athlete} · {c.label.split('— ')[-1]}")
        if self.s.slowmo:
            self._schedule_slow(c)

    # ── slow motion (rendered in the background from the master clip) ────
    def _schedule_slow(self, c: Clip):
        if self._slow_sem is None:
            self._slow_sem = asyncio.Semaphore(4)
        t = self._slow_tasks.get(c.id)
        if not (t and not t.done()):
            self._slow_tasks[c.id] = asyncio.create_task(self._render_slow(c))

    async def _render_slow(self, c: Clip):
        s = self.s
        async with self._slow_sem:
            marks = c.marks or [s.pre_roll + (m.t - c.moments[0].t) for m in c.moments]
            b = max(0.0, marks[0] - s.slow_before)
            a = max(0.0, b - s.lead_in)
            e = min(c.duration - 0.05, marks[-1] + s.slow_after)
            d = min(c.duration, e + s.tail)
            fps = round(30 / s.slow_factor)
            interp = {"mci": f"minterpolate=fps={fps}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1,",
                      "blend": f"minterpolate=fps={fps}:mi_mode=blend,"}.get(s.slow_interp, "")
            parts, labels = [], []
            if b - a > 0.05:
                parts.append(f"[x]trim={a:.3f}:{b:.3f},setpts=PTS-STARTPTS[v1]")
                labels.append("[v1]")
            parts.append(f"[y]trim={b:.3f}:{e:.3f},setpts=PTS-STARTPTS,{interp}"
                         f"setpts=PTS/{s.slow_factor},fps=30[v2]")
            labels.append("[v2]")
            if d - e > 0.05:
                parts.append(f"[z]trim={e:.3f}:{d:.3f},setpts=PTS-STARTPTS[v3]")
                labels.append("[v3]")
            fc = (f"[0:v]split=3[x][y][z];" + ";".join(parts) + ";" +
                  "".join(labels) + f"concat=n={len(labels)}:v=1:a=0,format=yuv420p[v]")
            out = Path(c.file).with_name(Path(c.file).stem + "_slow.mp4")
            began = time.monotonic()
            try:
                await _run("nice", "-n", "10", "ffmpeg", "-v", "error", "-y", "-i", c.file,
                           "-filter_complex", fc, "-map", "[v]", "-an", "-c:v", "libx264",
                           "-preset", "veryfast", "-crf", "20", "-g", "30", "-r", "30",
                           "-movflags", "+faststart", str(out))
            except Exception as exc:
                self.log(f"Clip #{c.id}: slow motion failed: {exc}")
                return
            c.slow_file = str(out)
            c.slow_duration = await _duration(out)
            lead = b - a if b - a > 0.05 else 0.0
            c.slow_span = [round(lead, 3), round(lead + (e - b) / s.slow_factor, 3)]
            self._save_index()
            self.log(f"Clip #{c.id} slow motion ready ({c.slow_duration:.1f} s, "
                     f"{s.slow_interp}, {time.monotonic() - began:.0f} s to render)")

    async def _wait_new_replay(self, before: str | None) -> str:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            last = await asyncio.to_thread(self.obs.try_call, "GetLastReplayBufferReplay")
            path = (last or {}).get("savedReplayPath")
            if path and path != before and Path(path).exists():
                size = -1
                while Path(path).stat().st_size != size:       # still being written
                    size = Path(path).stat().st_size
                    await asyncio.sleep(0.2)
                return path
        raise RuntimeError("OBS did not save the replay buffer (is it running?)")

    def _toast(self, text: str, seconds: float = 4.0):
        async def run():
            await asyncio.to_thread(self.obs.set_toast, text)
            try:
                await asyncio.sleep(seconds)
            finally:
                await asyncio.to_thread(self.obs.set_toast, None)
        if self._toast_task and not self._toast_task.done():
            self._toast_task.cancel()
        self._toast_task = asyncio.create_task(run())

    # ── playback ──────────────────────────────────────────────────────────
    def replay(self, ids: list[int] | None = None, title: str = "Replay") -> int:
        """Plays the given cuts (all non-voided cuts when ids is None) on air."""
        if ids is None:
            chosen = [c for c in self.clips if c.status == "ready" and not c.voided]
        else:
            by_id = {c.id: c for c in self.clips}
            chosen = [by_id[i] for i in ids if i in by_id and by_id[i].status == "ready"]
        if chosen:
            self._start_flow(self._reel(chosen, title, mark_aired=False))
        return len(chosen)

    def stop_replay(self):
        if self._flow and not self._flow.done():
            self._flow.cancel()

    def _start_flow(self, coro):
        if self._flow and not self._flow.done():
            self._flow.cancel()
        self._flow = asyncio.create_task(coro)

    async def _reel(self, clips: list[Clip], title: str, mark_aired: bool):
        if self.s.slowmo:
            waiting = [self._slow_tasks[c.id] for c in clips
                       if c.id in self._slow_tasks and not self._slow_tasks[c.id].done()]
            if waiting:
                self.log(f"{title}: waiting for {len(waiting)} slow-motion render(s)")
                await asyncio.wait(waiting, timeout=self.s.slow_wait)
        # (file, duration, slow span) per clip: slow version when it is there
        plays = [(c.slow_file, c.slow_duration, c.slow_span)
                 if self.s.slowmo and c.slow_file and Path(c.slow_file).exists()
                 else (c.file, c.duration, []) for c in clips]
        self._reel_n += 1
        lst = self.reel_dir / f"reel{self._reel_n:03d}.txt"
        reel = self.reel_dir / f"reel{self._reel_n:03d}.mp4"
        lst.write_text("".join(f"file '{f}'\n" for f, _, _ in plays))
        await _run("ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                   "-map", "0:v:0", "-an", "-c", "copy", "-movflags", "+faststart", str(reel))
        starts, acc = [], 0.0
        for _, dur, _ in plays:
            starts.append(acc)
            acc += dur
        total = acc
        slow = [[starts[i] + x for x in span] for i, (_, _, span) in enumerate(plays)]
        n_slow = sum(1 for _, _, sp in plays if sp)
        self.log(f"{title}: {len(clips)} clip(s), {n_slow} in slow motion, {total:.0f} s on air")
        o = self.obs
        try:
            await o.acall("SetInputSettings", inputName=oc.IN_REEL,
                          inputSettings={"local_file": str(reel), "is_local_file": True})
            await o.acall("TriggerMediaInputAction", inputName=oc.IN_REEL,
                          mediaAction="OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART")
            await self._caption(clips[0], 0, len(clips))
            shown, slow_on = 0, False
            await o.acall("SetCurrentProgramScene", sceneName=oc.SCENE_REPLAY)
            self.on_air = {"title": title, "index": 1, "count": len(clips), "clip": clips[0].id}
            began = time.monotonic()
            while time.monotonic() - began < total + 4:
                await asyncio.sleep(0.1)
                st = await o.acall("GetMediaInputStatus", inputName=oc.IN_REEL)
                cur = (st.get("mediaCursor") or 0) / 1000.0
                if st.get("mediaState") == "OBS_MEDIA_STATE_ENDED" or \
                        (cur >= total - 0.12 and time.monotonic() - began > 1.0):
                    break
                idx = max(i for i, s in enumerate(starts) if s <= cur + 0.05)
                if idx != shown:
                    shown = idx
                    await self._caption(clips[idx], idx, len(clips))
                    self.on_air.update(index=idx + 1, clip=clips[idx].id)
                in_slow = bool(slow[idx]) and slow[idx][0] <= cur < slow[idx][1]
                if in_slow != slow_on:
                    slow_on = in_slow
                    await self._badge(idx, len(clips), in_slow)
                    self.on_air["slow"] = in_slow
            if mark_aired:
                for c in clips:
                    c.aired = True
                self._save_index()
        finally:
            self.on_air = None
            # synchronous: must happen even when this flow is being cancelled
            o.try_call("SetCurrentProgramScene", sceneName=oc.SCENE_LIVE)

    async def _caption(self, c: Clip, idx: int, count: int):
        o = self.obs
        await o.acall("SetInputSettings", inputName=oc.IN_CAPTION,
                      inputSettings={"text": f"{c.label}    R{c.round} {c.moments[0].clock}"})
        await o.acall("SetInputSettings", inputName=oc.IN_BAR,
                      inputSettings={"color": oc.BLUE if c.corner == "blue" else oc.RED})
        await self._badge(idx, count, False)

    async def _badge(self, idx: int, count: int, slow: bool):
        text = f"◉ SLOW MO  {idx + 1}/{count}" if slow else f"▶ REPLAY  {idx + 1}/{count}"
        await self.obs.acall("SetInputSettings", inputName=oc.IN_BADGE, inputSettings={"text": text})

    # ── panel ─────────────────────────────────────────────────────────────
    def snapshot(self) -> dict:
        return {"clips": [c.to_json() for c in self.clips], "on_air": self.on_air,
                "settings": asdict(self.s)}


async def _run(*cmd: str) -> None:
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.PIPE)
    _, err = await p.communicate()
    if p.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {err.decode(errors='replace')[-300:]}")


async def _duration(path: Path) -> float:
    p = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path),
        stdout=asyncio.subprocess.PIPE)
    out, _ = await p.communicate()
    try:
        return float(out.decode().strip())
    except ValueError:
        return 0.0

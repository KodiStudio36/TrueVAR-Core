"""Highlights plugin: clip ranking / reel planning, the engine against a fake
OBS (real ffmpeg on a synthetic video), and the livestream automation's
break / fight-end playback (scene switches, deadline, cancel).

    python tests/test_highlights.py
"""
import asyncio
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plugins.tkstrike.highlights import media  # noqa: E402
from plugins.tkstrike.highlights.clips import Clip, Moment, plan_break, plan_fight, priority, short_name  # noqa: E402
from plugins.tkstrike.highlights.engine import HighlightsEngine, Reel, clock_seconds  # noqa: E402
from plugins.tkstrike.highlights.settings import HighlightsSettings  # noqa: E402
from plugins.tkstrike.livestream_extension import automation as auto  # noqa: E402
from plugins.tkstrike.livestream_extension.settings import TkStrikeSettings  # noqa: E402

failures = 0


def check(cond, msg):
    global failures
    print(("OK   " if cond else "FAIL ") + msg)
    failures += not cond


_log = lambda *a, **k: None  # noqa: E731
LOG = SimpleNamespace(info=_log, warning=_log, error=_log, debug=_log)
TMP = Path(tempfile.mkdtemp(prefix="hl_test_"))


_PTS = {"punch": 1, "trunk": 2, "head": 3, "turning_trunk": 4, "turning_head": 5, "gamjeom": 0, "decision": 0}


def clip(id, rnd=1, corner="blue", techs=("head",), status="ready", dur=8.0):
    c = Clip(id=id, match_id="1", round=rnd, corner=corner, athlete="X",
             moments=[Moment(corner, t, _PTS[t], rnd, "1:00", 0) for t in techs],
             status=status, file=f"/x/{id}.mp4", duration=dur)
    return c


# ── pure planning ─────────────────────────────────────────────────────────
def test_planning():
    check(clock_seconds("0:45") == 45 and clock_seconds("01:05") == 65 and clock_seconds("7") == 7,
          "clock strings → seconds")
    check(clock_seconds("") is None and clock_seconds("x:1") is None, "bad clock → None")
    check(short_name("DANIEL KULIA") == "D. KULIA" and short_name("KULIA") == "KULIA", "short names")

    head, turning, combo = clip(1), clip(2, techs=("turning_head",)), clip(3, techs=("head", "head"))
    check(priority(turning) > priority(head), "turning kick ranks above a head kick")
    check(priority(combo) > priority(head), "two kicks in one clip rank above one")
    check(priority(head, winner="blue") > priority(clip(4, corner="red")), "the winner's kick ranks higher")
    check(priority(clip(5, rnd=3)) > priority(clip(6, rnd=1)), "a later round breaks ties")

    cs = [clip(1, dur=8), clip(2, techs=("turning_head",), dur=8), clip(3, dur=8)]
    check([c.id for c in plan_break(cs, 30, False)] == [3, 1, 2],
          "break: all clips when they fit — the least important opens, then fight order")
    check([c.id for c in plan_break(cs, 17, False)] == [1, 2], "break: the best that fit, in fight order")
    check(plan_break(cs, 5, False) == [], "break: nothing when no clip fits")
    voided = clip(4)
    voided.voided = True
    check([c.id for c in plan_break(cs + [voided, clip(5, status="saving")], 99, False)] == [3, 1, 2],
          "voided / unfinished clips never play")
    check([c.id for c in plan_fight(cs + [clip(6, corner="red")], "red")] == [3, 2, 6, 1],
          "fight: the least important opens, then best first (turning, then the winner's)")

    # tiers: kick > punch > body kick > decision, whatever the points
    punch, trunk, dec = clip(7, techs=("punch",)), clip(8, techs=("trunk",)), clip(9, techs=("decision",))
    check(priority(clip(10, rnd=1)) > priority(punch, winner="blue") > priority(trunk) > priority(dec),
          "kick > punch > body kick > round decision")
    check(clip(11, techs=("punch", "head")).kind == "kick" and clip(12, techs=("turning_trunk",)).kind == "turning",
          "a clip ranks by its best moment; a turning body kick is a turning kick")

    # flurries: kicks right after each other (a double kick, both fighters at once)
    def kicks_at(id, times, corners=None, techs=None):
        corners = corners or ["blue"] * len(times)
        techs = techs or ["trunk"] * len(times)
        return Clip(id=id, match_id="1", round=1, corner="blue", athlete="X", status="ready", file="/x", duration=8,
                    moments=[Moment(c, t, _PTS[t], 1, "", tt) for c, t, tt in zip(corners, techs, times)])
    dbl = kicks_at(20, (0, 0.6))
    check(dbl.kind == "flurry" and dbl.technique == "DOUBLE KICK", "two body kicks 0.6 s apart → double kick")
    exch = kicks_at(21, (0, 0.5), ["blue", "red"])
    check(exch.kind == "flurry" and exch.technique == "KICK EXCHANGE", "both fighters kicking at once → kick exchange")
    check(kicks_at(22, (0, 0.5, 1.2)).technique == "3-KICK COMBO", "three quick kicks → combo")
    check(kicks_at(23, (0, 2.0, 4.0)).kind == "trunk", "body kicks seconds apart are no flurry")
    check(kicks_at(24, (0, 0.4), techs=["trunk", "punch"]).kind == "punch", "a kick + a punch is no flurry")
    check(priority(clip(25, techs=("turning_trunk",))) > priority(dbl) > priority(clip(26, techs=("head",))),
          "turning kick > flurry > head kick")
    check(kicks_at(27, (0, 0.5), techs=["trunk", "turning_head"]).kind == "turning",
          "a flurry with a turning kick ranks as turning")
    # slow motion only on the quick kicks, not over the seconds around them
    mixed = kicks_at(28, (0, 3.0, 3.5), techs=["head", "trunk", "trunk"])
    mixed.marks = [2.0, 5.0, 5.5]
    check(mixed.kind == "flurry" and mixed.focus_marks() == [5.0, 5.5], "slow part: the double kick only")
    lone = kicks_at(29, (0, 3.0), techs=["trunk", "head"])
    lone.marks = [2.0, 5.0]
    check(lone.focus_marks() == [5.0], "no flurry: slow part on the best kick")
    check(dbl.slow_motion, "flurries get slow motion")

    # fill the break: fillers as long as they fit, then the best once more before the decision
    k1, k2 = clip(1, techs=("turning_head",), dur=6), clip(2, dur=6)
    gjc, dc = clip(3, techs=("gamjeom",), dur=6), clip(4, techs=("decision",), dur=6)
    check([c.id for c in plan_break([k1, k2, gjc, dc], 60, False, 20, fill=True)] == [3, 1, 2, 1, 4],
          "fill: gam-jeom opens, kicks, the best kick again, decision last")
    check([c.id for c in plan_break([k1, k2, gjc, dc], 25, False, 20, fill=True)] == [3, 1, 2, 4],
          "fill: no encore when it does not fit")
    check([c.id for c in plan_break([k1, k2, gjc, dc], 60, False, 12)] == [2, 1],
          "without fill: fillers only up to the target")
    check(not dec.slow_motion and punch.slow_motion, "the decision plays at real speed")
    check(clip(13, techs=("punch", "head")).technique == "COMBO · HEAD KICK", "combo name")

    # fillers only up to the target
    kicks = [clip(1, dur=6), clip(2, dur=6)]
    fill = [clip(3, techs=("trunk",), dur=6), clip(4, techs=("trunk",), dur=6), clip(5, techs=("decision",), dur=6)]
    check([c.id for c in plan_break(kicks + fill, 60, False, target_s=20)] == [4, 1, 2, 3],
          "break: body kicks fill the reel up to 20 s, then stop (one of them opens)")
    check([c.id for c in plan_break([clip(1, dur=6)] + fill[2:], 60, False, target_s=20)] == [1, 5],
          "break: the round decision fills when nothing else is left")
    check([c.id for c in plan_break(kicks * 1 + [clip(6, dur=6), clip(7, techs=("punch",), dur=6)] + fill,
                                    60, False, target_s=20)] == [7, 1, 2, 6],
          "break: no fillers when kicks and punches give 20 s")
    check([c.id for c in plan_fight([clip(5, techs=("decision",), dur=6), clip(3, techs=("trunk",), dur=6),
                                     clip(2, techs=("punch",), dur=6), clip(1, dur=6)], None, False, 20)]
          == [3, 1, 2, 5], "fight: the filler opens, then kick, punch, decision last")

    # play order: punches never back to back, the decision last
    th, tb = clip(1, techs=("turning_head",), dur=5), clip(2, techs=("turning_trunk",), dur=5)
    p1, p2 = clip(3, techs=("punch",), dur=3), clip(4, techs=("punch",), dur=3)
    d = clip(5, techs=("decision",), dur=5)
    want = [4, 1, 3, 2, 5]
    check([c.id for c in plan_break([th, tb, p1, p2, d], 60, False, target_s=20)] == want,
          "break: punch (opener), turning head, punch, turning body, decision")
    check([c.id for c in plan_fight([d, p2, p1, tb, th], None, False, 20)] == want,
          "fight: the same order")
    p0 = clip(0, techs=("punch",), dur=3)
    check([c.id for c in plan_break([p0, th, p1], 60, False)] == [3, 1, 0], "a punch may open the reel")
    gj = clip(6, techs=("gamjeom",), dur=8)
    check([c.id for c in plan_break([p1, p2, gj, d], 60, False, target_s=30)] == [4, 6, 3, 5],
          "a filler goes between punches when nothing better is left; decision still last")
    check(priority(clip(7, techs=("trunk",))) > priority(gj) > priority(d) and not gj.slow_motion,
          "gam-jeom: below body kicks, above the decision, real speed")


# ── fake OBS ──────────────────────────────────────────────────────────────
class FakeOBS:
    def __init__(self, source_video: Path):
        self.src = source_video
        self.connected, self.client = True, object()
        self.program = "Main Scene"
        self.calls: list = []
        self.last_replay = None
        self.n = 0
        self.media_t0 = None
        self.media_len = 0.0
        self.transition = None
        self.switches: list = []

    def call(self, name, **d):
        self.calls.append((name, d))
        if name == "SaveReplayBuffer":
            self.n += 1
            dst = TMP / f"Replay {self.n}.mkv"
            shutil.copy(self.src, dst)
            self.last_replay = str(dst)
            return {}
        if name == "GetLastReplayBufferReplay":
            return {"savedReplayPath": self.last_replay} if self.last_replay else {}
        if name == "GetCurrentProgramScene":
            return {"currentProgramSceneName": self.program}
        if name == "GetReplayBufferStatus":
            return {"outputActive": True}
        if name == "SetInputSettings" and "local_file" in d.get("inputSettings", {}):
            self.media_len = float(subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                 d["inputSettings"]["local_file"]], capture_output=True, text=True).stdout or 0)
            return {}
        if name == "TriggerMediaInputAction":
            self.media_t0 = time.monotonic()
            return {}
        if name == "GetMediaInputStatus":
            cur = time.monotonic() - (self.media_t0 or time.monotonic())
            ended = cur >= self.media_len
            return {"mediaCursor": int(min(cur, self.media_len) * 1000),
                    "mediaState": "OBS_MEDIA_STATE_ENDED" if ended else "OBS_MEDIA_STATE_PLAYING"}
        return {}

    def try_call(self, name, **d):
        try:
            return self.call(name, **d)
        except Exception:
            return None

    # OBSAdapter API used by the automation
    def set_transition(self, name):
        self.transition = name

    def set_scene(self, name):
        self.switches.append((name, self.transition))
        self.program = name


class Broadcaster:
    def __init__(self):
        self.events = []

    async def emit_to_namespace(self, event, data):
        self.events.append((event, data))


def settings(**kw):
    base = dict(clips_dir=str(TMP / "clips"), pre_roll_s=3, post_roll_s=0.5, merge_gap_s=1.0,
                video_delay_s=0, slow_motion=True, slow_motion_quality="fast", replay_buffer_s=20)
    base.update(kw)
    return HighlightsSettings(**base)


STATE = {"match_id": "101", "round": 1, "clk": "1:10", "state": "fight",
         "blue": {"name": "DANIEL KULIA"}, "red": {"name": "KAROL LEGEMZA"}}


async def test_engine(video: Path):
    obs, bc = FakeOBS(video), Broadcaster()
    e = HighlightsEngine(obs, bc, settings(), LOG)
    e.dir.mkdir(parents=True, exist_ok=True)
    (e.dir / "reels").mkdir(exist_ok=True)
    e.replay_buffer_active = True
    await e.on_new_fight(dict(STATE))

    await e.on_score("blue", {"p_type": "3", "round": 1})
    await e.on_pause({})
    e._paused_since -= 5                                                 # clock stopped 5 s ago
    await e.on_score("red", {"p_type": "1", "round": 1})                # operator's punch: no clip
    await e.on_resume({})
    check(len(e.clips) == 1 and e.clips[0].athlete == "D. KULIA",
          "head kick → clip, punch added while the clock was stopped → none")
    await asyncio.sleep(0.1)
    await e.on_score("red", {"p_type": "6", "round": 1})                # within merge gap
    check(len(e.clips) == 1 and len(e.clips[0].moments) == 2, "a kick right after another → same clip")
    check(e.clips[0].athlete == "D. KULIA / K. LEGEMZA", "both athletes named")
    await asyncio.sleep(1.5)
    await e.on_score("red", {"p_type": "3", "round": 1})                # separate clip
    await asyncio.sleep(0.05)
    await e.on_score("red", {"p_type": "6", "bonus": True, "points": 2, "round": 1})
    check(e.clips[1].turning and e.clips[1].points == 5, "turning bonus upgrades the clip")

    await asyncio.sleep(1.2)                                             # clip 2 is being cut
    obs.program = "IVR Scene"                                            # main view not on air
    e._log_scene()
    await e.on_score("blue", {"p_type": "3", "round": 1})
    await asyncio.sleep(1.2)
    obs.program = "Main Scene"
    e._log_scene()
    await asyncio.wait([t for t in e._save_tasks.values()], timeout=20)
    check([c.status for c in e.clips] == ["ready", "ready", "failed"],
          "clips cut; none while the main view was off air")
    c1 = e.clips[0]
    check(Path(c1.file).exists() and 3 <= c1.duration <= 6, f"clip file cut ({c1.duration:.1f} s)")
    check(len(c1.marks) == 2 and 0 < c1.marks[0] < c1.marks[1] < c1.duration, f"kick marks {c1.marks}")
    check(not list(TMP.glob("Replay *.mkv")), "OBS replay files deleted after the cut")

    await asyncio.wait([t for t in e._slow_tasks.values()], timeout=60)
    check(all(c.slow_file and Path(c.slow_file).exists() for c in e.clips[:2]), "slow-motion versions made")
    check(c1.slow_duration > c1.duration, "slow version is longer")

    # break: deadline from the break clock
    await e.on_start_break({})
    await e.on_clock({"clk": "0:40"})
    left = e.break_seconds_left()
    check(left is not None and 39 < left <= 40, "break end from the break clock")
    e.apply_settings(settings(fill_break=False))
    reel = await e.prepare("round", ready_by=time.monotonic())
    check(reel is not None and sorted(c.id for c in reel.clips) == [1, 2] and Path(reel.file).exists(),
          "round reel: both clips of the round")
    e.apply_settings(settings())
    reel_f = await e.prepare("round", ready_by=time.monotonic())
    check(reel_f is not None and {c.id for c in reel_f.clips} == {1, 2} and len(reel_f.clips) == 3,
          "filled break: the best clip once more")
    e.discard(reel_f)
    e.apply_settings(settings(fill_break=False))
    check(abs(reel.duration - (c1.slow_duration + e.clips[1].slow_duration)) < 0.01, "reel uses slow versions")
    await e.on_clock({"clk": "0:04"})
    check(await e.prepare("round", ready_by=time.monotonic()) is None, "no reel when the break is almost over")

    # correction removes a clip and its files
    files = e.clips[1].files()
    await e.on_correction({"corner": "red", "undo": "head", "round": 1})
    check(e.clips[1].voided and not any(Path(f).exists() for f in files), "point taken away → clip deleted")

    # slow motion off → real-speed files
    e.apply_settings(settings(slow_motion=False))
    reel2 = await e.prepare("fight", ready_by=time.monotonic())
    check(reel2 and reel2.clips == [c1] and abs(reel2.duration - c1.duration) < 0.01,
          "slow motion off → real-speed clip")

    # play with the badge
    e.cue(reel2)
    await e.play(reel2)
    infos = [d["data"] for ev, d in bc.events if ev == "highlight_info"]
    await asyncio.sleep(0.05)
    infos = [d["data"] for ev, d in bc.events if ev == "highlight_info"]
    check(infos and infos[0]["visible"] and "HEAD KICK" in infos[0]["title"], "badge shown with the clip")
    check(infos[-1] == {"visible": False}, "badge hidden after the reel")

    # new fight deletes the old clips
    old = c1.files()
    await e.on_new_fight({**STATE, "match_id": "102"})
    check(not e.clips and not any(Path(f).exists() for f in old), "new fight → earlier clips deleted")
    await e.stop()


async def test_capture():
    """Which moments get a clip (saving never starts: long post-roll, no ffmpeg)."""
    e = HighlightsEngine(FakeOBS(Path("/dev/null")), Broadcaster(),
                         settings(post_roll_s=6, merge_gap_s=0, min_highlights_per_round=4,
                                  max_trunks_per_round=2), LOG)
    await e.on_new_fight(dict(STATE))
    kinds = lambda: [c.kind for c in e.clips if not c.voided]  # noqa: E731
    await e.on_score("blue", {"p_type": "1", "round": 1})
    check(kinds() == ["punch"], "a live punch → clip")
    for _ in range(3):
        await e.on_score("red", {"p_type": "2", "round": 1})
    check(kinds() == ["punch", "trunk", "trunk"], "body kicks fill while the round is short, at most 2")
    await e.on_score("red", {"tech": "turning_trunk", "bonus": True, "points": 2, "round": 1})
    check(kinds() == ["punch", "trunk", "trunk", "turning"] and e.clips[-1].moments[0].tech == "turning_trunk",
          "turning bonus on a body kick that was not cut → it is cut now")
    await e.on_score("blue", {"p_type": "3", "round": 1})
    await e.on_score("blue", {"p_type": "1", "round": 1})
    check(kinds() == ["punch", "turning", "kick", "punch"], "4 kicks / punches → the body-kick fillers are deleted")
    await e.on_score("red", {"p_type": "2", "round": 1})
    check(len(kinds()) == 4, "no more body kicks once the round has enough")
    await e.on_score("red", {"p_type": "2", "round": 2})
    check(kinds()[-1] == "trunk", "a new round starts counting again")
    await e.on_correction({"corner": "red", "undo": "turning_trunk", "round": 1})
    check([m.tech for c in e.clips if c.round == 1 and c.corner == "red" and not c.voided
           for m in c.moments] == ["trunk"], "turning bonus taken away → body kick again")
    await e.on_round_end({"round": 2, "winner": "red"})
    await e.on_round_end({"round": 2, "winner": "red"})
    dec = [c for c in e.clips if c.kind == "decision"]
    check(len(dec) == 1 and dec[0].post_s == e.s.decision_post_s and dec[0].athlete == "K. LEGEMZA",
          "round decision → one real-speed filler clip")
    t0 = time.monotonic()
    e._scene_log = [(t0 - 60, "Main Scene")]
    check(e.main_on_air_since(t0 - e.s.decision_pre_s) <= t0 - min(1.5, dec[0].pre_s),
          "a decision clip (1 s lead-in) passes the main-view check")
    await e.on_start_break({})
    await e.on_score("blue", {"p_type": "1", "round": 2})
    check(len([c for c in e.clips if not c.voided]) == 6, "nothing is cut in the break")
    await e.stop()


async def test_flurry_capture():
    """A body kick that was not cut joins a kick right after it."""
    e = HighlightsEngine(FakeOBS(Path("/dev/null")), Broadcaster(),
                         settings(post_roll_s=6, min_highlights_per_round=0), LOG)
    await e.on_new_fight(dict(STATE))
    await e.on_score("blue", {"p_type": "2", "round": 1})        # not cut (round has enough)
    e._skipped_trunks[-1].t -= 3
    await e.on_score("red", {"p_type": "2", "round": 1})         # not cut, 3 s later: no flurry
    check(not e.clips and len(e._skipped_trunks) == 2, "body kicks seconds apart: no clip")
    e._skipped_trunks[-1].t -= 0.5
    await e.on_score("blue", {"p_type": "2", "round": 1})        # 0.5 s after red's
    c = e.clips[-1] if e.clips else None
    check(c is not None and c.kind == "flurry" and len(c.moments) == 2 and c.technique == "KICK EXCHANGE",
          "two body kicks right after each other → a kick-exchange clip with both")
    check(c is not None and c.athlete == "D. KULIA / K. LEGEMZA", "both athletes of the exchange named")
    e._skipped_trunks.clear()
    await e.on_score("red", {"p_type": "2", "round": 2})
    e._skipped_trunks[-1].t -= 0.8
    await e.on_score("red", {"p_type": "3", "round": 2})         # head kick right after a body kick
    h = e.clips[-1]
    check(h.kind == "flurry" and h.technique == "DOUBLE KICK" and [m.tech for m in h.moments] == ["trunk", "head"],
          "body kick + head kick right after → double kick")
    e._skipped_trunks.append(Moment("blue", "trunk", 2, 3, "", time.monotonic() - 3))
    await e.on_score("blue", {"p_type": "3", "round": 3})
    check([m.tech for m in e.clips[-1].moments] == ["head"], "a body kick seconds before stays out")
    await e.stop()


async def test_gamjeom_cut(video: Path):
    """The gam-jeom clip keeps the foul and the referee's signal, not the talk between."""
    e = HighlightsEngine(FakeOBS(video), Broadcaster(), settings(gamjeom_pre_s=4), LOG)
    src = TMP / "gj_src.mp4"
    await media.cut_tail(str(video), str(src), 16.0)
    t0 = 100.0
    m = Moment("red", "gamjeom", 0, 1, "", t0, given=t0 + 8)
    c = Clip(id=50, match_id="1", round=1, corner="red", athlete="X", moments=[m], status="ready",
             file=str(src), duration=await media.duration(src), marks=[4.0], pre_s=4, post_s=0.5)
    await e._foul_and_signal(c)
    check(5.5 < c.duration < 8.0, f"gam-jeom clip: foul + signal ({c.duration:.1f} s from 16 s)")
    m2 = Moment("red", "gamjeom", 0, 1, "", t0, given=t0 + 1.5)
    src2 = TMP / "gj_src2.mp4"
    await media.cut_tail(str(video), str(src2), 7.0)
    c2 = Clip(id=51, match_id="1", round=1, corner="red", athlete="X", moments=[m2], status="ready",
              file=str(src2), duration=await media.duration(src2), marks=[4.0], pre_s=4, post_s=0.5)
    before = c2.duration
    await e._foul_and_signal(c2)
    check(abs(c2.duration - before) < 0.1, "a gam-jeom right after the stop: one piece, nothing cut out")


async def test_gamjeom_save(video: Path):
    """Through the real save: the signal after the stop must survive the tail trim."""
    e = HighlightsEngine(FakeOBS(video), Broadcaster(), settings(gamjeom_pre_s=4), LOG)
    e.dir.mkdir(parents=True, exist_ok=True)
    e.replay_buffer_active = True
    now = time.monotonic()
    m = Moment("red", "gamjeom", 0, 1, "", now - 6.5, given=now - 3.5)     # 6.5 s stop, given after 3 s
    c = Clip(id=60, match_id="1", round=1, corner="red", athlete="X", moments=[m], pre_s=4, post_s=0.5)
    await e._save(c)
    check(c.status == "ready" and 6.5 < c.duration < 8.5,
          f"saved gam-jeom: foul + signal kept ({c.duration:.1f} s, ~7.5 expected)")


async def test_cue_plays_at_once(video: Path):
    """The reel starts with the switch (its least important clip opens it)."""
    obs = FakeOBS(video)
    e = HighlightsEngine(obs, Broadcaster(), settings(), LOG)
    e.overlay_delay = 2.0
    check(e.stats_gap() == 3.0, "pause after the stats = overlay Render Delay + 1 s")
    clip_file = TMP / "st_clip.mp4"
    await media.cut_tail(str(video), str(clip_file), 2.0)
    reel = Reel("round", [clip(1)], str(clip_file), [(str(clip_file), 2.0, None)])
    e.cue(reel)
    acts = [d["mediaAction"].rsplit("_", 1)[-1] for n, d in obs.calls if n == "TriggerMediaInputAction"]
    check(acts == ["RESTART"], "cue: plays from the start, no hold")


async def test_gamjeom():
    e = HighlightsEngine(FakeOBS(Path("/dev/null")), Broadcaster(),
                         settings(post_roll_s=6, gamjeom_max_stop_s=10, gamjeom_resume_s=5), LOG)
    await e.on_new_fight(dict(STATE))
    gjs = lambda: [c for c in e.clips if c.kind == "gamjeom" and not c.voided]  # noqa: E731

    await e.on_pause({})
    e._paused_since -= 3
    await e.on_gamjeom({"corner": "red", "delta": 1, "round": 1})
    e._gamjeom.given -= 1
    await e.on_resume({})
    check(len(gjs()) == 1 and gjs()[0].corner == "red" and gjs()[0].athlete == "K. LEGEMZA",
          "clear gam-jeom (short stop, restart right after) → clip of the penalised athlete")
    c = gjs()[0]
    check(c.pre_s == e.s.gamjeom_pre_s and abs(c.moments[0].t - (time.monotonic() - 3)) < 0.2,
          "gam-jeom clip starts before the clock stopped")

    await e.on_pause({})
    e._paused_since -= 4
    await e.on_gamjeom({"corner": "blue", "delta": 1, "round": 1})
    e._gamjeom.given -= 8                        # long talk after the gam-jeom
    e._paused_since -= 8
    await e.on_resume({})
    check(len(gjs()) == 1, "long stop after the gam-jeom → no clip")

    await e.on_pause({})
    e._paused_since -= 15                        # decided after a long stop
    await e.on_gamjeom({"corner": "blue", "delta": 1, "round": 1})
    await e.on_resume({})
    check(len(gjs()) == 1, "gam-jeom after a long stop → no clip")

    await e.on_pause({})
    await e.on_gamjeom({"corner": "blue", "delta": 1, "round": 1, "via": "ivr"})
    await e.on_resume({})
    check(len(gjs()) == 1, "gam-jeom from a video replay → no clip")

    await e.on_gamjeom({"corner": "red", "delta": -1, "round": 1})
    check(gjs() == [] and c.voided, "gam-jeom taken away → its clip deleted")

    # after the buzzer: the clock at 0:00 counts as stopped
    await e.on_start_round({})
    await e.on_pause({})
    e._paused_since -= 3
    await e.on_gamjeom({"corner": "blue", "delta": 1, "round": 2})
    await e.on_resume({})
    check(len(gjs()) == 1, "a clear gam-jeom in round 2 → clip")
    await e.on_clock({"clk": "0:00"})
    await e.on_gamjeom({"corner": "blue", "delta": 1, "round": 2})          # officials after the buzzer
    await e.on_gamjeom({"corner": "blue", "delta": -1, "round": 2})         # …taken away again
    check(len(gjs()) == 1, "removing a gam-jeom that had no clip keeps the earlier one's clip")
    e._paused_since -= 5
    n = len(e.clips)
    await e.on_score("red", {"p_type": "1", "round": 2})                    # operator's +1 after 0:00
    check(len(e.clips) == n, "no clip for a point added after the clock ran out")
    await e.stop()


# ── automation playback ───────────────────────────────────────────────────
class FakeHL:
    def __init__(self, reel_s=1.0, scope="round", break_left=None, return_before=2.0):
        self.s = SimpleNamespace(enabled=True, return_before_break_end_s=return_before,
                                 obs_scene_highlights="Highlights Scene")
        self.reel = Reel(scope, [clip(1)], "/x/reel.mp4", [("/x/1.mp4", reel_s, None)])
        self.break_end = None if break_left is None else time.monotonic() + break_left
        self.played = self.discarded = False

    async def prepare(self, scope, ready_by):
        return self.reel

    def break_seconds_left(self):
        return None if self.break_end is None else self.break_end - time.monotonic()

    def cue(self, reel):
        pass

    def discard(self, reel):
        self.discarded = True

    async def play(self, reel, stop_when=lambda: False):
        self.played = True
        t0 = time.monotonic()
        while time.monotonic() - t0 < reel.duration:
            if stop_when():
                return
            await asyncio.sleep(0.02)


def automation(hl):
    obs = FakeOBS(Path("/dev/null"))
    a = auto.TkStrikeStreamAutomation(obs, Broadcaster(), TkStrikeSettings(), LOG)
    a._current_scene = "main"
    a.highlights = lambda: hl
    return a, obs


async def test_automation():
    hl = FakeHL(reel_s=0.3)
    a, obs = automation(hl)
    await a._play_highlights(asyncio.create_task(hl.prepare("round", 0)))
    check(obs.switches == [("Highlights Scene", "Stinger"), ("Main Scene", "Stinger")],
          f"reel: stinger in, stinger back ({obs.switches})")

    hl = FakeHL(reel_s=30, break_left=2.3, return_before=2.0)        # break ends first
    a, obs = automation(hl)
    t0 = time.monotonic()
    await a._play_highlights(asyncio.create_task(hl.prepare("round", 0)))
    took = time.monotonic() - t0
    check(0.2 < took < 0.6 and obs.switches[-1] == ("Main Scene", "Stinger"),
          f"stinger back {hl.s.return_before_break_end_s:.0f} s before the break ends ({took:.2f} s)")

    hl = FakeHL(reel_s=30, break_left=1.0)                            # already too late
    a, obs = automation(hl)
    await a._play_highlights(asyncio.create_task(hl.prepare("round", 0)))
    check(not obs.switches and hl.discarded, "too late in the break → no highlights")

    hl = FakeHL(reel_s=30, scope="fight")                             # next fight interrupts
    a, obs = automation(hl)
    a.start_killable_flow(a._play_highlights(asyncio.create_task(hl.prepare("fight", 0))))
    await asyncio.sleep(0.2)
    check(obs.program == "Highlights Scene", "fight highlights on air")

    async def next_flow():
        order.append(obs.program)
        a._switch_scene("main", "move")
    order = []
    a.start_killable_flow(next_flow())
    await asyncio.sleep(0.05)
    check(order == ["Main Scene"], "new fight: the stinger back runs before the next flow")
    check(obs.switches == [("Highlights Scene", "Stinger"), ("Main Scene", "Stinger")],
          "…and the next flow's switch to main does not start a second transition")

    hl = FakeHL(reel_s=30)                                             # OBS did not open the reel
    async def not_loaded(reel):
        return False
    hl.wait_loaded = not_loaded
    a, obs = automation(hl)
    await a._play_highlights(asyncio.create_task(hl.prepare("round", 0)))
    check(not obs.switches and hl.discarded and not hl.played,
          "reel not loaded by OBS → no switch to an empty highlights scene")

    a, obs = automation(None)                                          # plugin not loaded
    await a._play_highlights(None)
    check(not obs.switches, "no highlights plugin → nothing happens")


def test_profile_requirements():
    from core.adapters import obs_adapter as oa
    home = TMP / "obs"
    prof = home / "basic" / "profiles" / "P"
    prof.mkdir(parents=True)
    (home / "user.ini").write_text("[General]\nX=1\n[Basic]\nProfile=P\nProfileDir=P\n")
    (prof / "basic.ini").write_text("[General]\nName=P\n[SimpleOutput]\nRecRB=false\nRecRBTime=20\n"
                                    "[AdvOut]\nRecRB=false\n[Video]\nBaseCX=1280\n")
    old = oa._OBS_DIR
    oa._OBS_DIR = home
    real_pids = oa._obs_pids
    oa._obs_pids = lambda: []
    try:
        a = oa.OBSAdapter("h", 1, "", LOG)
        a._apply_profile_requirements()
        check((prof / "basic.ini").read_text().count("RecRB=false") == 2, "no requirement → profile untouched")
        a.profile_requirements = {"replay_buffer": True, "replay_buffer_seconds": 30}
        a._apply_profile_requirements()
        a._apply_profile_requirements()
        txt = (prof / "basic.ini").read_text()
        check(txt.count("RecRB=true") == 2 and txt.count("RecRBTime=30") == 2 and "RecRB=false" not in txt,
              "replay buffer enabled in both output modes (once)")
        check("BaseCX=1280" in txt and txt.index("[Video]") > txt.index("RecRBTime=30"), "other sections kept")
    finally:
        oa._OBS_DIR = old
        oa._obs_pids = real_pids


async def main():
    test_planning()
    test_profile_requirements()
    video = TMP / "src.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
                    "-t", "20", "-c:v", "libx264", "-preset", "ultrafast", "-g", "60", str(video)], check=True)
    check(media.slow_plan([4.0], 6.0) == (1.7, 2.5, 4.5, 5.0), "slow-motion span: 1.5 s before the score, 0.5 s after")
    await test_engine(video)
    await test_capture()
    await test_flurry_capture()
    await test_gamjeom()
    await test_gamjeom_cut(video)
    await test_gamjeom_save(video)
    await test_cue_plays_at_once(video)
    await test_automation()


try:
    asyncio.run(main())
finally:
    shutil.rmtree(TMP, ignore_errors=True)
print("ALL PASSED" if not failures else f"{failures} FAILED")
sys.exit(1 if failures else 0)

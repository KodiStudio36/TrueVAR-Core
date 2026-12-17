"""Clip model and reel planning (pure: no OBS, no ffmpeg — see tests/test_highlights.py)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


# What a clip is worth as a highlight:
#   turning kicks > flurries (kicks right after each other: a double kick,
#   or both fighters kicking at once — body kicks count)
#   > head kicks > punches > body kicks (filler) > a clear gam-jeom (filler,
#   real speed) > the referee's round decision (filler, real speed, always
#   last in a reel).
KIND = {"head": "kick", "turning_head": "turning", "turning_trunk": "turning", "punch": "punch",
        "trunk": "trunk", "gamjeom": "gamjeom", "decision": "decision"}
TIER = {"turning": 6, "flurry": 5, "kick": 4, "punch": 3, "trunk": 2, "gamjeom": 1, "decision": 0}
KICKS = ("trunk", "head", "turning_trunk", "turning_head")
FLURRY_GAP_S = 1.2       # kicks at most this far apart (scored) are one flurry


def is_main(kind: str) -> bool:
    """Always cut and always played (the rest are fillers)."""
    return TIER[kind] >= TIER["punch"]
REFEREE_KINDS = ("gamjeom", "decision")          # referee moments: real speed, never merged
TECH_NAME = {"head": "HEAD KICK", "turning_head": "TURNING HEAD KICK", "turning_trunk": "TURNING BODY KICK",
             "punch": "PUNCH", "trunk": "BODY KICK", "gamjeom": "GAM-JEOM", "decision": "ROUND DECISION"}


@dataclass
class Moment:
    """One scored technique (or the round decision) inside a clip."""
    corner: str                 # blue / red
    tech: str                   # head / turning_head / turning_trunk / punch / trunk / gamjeom / decision
    points: int
    round: int
    clock: str                  # fight clock when it was scored, "0:35"
    t: float                    # time.monotonic() the score arrived (+ video delay = when it is on air)
                                # (gam-jeom: when the clock stopped)
    given: float = 0.0          # gam-jeom: time.monotonic() it was given


@dataclass
class Clip:
    id: int
    match_id: str
    round: int
    corner: str
    athlete: str
    moments: list[Moment] = field(default_factory=list)
    status: str = "pending"     # pending → saving → ready | failed
    file: str = ""              # real-speed cut
    duration: float = 0.0
    marks: list[float] = field(default_factory=list)   # where the kicks are inside `file` (s)
    slow_file: str = ""
    slow_duration: float = 0.0
    slow_span: tuple[float, float] | None = None       # slow-motion part inside slow_file (s)
    voided: bool = False
    pre_s: float = 0.0          # video kept before the first moment / after the last one
    post_s: float = 0.0

    # ── text ───────────────────────────────────────────────────────────────
    @property
    def points(self) -> int:
        return sum(m.points for m in self.moments)

    @property
    def turning(self) -> bool:
        return any(m.tech.startswith("turning_") for m in self.moments)

    @property
    def kicks(self) -> int:
        return sum(1 for m in self.moments if m.tech in KICKS)

    def flurry(self) -> list[int]:
        """Indexes (into moments) of the longest run of kicks each at most
        FLURRY_GAP_S after the one before — [] when there is no such pair."""
        best, run, last = [], [], None
        for i, m in enumerate(self.moments):
            if m.tech not in KICKS:
                continue
            run = run + [i] if last is not None and m.t - last <= FLURRY_GAP_S else [i]
            last = m.t
            if len(run) > len(best):
                best = run
        return best if len(best) >= 2 else []

    @property
    def kind(self) -> str:
        """turning when any kick turned, flurry for kicks right after each
        other, else the best moment's kind (a punch + head kick clip is a
        kick clip)."""
        kinds = [KIND[m.tech] for m in self.moments]
        if "turning" in kinds:
            return "turning"
        if self.flurry():
            return "flurry"
        return max(kinds, key=TIER.__getitem__, default="decision")

    def focus_marks(self) -> list[float]:
        """Where the slow motion goes (marks inside the clip): the flurry, else
        the best technique — never a slow crawl over seconds between kicks."""
        if len(self.marks) != len(self.moments) or not self.marks:
            return self.marks
        group = self.flurry()
        if group:
            return [self.marks[i] for i in group]
        best = max(range(len(self.moments)),
                   key=lambda i: (TIER[KIND[self.moments[i].tech]], self.moments[i].points))
        return [self.marks[best]]

    @property
    def slow_motion(self) -> bool:
        """Every kick / punch clip has a slow version (flurries too: the slow
        part covers all their kicks); referee moments play at real speed."""
        return self.kind not in REFEREE_KINDS

    @property
    def technique(self) -> str:
        best = max(self.moments, key=lambda m: (TIER[KIND[m.tech]], m.points))
        name = TECH_NAME[best.tech]
        n = len(self.moments)
        if self.kind == "flurry":
            group = [self.moments[i] for i in self.flurry()]
            if len({m.corner for m in group}) > 1:
                return "KICK EXCHANGE"
            return "DOUBLE KICK" if len(group) == 2 else f"{len(group)}-KICK COMBO"
        if n == 1:
            return name
        return f"{n}× {name}" if all(m.tech == best.tech for m in self.moments) else f"COMBO · {name}"

    def files(self) -> list[str]:
        return [f for f in (self.file, self.slow_file) if f]

    # ── what is played ─────────────────────────────────────────────────────
    def playable(self, slow_motion: bool) -> tuple[str, float, tuple[float, float] | None]:
        """(file, duration, slow span) — the slow version when wanted and ready
        (a round decision is always real speed: it has none)."""
        if slow_motion and self.slow_file and Path(self.slow_file).exists():
            return self.slow_file, self.slow_duration, self.slow_span
        return self.file, self.duration, None

    @property
    def is_ready(self) -> bool:
        return self.status == "ready" and not self.voided and bool(self.file)


def priority(clip: Clip, winner: str | None = None) -> float:
    """Higher = better highlight. The kind comes first (100 per tier: turning
    kick > flurry > head kick > punch > body kick > gam-jeom > round
    decision), then inside it:
        points of the clip's best technique (punch 1 … turning head 5 / 6)
      + 2 when a kick turned (the most spectacular)
      + 0.5 for each other technique in the clip (a combination or exchange)
      + 1.5 when the winner scored it (the story of the fight)
      + 0.1 per round (later = more decisive; also breaks ties)"""
    score = 100 * TIER[clip.kind]
    score += max((m.points for m in clip.moments), default=0)
    score += 2 if clip.turning else 0
    score += 0.5 * max(0, len(clip.moments) - 1)
    if winner and clip.corner == winner:
        score += 1.5
    score += 0.1 * clip.round
    return score


def plan_reel(clips: list[Clip], slow_motion: bool, *, budget_s: float | None = None,
              target_s: float = 0.0, winner: str | None = None) -> list[Clip]:
    """The clips of a reel, best first:
    1. kicks and punches, as many as fit in `budget_s` (None: all);
    2. while the reel is shorter than `target_s`: body kicks, then clear
       gam-jeoms, then the round decisions (fillers), as long as they fit.
    The play order is arrange()'s."""
    ready = [c for c in clips if c.is_ready]
    dur = {c.id: c.playable(slow_motion)[1] for c in ready}
    best = lambda c: (-priority(c, winner), c.id)  # noqa: E731
    main = sorted((c for c in ready if is_main(c.kind)), key=best)
    fill = sorted((c for c in ready if not is_main(c.kind)), key=best)
    chosen, used = [], 0.0
    for c in main:
        if budget_s is None or used + dur[c.id] <= budget_s:
            chosen.append(c)
            used += dur[c.id]
    for c in fill:
        if used >= target_s:
            break
        if budget_s is None or used + dur[c.id] <= budget_s:
            chosen.append(c)
            used += dur[c.id]
    return chosen


def _spread_punches(rest: list[Clip], after_punch: bool) -> list[Clip]:
    """`rest` in its order, but each punch after the next other clip."""
    punches = [c for c in rest if c.kind == "punch"]
    others = [c for c in rest if c.kind != "punch"]
    out = []
    if punches and (not others or (rest[0] is punches[0] and not after_punch)):
        out.append(punches.pop(0))
    for c in others:
        out.append(c)
        if punches:
            out.append(punches.pop(0))
    return out + punches                  # leftover punches: nothing left to put between them


def _punch_pairs(clips: list[Clip]) -> int:
    return sum(1 for a, b in zip(clips, clips[1:]) if a.kind == b.kind == "punch")


def arrange(clips: list[Clip], key, winner: str | None = None) -> list[Clip]:
    """Play order:
    * the least important clip opens the reel: the stinger into the
      highlights scene runs over its start, so nothing good is lost there
      (the least important punch instead, when the other one would leave
      two punches back to back);
    * then `key` order (fight order / best first), but two punches never
      follow each other while something else can sit between them — each
      punch goes after the next other clip;
    * the round decisions come last.
        turning head, turning body, punch, punch, decision
     →  punch, turning head, punch, turning body, decision"""
    base = sorted(clips, key=key)
    last = [c for c in base if c.kind == "decision"]
    rest = [c for c in base if c.kind != "decision"]
    if len(rest) < 2:
        return rest + last
    least = lambda cs: min(cs, key=lambda c: (priority(c, winner), -c.id))  # noqa: E731
    candidates = [least(rest)]
    punches = [c for c in rest if c.kind == "punch"]
    if punches and candidates[0].kind != "punch":
        candidates.append(least(punches))
    orders = []
    for opener in candidates:
        others = [c for c in rest if c is not opener]
        orders.append([opener] + _spread_punches(others, opener.kind == "punch"))
    return min(orders, key=_punch_pairs) + last


def plan_break(clips: list[Clip], budget_s: float, slow_motion: bool, target_s: float = 0.0,
               fill: bool = False) -> list[Clip]:
    """This round's clips for the time left in the break, in fight order (see
    arrange): the best that fit, fillers up to `target_s` — or, with `fill`,
    as long as they fit, and then the round's best clip once more (before the
    decision) when there is still time for it."""
    chosen = plan_reel(clips, slow_motion, budget_s=budget_s, target_s=budget_s if fill else target_s)
    out = arrange(chosen, key=lambda c: c.id)
    if fill:
        dur = lambda c: c.playable(slow_motion)[1]  # noqa: E731
        main = [c for c in chosen if is_main(c.kind)]
        if main:
            top = max(main, key=lambda c: (priority(c), -c.id))
            if sum(map(dur, out)) + dur(top) <= budget_s:
                at = next((i for i, c in enumerate(out) if c.kind == "decision"), len(out))
                out.insert(at, top)
    return out


def plan_fight(clips: list[Clip], winner: str | None, slow_motion: bool = True,
               target_s: float = 0.0) -> list[Clip]:
    """Every kick and punch of the fight, best first, then fillers up to
    `target_s` (see arrange)."""
    chosen = plan_reel(clips, slow_motion, target_s=target_s, winner=winner)
    return arrange(chosen, key=lambda c: (-priority(c, winner), c.id), winner=winner)


def short_name(name: str) -> str:
    """'DANIEL KULIA' -> 'D. KULIA' (already short names stay)."""
    parts = (name or "").split()
    if len(parts) > 1 and not parts[0].endswith("."):
        return f"{parts[0][0]}. {' '.join(parts[1:])}"
    return name or ""

"""True Kyorugi scoring: pure functions, no I/O. The plugin and its pages
use these and nothing else to count points, decide rounds and matches.

Point values (WT Competition Rules, in force from June 2026):
    punch to the trunk            1
    kick to the trunk             2
    kick to the head              3
    turning kick to the trunk     4
    turning kick to the head      6   (5 before June 2026)
    gam-jeom                      1 point to the opponent
                                  (2 for passivity in a round's last 10 s,
                                  still counted as ONE gam-jeom)
All values are settings: rule editions change them.

Match: best of three rounds. A round ends at time, by point gap (15 from
June 2026, 12 before), or when a contestant reaches the gam-jeom limit.
A tied round goes through the tie-break criteria, then superiority (the
referee's decision, entered by the operator).

Judges: each judge (TrueVAR PE) presses PUNCH or TRUNK for a corner. A
point is given when `required` different judges press the same corner and
technique within `window_ms` of the first press (PressArbiter).
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Iterable, Optional

CORNERS = ("blue", "red")
TECHNIQUES = ("punch", "trunk", "head", "turning_trunk", "turning_head")
# What a judge can press: punch, trunk, head; a double tap on trunk / head
# is the turning kick. Layouts: JUDGE_LAYOUTS in plugin.py.
JUDGE_TECHNIQUES = TECHNIQUES
TECHNIQUE_LABELS = {
    "punch": "Punch", "trunk": "Trunk", "head": "Head",
    "turning_trunk": "Turning trunk", "turning_head": "Turning head",
    "gamjeom": "Gam-jeom", "adjust": "Correction",
}
# TkStrike's point type codes (scoreboard.BLUE_SCORE / RED_SCORE p_type):
# 1 punch, 2 trunk, 3 head, 4 turning trunk, 6 turning head.
TKSTRIKE_P_TYPE = {"punch": "1", "trunk": "2", "head": "3", "turning_trunk": "4", "turning_head": "6"}

# Decision types (round and match), as on WT scoreboards.
DECISIONS = {
    "PTF": "Final score",
    "PTG": "Point gap",
    "TB": "Tie-break",
    "SUP": "Superiority",
    "PUN": "Referee's punitive declaration",
    "RSC": "Referee stops contest",
    "WDR": "Withdrawal",
    "DSQ": "Disqualification",
    "DQB": "Disqualification for unsportsmanlike behaviour",
}
MATCH_ONLY_DECISIONS = ("RSC", "WDR", "DSQ", "DQB", "PUN")


def other(corner: str) -> str:
    return "red" if corner == "blue" else "blue"


# ── Judge presses → points ──────────────────────────────────────────────

@dataclass
class Press:
    key: str            # RTDB push id
    judge: int
    corner: str
    tech: str
    t: int              # press time, ms (judge device, Firebase server time)


@dataclass
class _Group:
    corner: str
    tech: str
    t0: int
    created: float                       # processing time (seconds), for expiry
    judges: dict = field(default_factory=dict)   # judge -> press time
    awarded: bool = False


@dataclass
class Decision:
    corner: str
    tech: str
    judges: list
    t: int
    ok: bool            # True: a point was given; False: not confirmed in time


class PressArbiter:
    """Decides which judge presses are points.

    A press joins the oldest open group of the same corner + technique
    that started at most `window_ms` before it and doesn't contain that
    judge yet; otherwise it starts a new group. A group gives ONE point as
    soon as `required` different judges are in it (no waiting for the
    window to end). Presses that arrive later within the window join the
    awarded group and give nothing more: three judges pressing one punch
    is one point. A group that never reaches `required` is reported as not
    confirmed once its window (+ `grace_s` for network delay) is over.

    Two real techniques in quick succession are two groups: each judge's
    second press can't join a group that already has that judge.
    """

    def __init__(self, required: int, window_ms: int, grace_s: float = 1.5):
        self.required = max(1, int(required))
        self.window_ms = max(0, int(window_ms))
        self.grace_s = grace_s
        self._groups: list[_Group] = []

    def feed(self, press: Press, now: float) -> Optional[Decision]:
        """A new press. Returns the point it gives, if any."""
        for g in self._groups:
            if (g.corner == press.corner and g.tech == press.tech and press.judge not in g.judges
                    and 0 <= press.t - g.t0 <= self.window_ms):
                g.judges[press.judge] = press.t
                return self._maybe_award(g)
            # A press slightly EARLIER than the group's first one (clock
            # jitter between tablets) still belongs to it.
            if (g.corner == press.corner and g.tech == press.tech and press.judge not in g.judges
                    and 0 <= g.t0 - press.t <= self.window_ms
                    and max(g.judges.values()) - press.t <= self.window_ms):
                g.judges[press.judge] = press.t
                g.t0 = press.t
                return self._maybe_award(g)
        g = _Group(press.corner, press.tech, press.t, now, {press.judge: press.t})
        self._groups.append(g)
        return self._maybe_award(g)

    def _maybe_award(self, g: _Group) -> Optional[Decision]:
        if not g.awarded and len(g.judges) >= self.required:
            g.awarded = True
            return Decision(g.corner, g.tech, sorted(g.judges), g.t0, True)
        return None

    def expire(self, now: float) -> list[Decision]:
        """Closes groups whose window is over. Returns the presses that
        did NOT become a point (for the panel / judges to see)."""
        window_s = self.window_ms / 1000.0
        closed, keep = [], []
        for g in self._groups:
            if now - g.created > window_s + self.grace_s:
                if not g.awarded:
                    closed.append(Decision(g.corner, g.tech, sorted(g.judges), g.t0, False))
            else:
                keep.append(g)
        self._groups = keep
        return closed

    def reset(self) -> None:
        self._groups = []


def required_judges(judge_count: int, configured: int = 0) -> int:
    """How many judges must agree: the configured number, or a majority
    (1 of 1, 2 of 2, 2 of 3, 3 of 4, 3 of 5)."""
    if configured and configured > 0:
        return min(configured, max(1, judge_count))
    return max(1, judge_count // 2 + 1)


# ── Score of a round ────────────────────────────────────────────────────

def empty_stats() -> dict:
    return {**{t: 0 for t in TECHNIQUES}, "gamjeom": 0, "gamjeomPoints": 0, "adjust": 0}


def round_stats(events: Iterable[dict], round_no: int) -> dict:
    """{blue: stats, red: stats} of one round from the match's scoring
    events. A stats dict counts techniques, gam-jeoms RECEIVED (and the
    points they gave the opponent) and manual corrections."""
    stats = {c: empty_stats() for c in CORNERS}
    for e in events:
        if int(e.get("round") or 0) != round_no or e.get("corner") not in CORNERS:
            continue
        s = stats[e["corner"]]
        kind, count = e.get("kind"), int(e.get("count") or 1)
        if kind in TECHNIQUES:
            s[kind] += count
        elif kind == "gamjeom":
            s["gamjeom"] += count
            s["gamjeomPoints"] += count * int(e.get("value") or 1)
        elif kind == "adjust":
            s["adjust"] += int(e.get("value") or 0)
    return stats


def technique_points(stats: dict, values: dict) -> int:
    return sum(stats[t] * int(values[t]) for t in TECHNIQUES)


def round_score(stats: dict, corner: str, values: dict) -> int:
    """A corner's points in a round: its techniques, the opponent's
    gam-jeom points and corrections."""
    own, opp = stats[corner], stats[other(corner)]
    return max(0, technique_points(own, values) + opp["gamjeomPoints"] + own["adjust"])


def turning_points(stats: dict, values: dict) -> int:
    return stats["turning_trunk"] * int(values["turning_trunk"]) + stats["turning_head"] * int(values["turning_head"])


TIE_BREAK_ORDER = [
    ("turning", "more points from turning kicks"),
    ("head", "more kicks to the head"),
    ("trunk", "more kicks to the trunk"),
    ("punch", "more punches"),
    ("gamjeom", "fewer gam-jeoms"),
]


def tie_break(stats: dict, values: dict) -> tuple[Optional[str], Optional[str]]:
    """(winner, reason) of a round tied on points, by the WT criteria in
    order; (None, None) when everything is equal → superiority, decided by
    the referees (the operator enters it)."""
    for key, reason in TIE_BREAK_ORDER:
        if key == "turning":
            b, r = turning_points(stats["blue"], values), turning_points(stats["red"], values)
        elif key == "gamjeom":          # fewer is better
            b, r = -stats["blue"]["gamjeom"], -stats["red"]["gamjeom"]
        else:
            b, r = stats["blue"][key], stats["red"][key]
        if b != r:
            return ("blue" if b > r else "red"), reason
    return None, None


@dataclass
class Rules:
    values: dict
    point_gap: int = 15            # 0 = off
    gamjeom_limit: int = 5         # per round; 0 = off
    rounds: int = 3
    best_of_three: bool = True


def round_status(stats: dict, rules: Rules) -> Optional[dict]:
    """Ends a round early: point gap or gam-jeom limit. None = goes on."""
    b, r = round_score(stats, "blue", rules.values), round_score(stats, "red", rules.values)
    if rules.gamjeom_limit:
        for c in CORNERS:
            if stats[c]["gamjeom"] >= rules.gamjeom_limit:
                return {"winner": other(c), "type": "PUN", "reason": f"{rules.gamjeom_limit} gam-jeoms"}
    if rules.point_gap and abs(b - r) >= rules.point_gap:
        return {"winner": "blue" if b > r else "red", "type": "PTG", "reason": f"{rules.point_gap}-point gap"}
    return None


def decide_round_at_time(stats: dict, rules: Rules) -> dict:
    """The round's result when its time is over. winner None = tied on
    everything: superiority needed."""
    early = round_status(stats, rules)
    if early:
        return early
    b, r = round_score(stats, "blue", rules.values), round_score(stats, "red", rules.values)
    if b != r:
        return {"winner": "blue" if b > r else "red", "type": "PTF", "reason": "more points"}
    winner, reason = tie_break(stats, rules.values)
    if winner:
        return {"winner": winner, "type": "TB", "reason": reason}
    return {"winner": None, "type": "SUP", "reason": "tied: superiority decision needed"}


def summarize(events: list[dict], round_results: dict, rules: Rules, current_round: int) -> dict:
    """Everything the pages show, computed once:
        rounds: [{round, blue: {score, stats}, red: {...}, result}]
        roundsWon: {blue, red}
        total: {blue, red}       (all rounds)
        current: {blue, red}     (score of the current round)
        gamjeom: {blue, red}     (gam-jeoms in the current round)
    """
    rounds = []
    won = {"blue": 0, "red": 0}
    total = {"blue": 0, "red": 0}
    last = max([current_round] + [int(k) for k in (round_results or {})] +
               [int(e.get("round") or 0) for e in events])
    for n in range(1, max(1, last) + 1):
        stats = round_stats(events, n)
        result = (round_results or {}).get(str(n))
        row = {"round": n, "result": result}
        for c in CORNERS:
            score = round_score(stats, c, rules.values)
            row[c] = {"score": score, "stats": stats[c]}
            total[c] += score
        if result and result.get("winner") in CORNERS:
            won[result["winner"]] += 1
        rounds.append(row)
    cur = next((r for r in rounds if r["round"] == current_round), rounds[-1] if rounds else None)
    return {
        "rounds": rounds,
        "roundsWon": won,
        "total": total,
        "current": {c: (cur[c]["score"] if cur else 0) for c in CORNERS},
        "gamjeom": {c: (cur[c]["stats"]["gamjeom"] if cur else 0) for c in CORNERS},
    }


def match_winner(summary: dict, rules: Rules, rounds_done: int) -> Optional[dict]:
    """The match result once it is decided, else None.
    Best of three: the first to win 2 rounds (or more rounds once every
    round is done). Otherwise (total-points system): after the last round,
    or as soon as a round ended by point gap / gam-jeom limit."""
    won = summary["roundsWon"]
    rounds = summary["rounds"]
    if rules.best_of_three:
        need = rules.rounds // 2 + 1
        for c in CORNERS:
            if won[c] >= need:
                last = next((r["result"] for r in reversed(rounds) if r["result"]), {}) or {}
                return {"winner": c, "type": last.get("type") or "PTF",
                        "score": f"{won['blue']}-{won['red']}"}
        return None
    early = next((r["result"] for r in rounds if r["result"] and r["result"].get("type") in ("PTG", "PUN")), None)
    if early:
        return {"winner": early["winner"], "type": early["type"],
                "score": f"{summary['total']['blue']}-{summary['total']['red']}"}
    if rounds_done < rules.rounds:
        return None
    b, r = summary["total"]["blue"], summary["total"]["red"]
    if b != r:
        return {"winner": "blue" if b > r else "red", "type": "PTF", "score": f"{b}-{r}"}
    return None     # tied after all rounds: the operator decides (superiority)


def tkstrike_points(summary: dict) -> dict:
    """Per corner, TkStrike's `points` array (3 rounds), the shape
    Firebase Sync writes to match_data and archives:
        {points, hits, trunk, rotation_trunk, head, rotation_head, punch, penalties}
    `trunk` / `head` count turning kicks too, like TkStrike."""
    out = {}
    for c in CORNERS:
        rows = []
        for n in range(1, 4):
            r = next((x for x in summary["rounds"] if x["round"] == n), None)
            s = r[c]["stats"] if r else empty_stats()
            rows.append({
                "points": r[c]["score"] if r else 0,
                "hits": 0,
                "trunk": s["trunk"] + s["turning_trunk"],
                "rotation_trunk": s["turning_trunk"],
                "head": s["head"] + s["turning_head"],
                "rotation_head": s["turning_head"],
                "punch": s["punch"],
                "penalties": s["gamjeom"],
            })
        out[c] = rows
    return out


_ids = itertools.count(1)


def event_id(now_ms: int) -> str:
    """Sortable, unique within this process: <ms>-<n>."""
    return f"{now_ms:013d}-{next(_ids):04d}"

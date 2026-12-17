"""One parser for every scoreboard that speaks the TkStrike UDP text protocol:
TkStrike Gen2, TkStrike Gen3 and FOP.

Built from recordings of all three (scripts/protocol_recorder). What differs
between them is only formatting, handled in `tokens()` / `norm_clock()`:

    Gen2 / Gen3                         FOP
    lines end "...\\r\\n"                 lines end "...;\\r\\n"
    FightLoaded, win;BLUE               fightLoaded, win;blue
    clk;01:58  (pause = ticks stop)     clk;1:58;  + explicit clk;1:50;stop;
    mch round time "120"                mch round time "2:00"
    medical ij0;01:00;show              ij1/ij2;1:00;start; ... ;stop;
    (Gen3 and FOP also send sup;N and the per-round technique counts rst)

Scoring, how it really arrives
------------------------------
* `pt1;V` / `pt2;V` is a scored technique (V = points; 1 punch, 2 trunk,
  3 head, legacy 4/5/6 = turning). A manual +1 / +3 by the operator also
  arrives as pt (the scoreboard's own statistics count them the same way).
* A TURNING bonus does NOT arrive as pt. Only the score (sc1) rises again,
  0.3-1.4 s later when the judges confirm it, up to ~10 s later when the
  operator adds it, or much later after a video replay. FOP doubles the kick
  (2+2, 3+3), Gen2 adds +2 to both trunk and head.
* Gam-jeom: the opponent's score rises by 1 and wg1 changes — FOP sends sc1
  BEFORE wg1 in the same millisecond.

So score changes are reconciled per burst (packets less than `settle_s`
apart): score change = sum(pt) + gam-jeom points + rest. A positive rest
turns the most recent kick into a turning kick; a negative rest undoes one
(or removes a punch / kick); anything else is a manual correction ("adjust").
At the end of a round Gen3 / FOP send `rst` with the scoreboard's own counts,
which then replace ours for that round (a mismatch is logged).

Callbacks (same contract as the old Gen2/Gen3 parsers):
    on_stable(data)          full state dict (scoreboard.stable_update)
    on_clock(clk)            "1:58"
    on_event(name, data)     NEW_FIGHT, START_FIGHT, START_ROUND, START_BREAK,
                             WIN, BLUE_SCORE / RED_SCORE {p_type, ...}, IVR,
                             and new ones: SCORE_CORRECTION, PAUSE, RESUME,
                             MEDICAL_START, MEDICAL_END, ROUND_END,
                             GAMJEOM {corner penalized, delta, count, round},
                             SENSOR_TEST_START, SENSOR_TEST_END (hardware
                             test before the fight, Gen2 / Gen3 hwt),
                             IVR_DECISION, IVR_CLOSED, RESYNC,
                             SCOREBOARD_CONNECTED, SCOREBOARD_DISCONNECTED
The parser is synchronous and clock-injected: feed(text, now) for packets,
tick(now) regularly (the listener does it every 50 ms) to close bursts and
detect pauses on systems that do not announce them.
"""
from __future__ import annotations

import copy
import re
import time
from datetime import datetime
from typing import Callable, Optional

from plugins.tkstrike.listener.universal.countries import ALPHA3_TO_ALPHA2

INIT_STATE = "init"
READY_STATE = "ready"
FIGHT_STATE = "fight"
BREAK_STATE = "brk"

SETTLE_S = 0.08          # packets closer than this belong to one burst
BONUS_WINDOW_S = 20.0    # a turning bonus prefers a kick scored this recently
PAUSE_AFTER_S = 1.6      # Gen2 / Gen3: no clock tick for this long = paused

CORNERS = ("blue", "red")
CORNER_OF = {"1": "blue", "2": "red"}
OTHER = {"blue": "red", "red": "blue"}
PT_TECH = {1: "punch", 2: "trunk", 3: "head", 4: "turning_trunk", 5: "turning_head", 6: "turning_head"}
P_TYPE = {"punch": "1", "trunk": "2", "head": "3", "turning_trunk": "4", "turning_head": "6"}
KICK_VALUE = {"trunk": 2, "head": 3}

# Packets resolved when their burst closes (they depend on each other).
BURST_COMMANDS = {"pt1", "pt2", "sc1", "wg1", "win", "wmh", "rst"}
CLOCK_COMMANDS = {"clk", "brk", "ij0", "ij1", "ij2"}


# ── Formatting helpers ──────────────────────────────────────────────────────

def tokens(line: str) -> list[str]:
    """'pt1;2;' / 'pt1;2' -> ['pt1', '2'] (FOP adds a trailing ';')."""
    parts = [p.strip() for p in line.strip().split(";")]
    while len(parts) > 1 and parts[-1] == "":
        parts.pop()
    return parts


def norm_clock(value: str) -> str:
    """'02:00' / '2:00' -> '2:00'; anything else is returned unchanged."""
    m = re.fullmatch(r"\s*(\d+):(\d{1,2})\s*", value or "")
    return f"{int(m.group(1))}:{int(m.group(2)):02d}" if m else (value or "")


def to_seconds(value: str) -> int:
    """mch round time: '120' (Gen2/Gen3) or '2:00' (FOP) -> 120."""
    value = (value or "").strip()
    m = re.fullmatch(r"(\d+):(\d{1,2})", value)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    return _int(value)


def _int(value, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def normalize_category(category_str: str, subcategory_str: str) -> str:
    """'W -57kg' + 'Seniors' -> 'seniors_women_under_57kg' (same keys as before)."""
    category = category_str.lower().strip() if category_str else ""
    subcategory = subcategory_str.lower().strip() if subcategory_str else ""
    combined = f"{category} {subcategory}"

    if re.search(r"\bpupils?\s*1\b|\bpupils?1\b", combined):
        division = "pupils 1"
    elif re.search(r"\bpupils?\s*2\b|\bpupils?2\b", combined):
        division = "pupils 2"
    elif "youn" in combined:
        division = "youngercadets"
    elif "cad" in combined or "kad" in combined:
        division = "cadets"
    elif "jun" in combined:
        division = "juniors"
    elif "pup" in combined or "chi" in combined:
        division = "pupils"
    else:
        division = "seniors"

    gender = "men"
    if re.search(r"\b(f|w|z|ž|female|women|woman|ženy|zeny)\b", combined):
        gender = "women"

    weight_sign = "plus" if ("plus" in combined or "+" in combined) else "under"
    number_match = re.search(r"(\d+)\s*kg", combined)
    if not number_match:
        number_match = re.search(r"(?:[+\-]|plus|under)\s*(\d+)", combined)
    if not number_match:
        number_match = re.search(r"\b(\d+)\b", f"{subcategory} {category}")
    if not number_match:
        return f"{division}_{gender}_unknown"
    return f"{division}_{gender}_{weight_sign}_{number_match.group(1)}kg"


def _round_template() -> dict:
    # trunk / head count every trunk / head kick, turning ones included;
    # rotation_* is the turning subset (same meaning as the old parsers).
    return {"points": 0, "hits": 0, "trunk": 0, "rotation_trunk": 0, "head": 0,
            "rotation_head": 0, "punch": 0, "penalties": 0, "adjust": 0}


def _fighter() -> dict:
    return {"name": "", "short_name": "", "flag2": "", "flag3": "",
            "points": [_round_template() for _ in range(3)]}


# ── The engine ──────────────────────────────────────────────────────────────

class ScoreboardParser:
    def __init__(self, on_stable: Callable, on_clock: Callable, on_event: Callable, *,
                 on_log: Optional[Callable[[str, str], None]] = None,
                 settle_s: float = SETTLE_S, bonus_window_s: float = BONUS_WINDOW_S,
                 pause_after_s: float = PAUSE_AFTER_S,
                 start_fight_on_sensor_test: bool = False,
                 clock: Callable[[], float] = time.monotonic):
        self.on_stable_update = on_stable
        self.on_clock_update = on_clock
        self.on_event_trigger = on_event
        self.on_log = on_log or (lambda msg, level="info": None)
        self.settle_s = settle_s
        self.bonus_window_s = bonus_window_s
        self.pause_after_s = pause_after_s
        self.start_fight_on_sensor_test = start_fight_on_sensor_test
        self._now = clock

        self.system = ""                  # "gen2" | "gen3" | "fop" (best guess)
        self.mismatches: list[dict] = []  # rst disagreed with our own counts
        self.data: dict = {}
        self.reset_data()

        self._burst: list[tuple[str, list[str], float]] = []
        self._burst_t = 0.0
        self._burst_round_changed = False
        self._loading = False
        self._prev: Optional[dict] = None    # match before the load in progress
        self._base = {"blue": 0, "red": 0}   # current-round score before the burst
        self._wg = {"blue": 0, "red": 0}     # gam-jeoms before the burst
        self._kicks: dict[str, list[dict]] = {"blue": [], "red": []}
        self._undone_punch: dict[str, list[int]] = {"blue": [], "red": []}
        self._win_key = None
        self._last_clk: Optional[str] = None
        self._last_clocks: dict[str, tuple[str, float]] = {}
        self._round_started = 0
        self._last_tick_t = 0.0
        self.paused = False
        self._sensor_test = False         # hardware test (hwt) running

    # ── public API ────────────────────────────────────────────────────────
    def feed(self, text: str, now: Optional[float] = None) -> None:
        """One UDP datagram (may hold several lines)."""
        now = self._now() if now is None else now
        for line in re.split(r"[\r\n]+", text or ""):
            if line.strip():
                self._feed_line(line, now)

    # old parsers' name, kept for callers that use it
    def parse_string(self, msg: str) -> None:
        self.feed(msg)

    def tick(self, now: Optional[float] = None) -> None:
        """Close a quiet burst; detect a pause when the clock stopped ticking."""
        now = self._now() if now is None else now
        if self._burst and now - self._burst_t > self.settle_s:
            self._settle(now)
        if (self.data["state"] == FIGHT_STATE and not self.paused and self._last_tick_t
                and now - self._last_tick_t > self.pause_after_s
                and to_seconds(self.data.get("clk", "")) > 1):   # not the round's last second
            self.paused = True
            self.data["paused"] = True
            self._event("PAUSE", {"clk": self.data["clk"]})

    def flush(self) -> None:
        """Resolve everything pending now (end of a replay / tests)."""
        if self._burst:
            self._settle(self._burst_t)

    # ── line dispatch ─────────────────────────────────────────────────────
    def _feed_line(self, line: str, now: float) -> None:
        if self._burst and now - self._burst_t > self.settle_s:
            self._settle(now)
        p = tokens(line)
        cmd = p[0].lower()

        if cmd.startswith("udp port"):
            name = "SCOREBOARD_DISCONNECTED" if "disconnected" in cmd else "SCOREBOARD_CONNECTED"
            self._event(name, {"message": line.strip()})
            return
        if cmd in CLOCK_COMMANDS:
            self._on_clock_cmd(cmd, p, now)
            return

        handler = getattr(self, f"_on_{cmd}", None)
        if cmd in ("pre", "mch") and not self._loading:
            if self._burst:
                self._settle(now)
            self._begin_load()
        if handler:
            try:
                handler(p)
            except (IndexError, ValueError) as exc:
                self.on_log(f"Bad packet {line.strip()!r}: {exc}", "warning")
        if cmd in BURST_COMMANDS or self._loading or handler:
            self._burst.append((cmd, p, now))
            self._burst_t = now

    # ── immediate handlers (absolute state) ───────────────────────────────
    def _on_pre(self, p):
        value = p[1] if len(p) > 1 else ""
        if value.startswith("f"):
            self.system = "fop"
        elif value and self.system != "gen3":
            self.system = "gen2"   # becomes gen3 when sup / rst show up
        self.data["source"] = self.system

    def _on_mch(self, p):
        d = self.data
        d.update({
            "match_id": p[1],
            "title": p[2] if len(p) > 2 else "",
            "category": normalize_category(p[3] if len(p) > 3 else "", p[10] if len(p) > 10 else ""),
            "category_raw": p[3] if len(p) > 3 else "",
            "division": p[10] if len(p) > 10 else "",
            "match_uuid": "" if len(p) <= 9 or p[9].lower() == "null" else p[9],
            "rounds": _int(p[11], 3) if len(p) > 11 else 3,
            "round_time": to_seconds(p[12]) if len(p) > 12 else 0,
            "hitLevel": _int(p[14]) if len(p) > 14 else 0,
        })
        self._seen.add("mch")

    def _on_at1(self, p):
        # at1;short;full;country;at2;short;full;country — Gen2 repeats the full
        # name, FOP shortens field 1 ("Zoé O'Nei."): always take field 2.
        def fill(corner, short, full, country):
            country = (country or "").upper()
            self.data[corner].update({
                "name": full or short, "short_name": short or full,
                "flag2": ALPHA3_TO_ALPHA2.get(country, "un").lower(), "flag3": country,
            })
        fill("blue", p[1], p[2] if len(p) > 2 else "", p[3] if len(p) > 3 else "")
        if len(p) > 5:
            fill("red", p[5], p[6] if len(p) > 6 else "", p[7] if len(p) > 7 else "")
        self._seen.add("at1")

    def _on_rdy(self, p):
        if self.data["state"] not in (FIGHT_STATE, BREAK_STATE):
            self.data["state"] = READY_STATE

    def _on_rnd(self, p):
        new_round = max(1, _int(p[1], 1))
        if new_round != self.data["round"]:
            self.data["round"] = new_round
            self._round_stats("blue", new_round)
            self._round_stats("red", new_round)
            self._burst_round_changed = True

    def _on_hwt(self, p):
        # Sensor test (Gen2/Gen3: 1 opens it, 2..5 = sensor, 0 closes it).
        if self.start_fight_on_sensor_test and self.data["state"] == READY_STATE:
            self._trigger_fight_start()
        # Only the test before the fight: Gen3 also sends hwt mid-fight.
        if self.data.get("fight_started") or not self.data.get("match_id"):
            return
        testing = _int(p[1] if len(p) > 1 else 0) != 0
        if testing and not self._sensor_test:
            self._sensor_test = True
            self._event("SENSOR_TEST_START", {"match_id": self.data["match_id"]})
        elif not testing and self._sensor_test:
            self._sensor_test = False
            self._event("SENSOR_TEST_END", {"match_id": self.data["match_id"]})

    def _on_hl1(self, p):
        self._hit("blue", p)

    def _on_hl2(self, p):
        self._hit("red", p)

    def _hit(self, corner, p):
        stats = self._round_stats(corner)
        stats["hits"] += 1
        stats["max_hit"] = max(stats.get("max_hit", 0), _int(p[1]) if len(p) > 1 else 0)

    def _on_s11(self, p):
        # s11;B1;s21;R1;s12;B2;s22;R2;s13;B3;s23;R3 — score of every round.
        for i in range(0, len(p) - 1, 2):
            m = re.fullmatch(r"s([12])(\d+)", p[i].lower())
            if m:
                corner, rnd = CORNER_OF[m.group(1)], int(m.group(2))
                self._round_stats(corner, rnd)["points"] = str(_int(p[i + 1]))

    def _on_wrd(self, p):
        # wrd;rd1;W;rd2;W;rd3;W — round winners, 1 blue, 2 red, 0 none.
        winners = self.data.setdefault("round_winners", [])
        for i in range(1, len(p) - 1, 2):
            m = re.fullmatch(r"rd(\d+)", p[i].lower())
            if not m:
                continue
            idx = int(m.group(1)) - 1
            while len(winners) <= idx:
                winners.append(None)
            winner = CORNER_OF.get(p[i + 1])
            if winner != winners[idx]:
                winners[idx] = winner
                if winner and not self._loading:
                    self._event("ROUND_END", {"round": idx + 1, "winner": winner})

    def _on_sup(self, p):
        self.data["sup"] = _int(p[1]) if len(p) > 1 else 0
        if self.system == "gen2":
            self.system = self.data["source"] = "gen3"

    def _on_ch1(self, p):
        self._ivr("blue", p)

    def _on_ch2(self, p):
        self._ivr("red", p)

    def _ivr(self, corner, p):
        value = p[1] if len(p) > 1 else ""
        if value == "":
            self._event("IVR", {"corner": corner})
        elif value == "-1":
            self._event("IVR_CLOSED", {"corner": corner})
        else:
            self._event("IVR_DECISION", {"corner": corner, "accepted": value == "0", "code": value})

    def _on_rsr(self, p):
        pass   # round result screen; the data came with wrd / rst

    def _on_ref(self, p):
        pass   # referee / judges names (Gen2/Gen3), not used

    # ── clock ─────────────────────────────────────────────────────────────
    def _on_clock_cmd(self, cmd, p, now):
        d = self.data
        value = norm_clock(p[1]) if len(p) > 1 else ""
        flag = p[2].lower() if len(p) > 2 else ""
        # A real countdown tick: one second less than the last value of the same
        # clock, ~1 s later. Gen2/Gen3 also send clk / brk / ij0 presets on a
        # match load or resume ("brk;00:30", "ij0;01:00"): those must not count.
        kind = "ij" if cmd.startswith("ij") else cmd
        last = self._last_clocks.get(kind)
        ticking = bool(last and now - last[1] < 2.5 and to_seconds(value) == to_seconds(last[0]) - 1)
        self._last_clocks[kind] = (value, now)
        if cmd == "clk":
            if flag == "stop":
                if d["state"] == FIGHT_STATE and not self.paused:
                    self.paused = d["paused"] = True
                    self._event("PAUSE", {"clk": value})
            elif flag == "start" or ticking:
                self._last_tick_t = now
                if d["state"] in (READY_STATE, BREAK_STATE) or (
                        d["state"] == INIT_STATE and d["match_id"] and not d["win"]):
                    self._start_round()
                elif d["state"] == FIGHT_STATE and d["round"] != self._round_started:
                    self._start_round()          # the break packets were missed
                elif d["state"] == FIGHT_STATE and self.paused:
                    self._event("RESUME", {"clk": value})
                self.paused = d["paused"] = False
            if d["doctor"] and flag != "stop":
                self._medical_end()
            self._last_clk = value
        elif cmd == "brk":
            if d["state"] == FIGHT_STATE and (flag == "start" or ticking):
                d["state"] = BREAK_STATE
                self.paused = d["paused"] = False
                self._stable()
                self._event("START_BREAK")
        else:   # ij0 / ij1 / ij2 — medical time
            if flag == "stop":
                if d["doctor"]:
                    self._medical_end()
            elif not d["doctor"] and (flag in ("show", "start") or ticking):
                d["doctor"] = True
                d["doctor_corner"] = {"ij1": "blue", "ij2": "red"}.get(cmd)
                self._stable()
                self._event("MEDICAL_START", {"corner": d["doctor_corner"]})
        d["clk"] = value
        self.on_clock_update(value)

    def _medical_end(self):
        self.data["doctor"] = False
        corner, self.data["doctor_corner"] = self.data.get("doctor_corner"), None
        self._stable()
        self._event("MEDICAL_END", {"corner": corner})

    def _start_round(self):
        d = self.data
        d["state"] = FIGHT_STATE
        self._round_started = d["round"]
        self._trigger_fight_start()
        self._stable()
        self._event("START_ROUND", {"round": d["round"]})

    def _trigger_fight_start(self):
        if not self.data["fight_started"]:
            self.data["fight_started"] = True
            self.data["start_time"] = datetime.now()
            self._event("START_FIGHT")

    # ── match load ────────────────────────────────────────────────────────
    def _begin_load(self):
        self._prev = self.data
        self._sensor_test = False
        self.reset_data()
        self.data["source"] = self.system
        self._loading = True
        self._seen = set()

    def _finish_load(self, sc, wg):
        prev, d = self._prev, self.data
        self._loading = False
        self._prev = None
        self._last_clk = None
        self._last_clocks = {}
        if "mch" not in self._seen:
            self.on_log("Match load without mch ignored", "warning")
            if prev is not None:
                self.data = prev
            return
        self._base = sc or {"blue": 0, "red": 0}
        self._wg = wg or {"blue": 0, "red": 0}
        resumed = bool(prev and prev.get("match_id") == d["match_id"] and d["match_id"]
                       and prev.get("fight_started") and not prev.get("win"))
        if resumed:
            # The scoreboard re-sent the running match (app restart, reconnect):
            # keep what we counted, take the scores it sends.
            for corner in CORNERS:
                for i, old in enumerate(prev[corner]["points"]):
                    new = self._round_stats(corner, i + 1)
                    for k, v in old.items():
                        if k not in ("points", "penalties"):
                            new[k] = v
            for k in ("fight_started", "start_time", "state", "round_winners"):
                d[k] = prev.get(k, d.get(k))
            self.on_log(f"Match #{d['match_id']} re-sent by the scoreboard — resumed", "warning")
            self._stable()
            self._event("RESYNC", copy.deepcopy(d))
        else:
            self._kicks = {"blue": [], "red": []}
            self._undone_punch = {"blue": [], "red": []}
            self._win_key = None
            self._round_started = 0
            self.paused = False
            self._last_tick_t = 0.0
            self._stable()
            self._event("NEW_FIGHT", copy.deepcopy(d))

    # ── burst reconciliation ──────────────────────────────────────────────
    def _settle(self, now: float):
        now = self._burst_t             # timing = when the burst happened, not when it closed
        burst, self._burst = self._burst, []
        round_changed, self._burst_round_changed = self._burst_round_changed, False

        sc = wg = None
        pts = {"blue": [], "red": []}
        sensor = {"blue": False, "red": False}
        win = wmh = None
        rsts = []
        for cmd, p, t in burst:
            if cmd == "sc1" and len(p) >= 4:
                sc = {"blue": _int(p[1]), "red": _int(p[3])}
            elif cmd == "wg1" and len(p) >= 4:
                wg = {"blue": _int(p[1]), "red": _int(p[3])}
            elif cmd in ("pt1", "pt2") and len(p) >= 2:
                pts[CORNER_OF[cmd[2]]].append((_int(p[1]), t))
            elif cmd in ("hl1", "hl2"):
                sensor[CORNER_OF[cmd[2]]] = True
            elif cmd == "win" and len(p) >= 2:
                win = p[1].lower()
            elif cmd == "wmh":
                wmh = p
            elif cmd == "rst":
                rsts.append(p)

        if self._loading:
            if wg:
                self._set_penalties(wg)
            self._finish_load(sc, wg)
            return

        changed = bool(sc or wg or rsts or any(pts.values()))
        if round_changed:
            self._base = {"blue": 0, "red": 0}   # sc1 counts the current round only
        ivr_decision = any(c in ("ch1", "ch2") for c, _, _ in burst)
        for corner in CORNERS:
            opp = OTHER[corner]
            for value, t in pts[corner]:
                self._register_pt(corner, value, t, sensor[corner])
            if sc is None:
                continue
            gj = 0
            if wg and not round_changed:
                gj = wg[opp] - self._wg[opp]       # opponent's gam-jeom = my point
            rest = sc[corner] - self._base[corner] - sum(v for v, _ in pts[corner]) - gj
            if rest > 0 and gj < 0 and self._undone_punch[corner]:
                # Gen2 sends no wg1 when a gam-jeom is removed: that -1 was taken
                # as a removed punch. The late wg1 shows what it really was.
                self._round_stats(corner, self._undone_punch[corner].pop())["punch"] += 1
                rest -= 1
            if rest:
                self._resolve_rest(corner, rest, now, via="ivr" if ivr_decision else None)
        if sc:
            self._base = sc
            for corner in CORNERS:
                self._round_stats(corner)["points"] = str(sc[corner])
        if wg:
            if not round_changed:
                for corner in CORNERS:
                    delta = wg[corner] - self._wg[corner]
                    if delta:
                        self._event("GAMJEOM", {"corner": corner, "delta": delta, "count": wg[corner],
                                                "round": self.data["round"],
                                                "via": "ivr" if ivr_decision else None})
            self._wg = wg
            self._set_penalties(wg)
        for p in rsts:
            self._apply_rst(p)

        if changed and self.data["state"] in (FIGHT_STATE, BREAK_STATE):
            self._stable()
        if win or wmh:
            self._on_result(win, wmh)

    def _register_pt(self, corner, value, t, sensor):
        tech = PT_TECH.get(value)
        if tech is None:
            self._adjust(corner, value, "unknown pt value")
            return
        stats = self._round_stats(corner)
        base = tech.replace("turning_", "")
        stats[base] += 1
        turned = tech.startswith("turning_")
        if turned:
            stats[f"rotation_{base}"] += 1
        if base in KICK_VALUE:
            self._kicks[corner].append({"tech": base, "value": KICK_VALUE[base], "t": t,
                                        "round": self.data["round"], "turned": turned})
        self._event(f"{corner.upper()}_SCORE", {
            "p_type": P_TYPE[tech], "corner": corner, "points": value, "tech": tech,
            "turning": turned, "sensor": sensor, "round": self.data["round"]})

    def _resolve_rest(self, corner, rest, now, via=None):
        stats = self._round_stats(corner)
        rnd = self.data["round"]
        kicks = [k for k in self._kicks[corner] if k["round"] == rnd]
        if rest > 0:
            fresh = [k for k in kicks if not k["turned"] and now - k["t"] <= self.bonus_window_s
                     and rest in (k["value"], 2)]
            older = [k for k in kicks if not k["turned"] and rest == k["value"]]
            kick = (fresh or older or [None])[-1]
            if kick:
                kick["turned"] = True
                stats[f"rotation_{kick['tech']}"] += 1
                tech = f"turning_{kick['tech']}"
                self._event(f"{corner.upper()}_SCORE", {
                    "p_type": P_TYPE[tech], "corner": corner, "points": rest, "tech": tech,
                    "turning": True, "bonus": True, "via": via, "round": rnd,
                    "delay_s": round(now - kick["t"], 2)})
                return
            self._adjust(corner, rest, via or "manual")
            return
        # score went down: undo a turning bonus, a punch or a kick
        lost = -rest
        turned = [k for k in kicks if k["turned"] and lost in (k["value"], 2)]
        if turned:
            kick = turned[-1]
            kick["turned"] = False
            stats[f"rotation_{kick['tech']}"] = max(0, stats[f"rotation_{kick['tech']}"] - 1)
            self._event("SCORE_CORRECTION", {"corner": corner, "delta": rest, "undo": f"turning_{kick['tech']}",
                                             "round": rnd, "via": via})
            return
        opp = OTHER[corner]
        if lost == 1 and self.system == "gen2" and self._wg[opp] > 0:
            # Gen2 sends no wg1 when a gam-jeom is removed: only my -1 arrives.
            self._wg[opp] -= 1
            self._round_stats(opp)["penalties"] = str(self._wg[opp])
            self._event("SCORE_CORRECTION", {"corner": corner, "delta": rest, "undo": f"gamjeom_{opp}",
                                             "round": rnd, "via": via})
            return
        if lost == 1 and stats["punch"] > 0:
            stats["punch"] -= 1
            self._undone_punch[corner].append(rnd)
            self._event("SCORE_CORRECTION", {"corner": corner, "delta": rest, "undo": "punch",
                                             "round": rnd, "via": via})
            return
        plain = [k for k in kicks if not k["turned"] and k["value"] == lost]
        if plain:
            kick = plain[-1]
            self._kicks[corner].remove(kick)
            stats[kick["tech"]] = max(0, stats[kick["tech"]] - 1)
            self._event("SCORE_CORRECTION", {"corner": corner, "delta": rest, "undo": kick["tech"],
                                             "round": rnd, "via": via})
            return
        self._adjust(corner, rest, via or "manual")

    def _adjust(self, corner, delta, reason):
        self._round_stats(corner)["adjust"] += delta
        self._event("SCORE_CORRECTION", {"corner": corner, "delta": delta, "undo": None,
                                         "reason": reason, "round": self.data["round"]})

    def _apply_rst(self, p):
        """rst;R;st1;trunk;head;punch;turning trunk;turning head;gam-jeom;st2;...
        (trunk / head here WITHOUT the turning ones). The scoreboard's own count
        for round R: it wins over ours."""
        rnd = _int(p[1], self.data["round"])
        for i, tok in enumerate(p):
            m = re.fullmatch(r"st([12])", tok.lower())
            if not m or len(p) < i + 7:
                continue
            corner = CORNER_OF[m.group(1)]
            trunk, head, punch, rot_trunk, rot_head, gamjeom = (_int(x) for x in p[i + 1:i + 7])
            truth = {"trunk": trunk + rot_trunk, "head": head + rot_head, "punch": punch,
                     "rotation_trunk": rot_trunk, "rotation_head": rot_head}
            stats = self._round_stats(corner, rnd)
            ours = {k: stats[k] for k in truth}
            if ours != truth:
                self.mismatches.append({"round": rnd, "corner": corner, "ours": ours, "scoreboard": truth})
                self.on_log(f"Round {rnd} {corner}: counted {ours}, scoreboard says {truth} — using scoreboard",
                            "warning")
            stats.update(truth)
            stats["gamjeom_count"] = gamjeom
            # rst comes from Gen3 / FOP, which double a turning kick (2+2, 3+3).
            # Whatever the counts do not explain is a manual correction.
            opp_gj = _int(self._round_stats(OTHER[corner], rnd).get("penalties"))
            explained = (punch + 2 * (trunk + rot_trunk) + 3 * (head + rot_head)
                         + 2 * rot_trunk + 3 * rot_head + opp_gj)
            stats["adjust"] = _int(stats.get("points")) - explained

    def _set_penalties(self, wg):
        for corner in CORNERS:
            self._round_stats(corner)["penalties"] = str(wg[corner])

    def _on_result(self, win, wmh):
        d = self.data
        if win in CORNERS:
            d["win"] = win
        if wmh:
            words = (wmh[2] if len(wmh) > 2 else "").lower().split()
            d["win_score"] = words[0] if words else ""
            d["win_type"] = " ".join(words[1:])
        if not d.get("win"):
            return
        key = (d["match_id"], d["win"], d["win_score"], d["win_type"])
        if win is None or key == self._win_key:
            self._stable()          # repeated result / late wmh: update only
            if key == self._win_key:
                self.on_log(f"Repeated WIN for #{d['match_id']} ignored", "info")
            return
        self._win_key = key
        self._stable()
        self._event("WIN", copy.deepcopy(d))
        d["state"] = INIT_STATE
        self.paused = d["paused"] = False

    # ── helpers ───────────────────────────────────────────────────────────
    def _round_stats(self, corner: str, rnd: Optional[int] = None) -> dict:
        rnd = rnd or self.data["round"]
        rounds = self.data[corner]["points"]
        while len(rounds) < rnd:
            rounds.append(_round_template())
        return rounds[rnd - 1]

    def _stable(self):
        self.on_stable_update(self.data)

    def _event(self, name: str, data: Optional[dict] = None):
        self.on_event_trigger(name, {} if data is None else data)

    def reset_data(self):
        clk = self.data.get("clk", "")
        self._seen = set()
        self.data = {
            "clk": clk, "state": INIT_STATE, "match_id": 0, "title": "", "category": "",
            "category_raw": "", "division": "", "match_uuid": "", "rounds": 3, "round_time": 0,
            "hitLevel": 0, "round": 1, "win": "", "win_score": "", "win_type": "",
            "fight_started": False, "start_time": None, "doctor": False, "doctor_corner": None,
            "paused": False, "sup": 0, "round_winners": [], "source": self.system,
            "blue": _fighter(), "red": _fighter(),
        }

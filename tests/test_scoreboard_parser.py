"""Universal scoreboard parser (plugins/tkstrike/listener/universal/parser.py).

Replays real recordings of TkStrike Gen2, TkStrike Gen3 and FOP
(tests/fixtures/scoreboard, made with scripts/protocol_recorder) and checks
synthetic edge cases.

    python tests/test_scoreboard_parser.py      (or pytest)
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from plugins.tkstrike.listener.universal.parser import (  # noqa: E402
    ScoreboardParser, norm_clock, to_seconds, tokens)

FIXTURES = ROOT / "tests" / "fixtures" / "scoreboard"
VALUES = {"gen2": {"bonus_trunk": 2, "bonus_head": 2}, "fop": {"bonus_trunk": 2, "bonus_head": 3}}


class Run:
    """Parser + everything it emitted."""

    def __init__(self, **kw):
        self.events, self.stable, self.clocks, self.logs = [], [], [], []
        self.p = ScoreboardParser(self.stable.append, self.clocks.append,
                                  lambda n, d: self.events.append((n, d)),
                                  on_log=lambda m, level="info": self.logs.append(m), **kw)

    def feed(self, lines, t0=0.0, step=0.001):
        """Lines that arrive together (one burst)."""
        for i, line in enumerate(lines):
            self.p.feed(line, t0 + i * step)
        return self

    def at(self, t):
        self.p.tick(t)
        return self

    def names(self, *only):
        return [n for n, _ in self.events if not only or n in only]

    def of(self, name):
        return [d for n, d in self.events if n == name]


def replay(name):
    run = Run()
    steps = {}            # step id -> events emitted while it was active
    current = None

    def capture(fn, *args):
        before = len(run.events)
        fn(*args)
        if current:
            steps.setdefault(current, []).extend(run.events[before:])

    for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        if r["k"] == "pkt":
            capture(run.p.tick, r["t"])
            capture(run.p.feed, r["text"], r["t"])
        elif r["k"] == "step" and r["event"] == "start":
            capture(run.p.tick, r["t"])        # what the previous step caused
            current = r["id"]
    capture(run.p.flush)
    return run, steps


def _bonuses(events, corner):
    return [d["tech"] for n, d in events if n == f"{corner.upper()}_SCORE" and d.get("bonus")]


def _check_points_add_up(win, system):
    """points = punch + 2 trunk + 3 head + turning bonuses + opponent's gam-jeoms."""
    v = VALUES[system]
    for corner, opp in (("blue", "red"), ("red", "blue")):
        for i, r in enumerate(win[corner]["points"][:2]):
            gj = int(win[opp]["points"][i]["penalties"] or 0)
            total = (r["punch"] + 2 * r["trunk"] + 3 * r["head"] + v["bonus_trunk"] * r["rotation_trunk"]
                     + v["bonus_head"] * r["rotation_head"] + r["adjust"] + gj)
            assert total == int(r["points"]), (system, corner, i + 1, total, r)


# ── FOP ─────────────────────────────────────────────────────────────────────

def test_fop_counts_match_scoreboard_rst():
    run, _ = replay("fop_1.6.0.jsonl")
    # rst = FOP's own per-round technique counts; ours must agree before it overrides them
    assert run.p.mismatches == []
    win = run.of("WIN")[0]
    b1, r1 = win["blue"]["points"][0], win["red"]["points"][0]
    assert (b1["trunk"], b1["rotation_trunk"], b1["head"], b1["rotation_head"], b1["punch"]) == (14, 6, 6, 4, 1)
    assert (r1["trunk"], r1["rotation_trunk"], r1["head"], r1["rotation_head"], r1["punch"]) == (12, 2, 7, 3, 3)
    _check_points_add_up(win, "fop")


def test_fop_turning_kicks_per_step():
    _, steps = replay("fop_1.6.0.jsonl")
    assert _bonuses(steps["blue_turn_trunk"], "blue") == ["turning_trunk"]
    assert _bonuses(steps["blue_turn_head"], "blue") == ["turning_head"]
    assert _bonuses(steps["red_turn_trunk"], "red") == ["turning_trunk"]
    assert _bonuses(steps["red_turn_head"], "red") == ["turning_head"]
    assert _bonuses(steps["blue_turn_trunk_operator"], "blue") == ["turning_trunk"]   # 10.4 s later
    assert _bonuses(steps["combo_turn_twice"], "blue") == ["turning_trunk", "turning_trunk"]
    assert _bonuses(steps["combo_head_then_turnhead"], "red") == ["turning_head", "turning_head"]
    for sid in ("blue_turn_judges_only", "blue_hit_below", "red_turn_judges_only", "red_hit_below"):
        assert not [n for n, _ in steps.get(sid, []) if n.endswith("_SCORE")], sid
    # the bonus is reported with the delay after its kick
    delay = [d for n, d in steps["blue_turn_head"] if d.get("bonus")][0]["delay_s"]
    assert 0.5 < delay < 1.5


def test_fop_corrections_and_gamjeom():
    _, steps = replay("fop_1.6.0.jsonl")
    corr = lambda sid: [d for n, d in steps[sid] if n == "SCORE_CORRECTION"]
    assert [d["undo"] for d in corr("corr_minus_blue")] == ["punch"]
    assert [d["undo"] for d in corr("corr_remove_turn_red")] == ["turning_trunk"]
    # sc1 arrives BEFORE wg1: a gam-jeom must not look like a correction
    for sid in ("gj_blue", "gj_red", "gj_remove_blue"):
        assert corr(sid) == [], sid
    gj = lambda sid: [(d["corner"], d["delta"]) for n, d in steps[sid] if n == "GAMJEOM"]
    assert gj("gj_blue") == [("blue", 1)] and gj("gj_red") == [("red", 1)], (gj("gj_blue"), gj("gj_red"))
    assert gj("gj_remove_blue") == [("blue", -1)], gj("gj_remove_blue")


def test_fop_lifecycle():
    run, steps = replay("fop_1.6.0.jsonl")
    nf = run.of("NEW_FIGHT")[0]
    assert nf["match_id"] == "101" and nf["source"] == "fop"
    assert nf["blue"]["name"] == "Ján Kováč TEST" and nf["red"]["name"] == "Zoé O'Neil-Smith"
    assert nf["red"]["short_name"] == "Zoé O'Nei."
    assert nf["category"] == "seniors_women_under_57kg" and nf["round_time"] == 120 and nf["hitLevel"] == 20
    assert [d["match_id"] for d in run.of("WIN")].count("101") == 1          # FOP sent it twice
    assert run.of("WIN")[0]["win"] == "blue" and run.of("WIN")[0]["win_type"] == "ptf"
    assert [d["corner"] for d in run.of("MEDICAL_START")] == ["red"]
    assert [(d["corner"], d["accepted"]) for d in run.of("IVR_DECISION")] == [
        ("blue", True), ("red", False), ("blue", False)]
    assert "PAUSE" in [n for n, _ in steps["pause"]] and "RESUME" in [n for n, _ in steps["resume"]]
    assert [d["round"] for d in run.of("ROUND_END")][:2] == [1, 2]


# ── Gen2 ────────────────────────────────────────────────────────────────────

def test_gen2_turning_bonus_from_score_only():
    run, steps = replay("gen2_3.3.3.jsonl")
    # the test kicked the wrong protector: "BLUE" steps scored for RED
    assert _bonuses(steps["blue_turn_trunk"], "red") == ["turning_trunk"]
    assert _bonuses(steps["blue_turn_head"], "red") == ["turning_head"]     # Gen2: head + 2
    assert _bonuses(steps["red_turn_trunk"], "blue") == ["turning_trunk"]
    win = run.of("WIN")[0]
    _check_points_add_up(win, "gen2")


def test_gen2_win_has_result_once_per_match():
    run, _ = replay("gen2_3.3.3.jsonl")
    wins = run.of("WIN")
    assert (wins[0]["win"], wins[0]["win_score"], wins[0]["win_type"]) == ("blue", "1-1", "rsc")
    assert [w["win_type"] for w in wins] == ["rsc", "rsc", "dsq", "wdr", "pun", "sup"]


def test_gen2_sensor_test_does_not_start_fight():
    _, steps = replay("gen2_3.3.3.jsonl")
    assert "START_FIGHT" not in [n for n, _ in steps["hw_test"] + steps["ready"]]
    assert "START_FIGHT" in [n for n, _ in steps["r1_start"]]


def test_sensor_test_events():
    """Hardware test before the fight: start on the first sensor, end on hwt;0.
    Gen3 also sends hwt mid-fight (blue_punch step): that is no sensor test."""
    for name in ("gen2_3.3.3.jsonl", "gen3_5.7.2.jsonl"):
        run, steps = replay(name)
        assert "SENSOR_TEST_START" in [n for n, _ in steps["hw_test"]], name
        assert "SENSOR_TEST_END" in [n for n, _ in steps["ready"]], name
        assert len(run.of("SENSOR_TEST_START")) == len(run.of("SENSOR_TEST_END")) == 1, name


def test_gen2_gamjeom_removed_without_wg1():
    """Gen2 sends no wg1 when a gam-jeom is removed; the -1 is first taken as a
    removed punch and repaired when the next wg1 shows the truth."""
    run, _ = replay("gen2_3.3.3.jsonl")
    red1 = run.of("WIN")[0]["red"]["points"][0]
    assert red1["punch"] == 1 and red1["adjust"] == 0


def test_gen2_restart_mid_match_resumes():
    run, steps = replay("gen2_3.3.3.jsonl")
    assert "RESYNC" in [n for n, _ in steps["edge_restart_app"]]


# ── Gen3 ────────────────────────────────────────────────────────────────────

def test_gen3_presets_are_not_break_or_medical():
    """Gen3 sends clk / brk;00:30 / ij0;01:00 presets with every match load."""
    run, steps = replay("gen3_5.7.2.jsonl")
    for sid in ("load_match", "reload_match"):
        names = [n for n, _ in steps[sid]]
        assert "START_BREAK" not in names and "MEDICAL_START" not in names, sid
    assert run.of("NEW_FIGHT")[0]["source"] == "gen3"
    assert run.of("MEDICAL_START") and run.of("WIN")[0]["win"] == "red"


# ── synthetic edge cases ────────────────────────────────────────────────────

LOAD_FOP = ["pre;fightLoaded;", "at1;A.;Anna A;SVK;at2;B.;Bea B;CZE;",
            "mch;7;Final;W -57kg;1;#0000FF;#FFFFFF;#FF0000;#FFFFFF;uuid;Seniors;3;2:00;cntDown;20;5;",
            "wg1;0;wg2;0;", "sc1;0;sc2;0;", "rnd;1;", "rdy;fightReady;"]


def started():
    run = Run().feed(LOAD_FOP, 0).at(1)
    run.feed(["rnd;1;", "clk;2:00;start;"], 2).at(3)
    return run


def test_tokens_and_clock():
    assert tokens("pt1;2;\r\n") == ["pt1", "2"] and tokens("ch1;") == ["ch1"]
    assert norm_clock("02:00") == "2:00" and norm_clock("1:05") == "1:05"
    assert to_seconds("2:00") == 120 and to_seconds("120") == 120


def test_bonus_same_burst_and_legacy_codes():
    run = started()
    run.feed(["hl1;30;", "pt1;2;", "sc1;4;sc2;0;"], 10).at(11)     # kick + bonus together
    run.feed(["pt2;4;", "sc1;4;sc2;4;"], 20).at(21)                # legacy turning code
    s = run.p.data
    assert s["blue"]["points"][0]["rotation_trunk"] == 1 and s["red"]["points"][0]["rotation_trunk"] == 1
    assert run.of("RED_SCORE")[0]["p_type"] == "4"


def test_gamjeom_order_and_unexplained_rise():
    run = started()
    run.feed(["sc1;0;sc2;1;", "wg1;1;wg2;0;"], 10).at(11)          # FOP order
    assert run.of("SCORE_CORRECTION") == []
    assert [(d["corner"], d["delta"], d["count"]) for d in run.of("GAMJEOM")] == [("blue", 1, 1)]
    run.feed(["sc1;0;sc2;6;"], 20).at(21)                          # +5, no kick to explain it
    assert run.of("SCORE_CORRECTION")[0]["delta"] == 5


def test_round_two_resets_current_score():
    run = started()
    run.feed(["pt1;3;", "sc1;3;sc2;0;"], 10).at(11)
    run.feed(["sc1;0;sc2;0;", "wg1;0;wg2;0;", "rnd;2;", "clk;2:00;start;"], 30).at(31)
    run.feed(["pt1;2;", "sc1;2;sc2;0;"], 40).at(41)
    assert run.of("SCORE_CORRECTION") == []
    assert run.p.data["blue"]["points"][1]["trunk"] == 1 and run.p.data["round"] == 2
    assert run.names("START_ROUND") == ["START_ROUND", "START_ROUND"]


def test_pause_watchdog_without_stop_packet():
    run = Run().feed([l.rstrip(";").replace("fightLoaded", "FightLoaded") for l in LOAD_FOP], 0).at(1)
    run.feed(["clk;02:00;start"], 2)
    for i in range(1, 4):
        run.feed([f"clk;01:5{10 - i}"], 2 + i)          # 1:59, 1:58, 1:57
    run.at(5.5)
    assert "PAUSE" not in run.names()
    run.at(7)
    assert run.names("PAUSE") == ["PAUSE"]
    run.feed(["clk;01:57;start"], 9)
    assert run.names("RESUME") == ["RESUME"]


def test_multi_line_datagram_and_duplicate_win():
    run = started()
    run.p.feed("win;red;\r\nwmh;Bea B;0-1 RSC;\r\n", 50)
    run.at(51)
    run.p.feed("win;red;\r\nwmh;Bea B;0-1 RSC;\r\n", 60)
    run.at(61)
    assert len(run.of("WIN")) == 1 and run.of("WIN")[0]["win_type"] == "rsc"


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except Exception as exc:          # noqa: BLE001
                failed += 1
                print(f"FAIL  {name}: {exc!r}")
    sys.exit(1 if failed else 0)

"""True Kyorugi scoring rules (plugins/kyorugi/true_kyorugi/scoring.py).

    python tests/test_true_kyorugi_scoring.py      (or pytest)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plugins.kyorugi.true_kyorugi import scoring as s  # noqa: E402

VALUES = {"punch": 1, "trunk": 2, "head": 3, "turning_trunk": 4, "turning_head": 6}
RULES = s.Rules(values=VALUES, point_gap=15, gamjeom_limit=5)


def P(judge, corner, tech, t, key=None):
    return s.Press(key or f"{judge}{corner}{tech}{t}", judge, corner, tech, t)


def test_required_judges():
    assert [s.required_judges(n) for n in (1, 2, 3, 4, 5)] == [1, 2, 2, 3, 3]
    assert s.required_judges(3, 3) == 3 and s.required_judges(2, 5) == 2


def test_two_of_three_within_window():
    a = s.PressArbiter(required=2, window_ms=1000)
    assert a.feed(P(1, "blue", "trunk", 1000), 0) is None
    d = a.feed(P(2, "blue", "trunk", 1400), 0)
    assert d and d.ok and d.corner == "blue" and d.tech == "trunk" and d.judges == [1, 2]
    # the third judge, still in the window: same technique, no extra point
    assert a.feed(P(3, "blue", "trunk", 1600), 0) is None


def test_outside_window_is_not_a_point():
    a = s.PressArbiter(required=2, window_ms=1000)
    assert a.feed(P(1, "red", "punch", 1000), 0) is None
    assert a.feed(P(2, "red", "punch", 2500), 0) is None       # 1.5 s later: new group
    rejected = a.expire(now=10)
    assert len(rejected) == 2 and not any(d.ok for d in rejected)


def test_different_technique_or_corner_does_not_combine():
    a = s.PressArbiter(required=2, window_ms=1000)
    assert a.feed(P(1, "blue", "trunk", 1000), 0) is None
    assert a.feed(P(2, "blue", "punch", 1100), 0) is None
    assert a.feed(P(3, "red", "trunk", 1200), 0) is None


def test_two_quick_techniques_are_two_points():
    a = s.PressArbiter(required=2, window_ms=1000)
    got = [a.feed(p, 0) for p in (P(1, "blue", "punch", 1000), P(2, "blue", "punch", 1100),
                                  P(1, "blue", "punch", 1400), P(2, "blue", "punch", 1500))]
    assert [bool(d) for d in got] == [False, True, False, True]


def test_press_slightly_before_first_press_joins():
    a = s.PressArbiter(required=2, window_ms=1000)
    assert a.feed(P(1, "blue", "trunk", 2000), 0) is None
    assert a.feed(P(2, "blue", "trunk", 1700), 0)               # tablet clock jitter


def test_single_judge_scores_alone():
    a = s.PressArbiter(required=1, window_ms=1000)
    assert a.feed(P(1, "blue", "punch", 5), 0)


def ev(corner, kind, rnd=1, count=1, value=None):
    e = {"corner": corner, "kind": kind, "round": rnd, "count": count}
    if value is not None:
        e["value"] = value
    return e


def test_round_score_and_gamjeom():
    events = [ev("blue", "trunk"), ev("blue", "punch"), ev("red", "turning_head"),
              ev("blue", "gamjeom"), ev("red", "gamjeom", value=2)]
    st = s.round_stats(events, 1)
    # blue: 2 + 1 + red's passive gam-jeom 2 = 5; red: 6 + blue's gam-jeom 1 = 7
    assert s.round_score(st, "blue", VALUES) == 5 and s.round_score(st, "red", VALUES) == 7
    assert st["red"]["gamjeom"] == 1                            # passive GJ counts as one


def test_point_gap_and_gamjeom_limit():
    st = s.round_stats([ev("blue", "turning_head", count=2), ev("blue", "trunk")], 1)
    assert s.round_status(st, RULES) is None                    # 12 + 2 = 14 < 15
    st = s.round_stats([ev("blue", "turning_head", count=2), ev("blue", "trunk"),
                        ev("blue", "punch")], 1)                # 15
    assert s.round_status(st, RULES) == {"winner": "blue", "type": "PTG", "reason": "15-point gap"}
    st = s.round_stats([ev("red", "gamjeom", count=5)], 1)
    assert s.round_status(st, RULES)["winner"] == "blue" and s.round_status(st, RULES)["type"] == "PUN"


def test_tie_break_and_superiority():
    # 4 - 4: blue a turning trunk, red two trunk kicks → blue (turning)
    st = s.round_stats([ev("blue", "turning_trunk"), ev("red", "trunk", count=2)], 1)
    assert s.decide_round_at_time(st, RULES)["winner"] == "blue"
    assert s.decide_round_at_time(st, RULES)["type"] == "TB"
    # 3 - 3: blue head, red trunk+punch → blue (head kicks)
    st = s.round_stats([ev("blue", "head"), ev("red", "trunk"), ev("red", "punch")], 1)
    assert s.decide_round_at_time(st, RULES)["winner"] == "blue"
    # all equal → superiority
    st = s.round_stats([ev("blue", "trunk"), ev("red", "trunk")], 1)
    assert s.decide_round_at_time(st, RULES) == {"winner": None, "type": "SUP",
                                                 "reason": "tied: superiority decision needed"}


def test_best_of_three():
    rr = {"1": {"winner": "blue", "type": "PTF"}, "2": {"winner": "red", "type": "PTG"}}
    summ = s.summarize([], rr, RULES, 3)
    assert s.match_winner(summ, RULES, 2) is None
    rr["3"] = {"winner": "blue", "type": "SUP"}
    summ = s.summarize([], rr, RULES, 3)
    assert s.match_winner(summ, RULES, 3) == {"winner": "blue", "type": "SUP", "score": "2-1"}


def test_total_points_system():
    rules = s.Rules(values=VALUES, point_gap=15, gamjeom_limit=5, best_of_three=False)
    events = [ev("blue", "trunk", 1), ev("red", "head", 2), ev("red", "punch", 3)]
    summ = s.summarize(events, {}, rules, 3)
    assert s.match_winner(summ, rules, 2) is None
    assert s.match_winner(summ, rules, 3) == {"winner": "red", "type": "PTF", "score": "2-4"}


def test_tkstrike_shape():
    events = [ev("blue", "turning_head", 1), ev("blue", "punch", 2), ev("red", "gamjeom", 2)]
    pts = s.tkstrike_points(s.summarize(events, {}, RULES, 2))
    assert pts["blue"][0] == {"points": 6, "hits": 0, "trunk": 0, "rotation_trunk": 0, "head": 1,
                              "rotation_head": 1, "punch": 0, "penalties": 0}
    assert pts["blue"][1]["points"] == 2 and pts["red"][1]["penalties"] == 1 and len(pts["red"]) == 3


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print("OK  ", name)
            except AssertionError as exc:
                failed += 1
                print("FAIL", name, exc)
    print("ALL PASSED" if not failed else f"{failed} FAILED")
    sys.exit(1 if failed else 0)

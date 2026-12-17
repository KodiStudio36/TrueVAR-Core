"""The scoreboard emulator (scripts/scoreboard_emulator) against the universal
parser, for FOP, Gen3 and Gen2 — no sockets, virtual time.

    python tests/test_scoreboard_emulator.py      (or pytest)
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "scoreboard_emulator"))

import emulator as em  # noqa: E402
from plugins.tkstrike.listener.universal.parser import ScoreboardParser  # noqa: E402


class Bench(em.Emulator):
    """Emulator whose packets go straight into a parser, on a virtual clock."""

    def __init__(self, system):
        self.t = 1000.0
        self.events = []
        self.parser = ScoreboardParser(lambda d: None, lambda c: None,
                                       lambda n, d: self.events.append((n, d)))
        super().__init__(("127.0.0.1", 9), system, clock_thread=False)

    def send(self, *lines):
        for line in lines:
            text = line + (";" if self.fop and not line.endswith(";") else "")
            self.t += 0.0005
            self.parser.feed(text + "\r\n", self.t)

    def wait(self, s):
        self.t += s
        self.parser.tick(self.t)

    def score(self, corner, tech, level=None):
        super().score(corner, tech, level)
        self.wait(0.5)
        r = self.r(corner)
        if tech.startswith("turn_"):          # the bonus the timer would send
            self._turn(corner, r["kicks"][-1], self.rnd)
            self.wait(0.5)

    def tick(self, n=1):
        for _ in range(n):                     # one clock-loop step per second
            self.wait(1)
            if self.running:
                self.clock -= 1
                self.send(f"clk;{self.clock_fmt(self.clock)}")


def scenario(system):
    b = Bench(system)
    b.load({"id": "9", "round_time": 60})
    b.wait(1)
    b.start()
    b.tick(2)
    for corner, tech in [("blue", "punch"), ("blue", "trunk"), ("blue", "turn_trunk"), ("red", "turn_head"),
                         ("red", "head"), ("blue", "below"), ("blue", "plus1"), ("blue", "minus1"),
                         ("red", "unturn"), ("red", "turn_trunk"), ("blue", "turn_head")]:
        b.score(corner, tech)
        b.tick()
    for corner, delta in (("red", 1), ("blue", 1), ("blue", -1)):
        b.gamjeom(corner, delta)
        b.wait(0.5)
    b.end_round("auto")
    b.wait(1)
    b.parser.flush()
    return b


def check(system):
    b = scenario(system)
    p = b.parser
    assert p.mismatches == [], p.mismatches
    bonus = [d["tech"] for n, d in b.events if n.endswith("_SCORE") and d.get("bonus")]
    assert bonus == ["turning_trunk", "turning_head", "turning_trunk", "turning_head"], bonus
    for corner in ("blue", "red"):
        ours, truth = p.data[corner]["points"][0], b.r(corner, 1)
        assert int(ours["points"]) == truth["score"], (corner, ours, truth)
        assert ours["rotation_trunk"] == truth["rot_trunk"] and ours["rotation_head"] == truth["rot_head"]
        assert ours["trunk"] == truth["trunk"] + truth["rot_trunk"]
        assert ours["head"] == truth["head"] + truth["rot_head"]
        assert ours["punch"] == truth["punch"] and ours["adjust"] == 0, ours
        assert int(ours["penalties"]) == truth["gj"], (corner, ours["penalties"], truth["gj"])
    assert [n for n, _ in b.events if n == "ROUND_END"] == ["ROUND_END"]


def test_emulator_fop():
    check("fop")


def test_emulator_gen3():
    check("gen3")


def test_emulator_gen2():
    check("gen2")


def test_emulator_sensor_test():
    """The Sensor test button: Gen2 / Gen3 -> SENSOR_TEST_START / _END before
    the fight; FOP sends nothing (as the real FOP) but says so in the log."""
    for system in ("gen2", "gen3"):
        b = Bench(system)
        b.load({"id": "9"})
        b.wait(1)
        b.sensor_test(wait=b.wait)
        names = [n for n, _ in b.events]
        assert "SENSOR_TEST_START" in names and "SENSOR_TEST_END" in names, (system, names)
        assert "START_FIGHT" not in names, (system, names)
    b = Bench("fop")
    b.load({"id": "9"})
    b.wait(1)
    b.sensor_test(wait=b.wait)
    assert not [n for n, _ in b.events if n.startswith("SENSOR_TEST")]
    assert b.log and b.log[-1]["err"] == "not sent"


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"FAIL  {name}: {exc!r}")
    sys.exit(1 if failed else 0)

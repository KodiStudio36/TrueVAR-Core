"""True Kyorugi plugin, end to end, against an in-memory Realtime Database
and a fake schedule: judges' presses → points, rounds, winner, and the
scoreboard.* events Firebase Sync / the livestream receive.

    python tests/test_true_kyorugi_plugin.py
"""
import asyncio
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from plugins.kyorugi.true_kyorugi import plugin as tk  # noqa: E402

failures = 0


def check(cond, msg):
    global failures
    print(("OK   " if cond else "FAIL ") + msg)
    failures += not cond


# ── in-memory RTDB ──────────────────────────────────────────────────────
STORE: dict = {}


def _resolve(v):
    if isinstance(v, dict):
        if v == {".sv": "timestamp"}:
            return int(time.time() * 1000)
        return {k: _resolve(x) for k, x in v.items() if x is not None}
    return v


class MemRef:
    def __init__(self, path):
        self.parts = [p for p in path.split("/") if p]

    def _parent(self, create=False):
        node = STORE
        for p in self.parts[:-1]:
            if p not in node or not isinstance(node[p], dict):
                if not create:
                    return None
                node[p] = {}
            node = node[p]
        return node

    def get(self):
        node = STORE
        for p in self.parts:
            if not isinstance(node, dict) or p not in node:
                return None
            node = node[p]
        return __import__("copy").deepcopy(node)

    def set(self, value):
        self._parent(True)[self.parts[-1]] = _resolve(value)

    def update(self, value):
        cur = self.get() or {}
        for k, v in value.items():
            if v is None:
                cur.pop(k, None)
            else:
                cur[k] = _resolve(v)
        self.set(cur)

    def delete(self):
        parent = self._parent()
        if parent is not None:
            parent.pop(self.parts[-1], None)

    def child(self, path):
        return MemRef("/".join(self.parts + [path]))


class FakeQuery:
    def __init__(self, docs):
        self.docs = docs

    def collection(self, *_):
        return self

    def document(self, *_):
        return self

    def where(self, *_, **__):
        return self

    def order_by(self, *_):
        return self

    def stream(self):
        return [SimpleNamespace(id=d["id"], to_dict=lambda d=d: {k: v for k, v in d.items() if k != "id"})
                for d in self.docs]


MATCHES = [
    {"id": "T1_101", "displayNumber": 101, "categoryCode": "individual_seniors_male_68", "roundPhase": "F",
     "roundTime": "0:03", "breakTime": "0:01", "queuePosition": 1,
     "blue": {"name": "Blue Fighter", "country": "SVK", "entryId": "e1"},
     "red": {"name": "Red Fighter", "country": "CZE", "entryId": "e2"}},
    {"id": "T1_102", "displayNumber": 102, "categoryCode": "individual_seniors_male_68", "roundPhase": "F",
     "queuePosition": 2, "blue": {"name": "A"}, "red": {"name": "B"}},
]


class FakeDB:
    firestore_db = FakeQuery(MATCHES)

    def rtdb_reference(self, path):
        return MemRef(path)

    async def fetch_judges_registry(self, t, c):
        return MemRef(f"tournaments/{t}/courts/{c}/judges").get()

    async def create_judge_slot(self, t, c, n):
        MemRef(f"tournaments/{t}/courts/{c}/judges/{n}").set({"createdAt": 1})

    async def delete_judge_slot(self, t, c, n):
        MemRef(f"tournaments/{t}/courts/{c}/judges/{n}").delete()


class Bus:
    def __init__(self):
        self.events = []

    async def publish(self, name, data):
        self.events.append((name, data))


class Settings:
    def get_settings(self, name):
        return tk.TrueKyorugiSettings()


bus = Bus()
tournament = SimpleNamespace(id="T1", title="Cup", sport="taekwondo", discipline="kyorugi")
ctx = {"db": FakeDB(), "event_bus": bus, "settings_manager": Settings(), "tournament": tournament, "court_id": 1}
_log = lambda *a, **k: print(*a)
plugin = tk.TrueKyorugiPlugin(ctx, SimpleNamespace(info=_log, warning=_log, error=_log, debug=_log, bind=lambda **k: None))
LIVE = "tournaments/T1/courts/1/kyorugi"


def press(judge, corner, tech, t=None):
    token = MemRef(f"{LIVE}/live/token").get()
    key = f"k{time.time_ns()}{judge}"
    MemRef(f"{LIVE}/presses/{key}").set({"judge": judge, "corner": corner, "tech": tech,
                                         "t": t or int(time.time() * 1000), "token": token})


async def main():
    await plugin.start()
    plugin._task.cancel()                   # ticks are driven by hand below

    # kyorugi/live is written by a background writer: check it delivers,
    # then write synchronously so the checks below can read RTDB at once.
    plugin.live = {"token": "w", "stage": "ready"}
    await plugin._save()
    for _ in range(50):
        if MemRef(f"{LIVE}/live/token").get() == "w":
            break
        await asyncio.sleep(0.01)
    check(MemRef(f"{LIVE}/live/token").get() == "w", "background writer writes kyorugi/live")
    plugin.live = None
    MemRef(f"{LIVE}/live").delete()
    plugin._writer_task.cancel()
    _save = plugin._save

    async def save_now():
        await _save()
        await plugin._flush_save()
    plugin._save = save_now
    check(sorted(MemRef("tournaments/T1/courts/1/judges").get()) == ["1", "2", "3"], "3 judge slots created")
    check(len(plugin.matches) == 2 and plugin.current_match["id"] == "T1_101", "schedule loaded")

    app = FastAPI()
    app.include_router(plugin.get_router())
    c = TestClient(app)
    check(c.get("/api/true-kyorugi/panel").status_code == 200, "panel served")
    check(c.get("/api/true-kyorugi/screen").status_code == 200, "scoreboard served")

    await plugin.activate()
    live = MemRef(f"{LIVE}/live").get()
    check(live["stage"] == "ready" and live["roundSeconds"] == 3 and live["corners"]["blue"]["name"] == "Blue Fighter",
          "match live: ready, round time from the match doc")
    check(bus.events[-1][0] == "scoreboard.NEW_FIGHT" and bus.events[-1][1]["match_id"] == "101",
          "NEW_FIGHT with TkStrike's match_id (→ Firebase Sync archives to T1_101)")
    check(bus.events[-2][1]["blue"]["flag2"] == "sk" and bus.events[-2][1]["blue"]["flag3"] == "SVK", "flags like TkStrike")

    # presses before the round starts don't count
    press(1, "blue", "trunk"); press(2, "blue", "trunk")
    await plugin._tick()
    check(plugin._summary()["current"]["blue"] == 0, "presses before the round: no point")
    check(plugin.live["recent"][-1]["why"] == "no round under way", "...and shown as not counted")
    check(not MemRef(f"{LIVE}/presses").get(), "read presses are removed from RTDB")

    await plugin.timer_start()
    names = [e[0] for e in bus.events]
    check("scoreboard.START_FIGHT" in names and names[-1] == "scoreboard.START_ROUND", "START_FIGHT + START_ROUND")
    live_doc = MemRef(f"{LIVE}/live").get()
    check("timerStartedAtMs" not in live_doc, "no server clock for the tablets (they show no time)")
    check(live_doc.get("judgeLayout") == "punch_trunk", "tablet layout sent to the judges (default punch + trunk)")

    t = int(time.time() * 1000)
    press(1, "blue", "trunk", t); press(3, "blue", "trunk", t + 400)
    await plugin._tick()
    check(plugin._summary()["current"]["blue"] == 2, "2 of 3 judges within 1 s → trunk, 2 points")
    check(any(e[0] == "scoreboard.BLUE_SCORE" and e[1] == {"p_type": "2"} for e in bus.events), "BLUE_SCORE p_type 2")
    press(2, "blue", "trunk", t + 700)
    await plugin._tick()
    check(plugin._summary()["current"]["blue"] == 2, "third judge on the same kick: no extra point")

    press(1, "red", "punch", t + 100)
    await plugin._tick()
    check(plugin._summary()["current"]["red"] == 0, "one judge alone: no point (yet)")
    plugin._arbiter.grace_s = 0
    plugin._arbiter.window_ms = 0
    await plugin._tick()
    recent = MemRef(f"{LIVE}/live/recent").get()
    check(recent[-1]["ok"] is False and recent[-1]["corner"] == "red", "unconfirmed press reported")
    plugin._new_arbiter()

    # a double tap on head = turning head (6), from the 3-button layout
    t2 = int(time.time() * 1000)
    press(1, "red", "turning_head", t2); press(2, "red", "turning_head", t2 + 200)
    await plugin._tick()
    check(plugin._summary()["current"]["red"] == 6, "judges' turning head kick → 6 points")
    turning = [k for k, e in plugin.live["events"].items() if e["kind"] == "turning_head"]
    check(len(turning) == 1, "...one turning_head event")
    for k in turning:                       # back to the score the next checks expect
        del plugin.live["events"][k]

    await plugin.gamjeom(tk.GamjeomPayload(corner="red", points=1))
    await plugin.technique(tk.TechniquePayload(corner="red", technique="turning_head"))
    sm = plugin._summary()
    check(sm["current"] == {"blue": 3, "red": 6}, "operator: red turning head 6, red gam-jeom → blue +1")
    stable = [e for e in bus.events if e[0] == "scoreboard.stable_update"][-1][1]
    check(stable["blue"]["points"][0]["points"] == 3 and stable["red"]["points"][0]["rotation_head"] == 1
          and stable["red"]["points"][0]["penalties"] == 1 and stable["state"] == "fight",
          "stable_update in TkStrike shape (match_data)")

    # time runs out → round decided a moment later → break → round 2
    await asyncio.sleep(3.2)
    await plugin._tick()
    check(MemRef(f"{LIVE}/live/stage").get() == "round" and not plugin.live["timerRunning"], "0:00: clock stops")
    plugin._end_due = time.time() - 1
    await plugin._tick()
    rr = plugin.live["roundResults"]["1"]
    check(rr["winner"] == "red" and rr["type"] == "PTF", "round 1 to red on points")
    check(plugin.live["stage"] == "break" and plugin.live["timerRunning"], "break starts by itself")
    check(bus.events[-1][0] == "scoreboard.START_BREAK" or any(e[0] == "scoreboard.START_BREAK" for e in bus.events), "START_BREAK")
    await asyncio.sleep(1.1)
    await plugin._tick()
    check(plugin.live["stage"] == "ready" and plugin.live["round"] == 2, "after the break: round 2 ready")

    # round 2: point gap
    await plugin.timer_start()
    for _ in range(2):
        await plugin.technique(tk.TechniquePayload(corner="blue", technique="turning_head"))
    await plugin.technique(tk.TechniquePayload(corner="blue", technique="head"))
    check(plugin.live["roundResults"]["2"] == {**plugin.live["roundResults"]["2"], "winner": "blue", "type": "PTG"},
          "15-point gap ends round 2 for blue")

    # round 3: tied → superiority
    plugin._next_round() if plugin.live["stage"] == "break" else None
    check(plugin.live["round"] == 3, "round 3")
    await plugin.timer_start()
    await plugin.timer_toggle()
    check(not plugin.live["timerRunning"], "toggle stops a running clock")
    await plugin.timer_toggle()
    check(plugin.live["timerRunning"], "toggle starts it again")
    G = tk.GamjeomPayload
    red_gj = lambda: sorted(int(e.get("value") or 1) for e in plugin.live.get("events", {}).values()
                            if e["kind"] == "gamjeom" and e["corner"] == "red" and int(e["round"]) == 3)
    await plugin.gamjeom(G(corner="red", points=2))
    await plugin.gamjeom(G(corner="red", points=1))
    await plugin.gamjeom(G(corner="red", points=2, delta=-1))
    check(red_gj() == [1], "Shift on 'GJ passive (2)' removes the 2-point gam-jeom, not the last one")
    await plugin.gamjeom(G(corner="red", points=1, delta=-1))
    check(red_gj() == [], "Shift on 'Gam-jeom' removes the normal one")
    await plugin.technique(tk.TechniquePayload(corner="blue", technique="trunk"))
    await plugin.technique(tk.TechniquePayload(corner="red", technique="trunk"))
    await plugin.end_round()
    check(plugin.live["stage"] == "decision", "tied round → decision needed")
    wins_before = len([e for e in bus.events if e[0] == "scoreboard.WIN"])
    await plugin.round_winner(tk.WinnerPayload(corner="blue", type="SUP"))
    check(plugin.live["stage"] == "finished" and plugin.live["win"]["winner"] == "blue"
          and plugin.live["win"]["score"] == "2-1" and plugin.live["win"]["type"] == "SUP", "blue wins 2-1 (SUP)")
    wins = [e for e in bus.events if e[0] == "scoreboard.WIN"]
    check(len(wins) == wins_before + 1 and wins[-1][1]["win"] == "blue" and wins[-1][1]["match_id"] == "101"
          and wins[-1][1]["win_score"] == "2-1", "WIN published once, TkStrike shape (Firebase Sync archives it)")

    # state endpoint + restart resumes the live match
    st = c.get("/api/true-kyorugi/state").json()
    check(st["live"]["stage"] == "finished" and st["summary"]["roundsWon"] == {"blue": 2, "red": 1}, "/state")
    plugin2 = tk.TrueKyorugiPlugin(ctx, plugin.logger)
    await plugin2.start()
    plugin2._task.cancel()
    check(plugin2.live and plugin2.live["matchId"] == "T1_101" and plugin2.live["stage"] == "finished",
          "restart: live match resumed from RTDB")

    # settings: fewer judges → slot removed
    await plugin.save_settings({"judge_count": 2})
    check(sorted(MemRef("tournaments/T1/courts/1/judges").get()) == ["1", "2"], "judge_count 2 → slot 3 removed")
    check(MemRef("tournaments/T1/courts/1/kyorugi_settings/judge_count").get() == 2, "settings saved per court")
    await plugin.save_settings({"judge_layout": "punch_trunk_head"})
    check(MemRef(f"{LIVE}/live/judgeLayout").get() == "punch_trunk_head", "layout change reaches the tablets")
    try:
        await plugin.save_settings({"judge_layout": "nope"})
        check(False, "unknown layout refused")
    except Exception:
        check(True, "unknown layout refused")

    for name in ("punch_trunk", "punch_trunk_head"):
        r = c.get(f"/api/true-kyorugi/layout/{name}.png")
        check(r.status_code == 200 and r.content[:4] == b"\x89PNG", f"settings screenshot {name}")
    check(c.get("/api/true-kyorugi/layout/..%2Fpanel.png").status_code == 404, "only the two layout pictures")

    r = c.post("/api/true-kyorugi/select/1").json()
    check(r.get("state", {}).get("index") == 1, "a click answers with the new state (no second request)")


asyncio.run(main())
print("ALL PASSED" if not failures else f"{failures} FAILED")
sys.exit(1 if failures else 0)

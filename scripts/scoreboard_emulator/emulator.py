#!/usr/bin/env python3
"""Scoreboard emulator: sends UDP exactly like FOP (or TkStrike Gen2 / Gen3).

Test TrueVAR's listener without any scoring hardware. A page with buttons
(load match, clock, kicks, turning kicks, gam-jeom, IVR, medical, rounds,
winner) produces the same packet sequences as the real systems in
scripts/protocol_recorder recordings.

    python scripts/scoreboard_emulator/emulator.py                 # FOP -> 127.0.0.1:9998
    python scripts/scoreboard_emulator/emulator.py --to 192.168.1.20:9998 --system gen2
    open http://127.0.0.1:8770

Standard library only (Python 3.8+).
"""
from __future__ import annotations

import argparse
import json
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CORNERS = ("blue", "red")
NUM = {"blue": "1", "red": "2"}
OTHER = {"blue": "red", "red": "blue"}
DECISIONS = ("PTF", "PTG", "SUP", "RSC", "WDR", "DSQ", "DQB", "PUN")
# Gen2 / Gen3 hardware test: open, the four sensors, close
SENSOR_TEST = (1, 4, 2, 5, 3, 0)


def _round():
    # per corner, per round: score, gam-jeoms received, hits, technique counts
    return {"score": 0, "gj": 0, "hits": 0, "trunk": 0, "head": 0, "punch": 0,
            "rot_trunk": 0, "rot_head": 0, "kicks": []}


class Emulator:
    def __init__(self, target, system="fop", port_label=9998, clock_thread=True):
        self.target = target
        self.system = system
        self.port_label = port_label
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.lock = threading.RLock()
        self.log: list = []
        self.seq = 0
        self.bonus_delay = 1.0
        self.round_time = 120
        self.break_time = 60
        self.hit_level = 20
        self.match = None
        if clock_thread:                 # tests drive the clock themselves
            threading.Thread(target=self._clock_loop, daemon=True).start()
        self.reset_match()

    # ── formatting per system ─────────────────────────────────────────────
    @property
    def fop(self):
        return self.system == "fop"

    def clock_fmt(self, secs: int) -> str:
        m, s = divmod(max(0, int(secs)), 60)
        return f"{m}:{s:02d}" if self.fop else f"{m:02d}:{s:02d}"

    def send(self, *lines: str) -> None:
        for line in lines:
            text = line + (";" if self.fop and not line.endswith(";") else "")
            data = (text + "\r\n").encode("utf-8")
            try:
                self.sock.sendto(data, self.target)
                err = ""
            except OSError as e:
                err = str(e)
            with self.lock:
                self.seq += 1
                self.log.append({"seq": self.seq, "t": time.time(), "text": text, "err": err})
                del self.log[:-500]
            time.sleep(0.0005)   # keep order, like the real systems (~0.5 ms apart)

    # ── state ─────────────────────────────────────────────────────────────
    def reset_match(self):
        self.match = None
        self.rnd = 1
        self.rounds = {c: [_round() for _ in range(3)] for c in CORNERS}
        self.round_wins = [0, 0, 0]
        self.clock = self.round_time
        self.running = False
        self.in_break = False
        self.break_left = 0
        self.medical = None      # (corner, seconds left)
        self.medical_left = 0
        self.ended = False
        self.ivr_cards = {"blue": 1, "red": 1}
        self.ivr_open = None

    def r(self, corner, rnd=None):
        rounds = self.rounds[corner]
        rnd = rnd or self.rnd
        while len(rounds) < rnd:
            rounds.append(_round())
        return rounds[rnd - 1]

    def state(self):
        with self.lock:
            return {
                "system": self.system, "target": f"{self.target[0]}:{self.target[1]}",
                "match": self.match, "round": self.rnd, "clock": self.clock_fmt(self.clock),
                "running": self.running, "in_break": self.in_break,
                "break": self.clock_fmt(self.break_left), "medical": self.medical,
                "medical_left": self.clock_fmt(self.medical_left), "ended": self.ended,
                "ivr_cards": self.ivr_cards, "ivr_open": self.ivr_open,
                "round_wins": self.round_wins,
                "score": {c: self.r(c)["score"] for c in CORNERS},
                "gj": {c: self.r(c)["gj"] for c in CORNERS},
                "rounds": {c: [{k: v for k, v in x.items() if k != "kicks"} for x in self.rounds[c]]
                           for c in CORNERS},
                "bonus_delay": self.bonus_delay, "round_time": self.round_time,
                "break_time": self.break_time, "hit_level": self.hit_level,
            }

    # ── packet groups ─────────────────────────────────────────────────────
    def p_s11(self):
        parts = []
        for i in range(3):
            parts += [f"s1{i + 1}", str(self.r("blue", i + 1)["score"]),
                      f"s2{i + 1}", str(self.r("red", i + 1)["score"])]
        return "s11;" + ";".join(parts[1:])

    def p_sc(self):
        return f"sc1;{self.r('blue')['score']};sc2;{self.r('red')['score']}"

    def p_wg(self):
        return f"wg1;{self.r('blue')['gj']};wg2;{self.r('red')['gj']}"

    def p_sup(self):
        b, r = self.r("blue")["score"], self.r("red")["score"]
        return f"sup;{1 if b == r and b > 0 else 0}"

    def p_wrd(self):
        return "wrd;" + ";".join(f"rd{i + 1};{w}" for i, w in enumerate(self.round_wins[:3]))

    def score_packets(self, pt_line=None, hl_line=None):
        """Order as recorded: FOP hl, pt, s11, sc1, sup — Gen2/Gen3 hl, sc1, s11, pt."""
        if self.fop:
            lines = [x for x in (hl_line, pt_line) if x] + [self.p_s11(), self.p_sc(), self.p_sup()]
        else:
            lines = [x for x in (hl_line,) if x] + [self.p_sc(), self.p_s11()] + [x for x in (pt_line,) if x]
            if self.system == "gen3":
                lines.append(self.p_sup())
        self.send(*lines)

    # ── actions ───────────────────────────────────────────────────────────
    def load(self, a):
        with self.lock:
            self.reset_match()
            self.match = {
                "id": str(a.get("id") or "101"), "phase": a.get("phase") or "Final",
                "category": a.get("category") or "W -57kg", "division": a.get("division") or "Seniors",
                "blue": a.get("blue") or "Ján Kováč TEST", "blue_c": (a.get("blue_c") or "SVK").upper(),
                "red": a.get("red") or "Zoé O'Neil-Smith", "red_c": (a.get("red_c") or "IRL").upper(),
            }
            self.round_time = int(a.get("round_time") or self.round_time)
            self.hit_level = int(a.get("hit_level") or self.hit_level)
            self.clock = self.round_time
            m = self.match
            short = lambda n: (n[:9] + ".") if self.fop and len(n) > 10 else n
            rt = self.clock_fmt(self.round_time) if self.fop else str(self.round_time)
            uid = uuid.uuid4().hex if self.fop else "null"
            pre = "pre;fightLoaded" if self.fop else "pre;FightLoaded"
            lines = [pre]
            if not self.fop:
                lines.append("ref;;;ju1;;;ju2;;;ta;;;")
            lines += [
                f"at1;{short(m['blue'])};{m['blue']};{m['blue_c']};at2;{short(m['red'])};{m['red']};{m['red_c']}",
                f"mch;{m['id']};{m['phase']};{m['category']};{1 if self.fop else 0};#0000FF;#FFFFFF;#FF0000;#FFFFFF;"
                f"{uid};{m['division']};3;{rt};cntDown;{self.hit_level};5;",
                self.p_wg(), self.p_wrd(), self.p_s11(), self.p_sc(),
            ]
            if self.fop:
                lines += [self.p_sup(), "rnd;1"]
            else:
                lines += ["rnd;1"] + (["sup;0"] if self.system == "gen3" else [])
            lines.append("rdy;fightReady" if self.fop else "rdy;FightReady")
            self.send(*lines)

    def start(self):
        with self.lock:
            if not self.match or self.ended or self.medical:
                return
            if self.in_break:
                self.next_round()
                return
            if self.running:
                return
            self.running = True
            if self.clock == self.round_time:
                self.send(f"rnd;{self.rnd}")
            self.send(f"clk;{self.clock_fmt(self.clock)};start")

    def stop(self):
        with self.lock:
            if not self.running:
                return
            self.running = False
            if self.system != "gen2":           # Gen2 just stops ticking
                self.send(f"clk;{self.clock_fmt(self.clock)};stop")

    def next_round(self):
        with self.lock:
            self.in_break = False
            self.rnd += 1
            self.clock = self.round_time
            self.running = True
            if self.fop:
                self.send(self.p_sc(), self.p_wg(), f"rnd;{self.rnd}", f"clk;{self.clock_fmt(self.clock)};start")
            else:
                self.send(f"rnd;{self.rnd}", f"clk;{self.clock_fmt(self.clock)};start")

    def score(self, corner, tech, level=None):
        """tech: punch, trunk, head, turn_trunk, turn_head, below, plus1, minus1, unturn"""
        with self.lock:
            if not self.match or self.ended:
                return
            r, n = self.r(corner), NUM[corner]
            level = int(level or self.hit_level + 15)
            if tech == "below":
                r["hits"] += 1
                hl = f"hl{n};{max(1, self.hit_level // 2)}"
                self.send(hl, self.p_sup()) if self.fop else self.send(hl)
                return
            if tech == "plus1":                       # manual +1: sent as a punch
                r["score"] += 1
                r["punch"] += 1
                self.score_packets(pt_line=f"pt{n};1")
                return
            if tech == "minus1":                      # manual -1: score only
                if r["score"] <= 0:
                    return
                r["score"] -= 1
                if r["punch"]:
                    r["punch"] -= 1
                self.score_packets()
                return
            if tech == "unturn":                      # remove the last turning bonus
                turned = [k for k in r["kicks"] if k["turned"]]
                if not turned:
                    return
                k = turned[-1]
                k["turned"] = False
                r[f"rot_{k['tech']}"] -= 1
                r[k["tech"]] += 1
                r["score"] -= self.bonus(k["tech"])
                self.score_packets()
                return
            base = {"punch": "punch", "trunk": "trunk", "head": "head",
                    "turn_trunk": "trunk", "turn_head": "head"}[tech]
            value = {"punch": 1, "trunk": 2, "head": 3}[base]
            r["score"] += value
            r[base] += 1
            hl = None
            if base != "punch":
                r["hits"] += 1
                hl = f"hl{n};{level}"
                r["kicks"].append({"tech": base, "turned": False})
            self.score_packets(pt_line=f"pt{n};{value}", hl_line=hl)
            if tech.startswith("turn_"):
                kick = r["kicks"][-1]
                threading.Timer(self.bonus_delay, self._turn, args=(corner, kick, self.rnd)).start()

    def bonus(self, tech):
        if self.system == "gen2":
            return 2                                  # Gen2: +2 for trunk and head
        return {"trunk": 2, "head": 3}[tech]          # FOP / Gen3: doubled

    def _turn(self, corner, kick, rnd):
        with self.lock:
            if self.rnd != rnd or kick["turned"]:
                return
            r = self.r(corner)
            kick["turned"] = True
            r[kick["tech"]] -= 1
            r[f"rot_{kick['tech']}"] += 1
            r["score"] += self.bonus(kick["tech"])
            self.score_packets()                      # score only, no pt: like the real systems

    def gamjeom(self, corner, delta):
        with self.lock:
            if not self.match:
                return
            r, o = self.r(corner), self.r(OTHER[corner])
            if delta < 0 and r["gj"] == 0:
                return
            r["gj"] += delta
            o["score"] += delta
            if self.system == "gen2" and delta < 0:
                self.send(self.p_sc(), self.p_s11())     # Gen2 sends no wg1 on a removal
            elif self.fop:
                self.send(self.p_sc(), self.p_s11(), self.p_wg())
            else:
                self.send(self.p_sc(), self.p_s11(), self.p_wg())

    def ivr(self, corner, action):
        with self.lock:
            n = NUM[corner]
            if action == "request":
                if self.ivr_cards[corner] <= 0 or self.ivr_open:
                    return
                self.ivr_open = corner
                self.send(f"ch{n};")
            elif action in ("accept", "reject") and self.ivr_open == corner:
                self.ivr_open = None
                if action == "accept":
                    self.send(f"ch{n};0", self.p_s11(), self.p_sc(), self.p_wg(), self.p_sup(), f"ch{n};-1")
                else:
                    self.ivr_cards[corner] -= 1
                    self.send(f"ch{n};1", f"ch{n};-1")

    def medical_toggle(self, corner):
        with self.lock:
            if self.medical:
                c = self.medical
                self.medical = None
                if self.fop:
                    self.send(f"ij{NUM[c]};{self.clock_fmt(self.medical_left)};stop")
                return
            if self.running:
                self.stop()
            self.medical = corner
            self.medical_left = 60
            self.send(f"ij{NUM[corner]};1:00;start" if self.fop else "ij0;01:00;show")

    def end_round(self, winner="auto"):
        with self.lock:
            if not self.match or self.in_break:
                return
            self.running = False
            b, r = self.r("blue"), self.r("red")
            if winner == "auto":
                winner = "blue" if (b["score"], b["hits"]) >= (r["score"], r["hits"]) else "red"
            idx = self.rnd - 1
            while len(self.round_wins) <= idx:
                self.round_wins.append(0)
            self.round_wins[idx] = int(NUM[winner])
            lines = [self.p_wrd(), self.p_s11()]
            if self.system != "gen2":
                def st(c):
                    x = self.r(c)
                    return ";".join(str(v) for v in (x["trunk"], x["head"], x["punch"],
                                                     x["rot_trunk"], x["rot_head"], x["gj"]))
                lines.append(f"rst;{self.rnd};st1;{st('blue')};st2;{st('red')};")
            lines.append("rsr;")
            self.send(*lines)
            wins = {c: sum(1 for w in self.round_wins if w == int(NUM[c])) for c in CORNERS}
            if max(wins.values()) >= 2:
                return                               # decided: press Winner
            self.in_break = True
            self.break_left = self.break_time
            self.send(f"brk;{self.clock_fmt(self.break_left)};start" if self.fop
                      else f"brk;{self.clock_fmt(self.break_left)}")

    def win(self, corner, decision):
        with self.lock:
            if not self.match:
                return
            self.running = False
            self.in_break = False
            self.ended = True
            wins = {c: sum(1 for w in self.round_wins if w == int(NUM[c])) for c in CORNERS}
            name = self.match[corner]
            score = f"{wins['blue']}-{wins['red']}"
            word = corner if self.fop else corner.upper()
            self.send(f"win;{word}", f"wmh;{name};{score} {decision}")

    def connection(self, up: bool):
        word = "UDP" if self.fop else "Udp"
        self.send(f"{word} Port {self.port_label} {'connected' if up else 'disconnected'};")

    def sensor_test(self, step_s=1.5, wait=None):
        """Hardware test before the fight, as recorded from Gen2 / Gen3:
        hwt;1 opens it, 4 / 2 / 5 / 3 are the sensors, hwt;0 closes it.
        FOP sends nothing during its sensor test (fop_1.6.0 recording), so
        in FOP mode only a note goes to the log. `wait` replaces the real
        sleep (tests)."""
        if self.fop:
            self.note("Sensor test: FOP sends no packets for it (nothing for TrueVAR to see) "
                      "— switch System to TkStrike Gen2 / Gen3 to emulate it.")
            return

        def run():
            for v in SENSOR_TEST:
                self.send(f"hwt;{v}")
                if v:
                    (wait or time.sleep)(step_s)
        if wait:
            run()
        else:
            threading.Thread(target=run, daemon=True).start()

    def note(self, text: str) -> None:
        """A line in the page's packet log that was NOT sent."""
        with self.lock:
            self.seq += 1
            self.log.append({"seq": self.seq, "t": time.time(), "text": f"({text})", "err": "not sent"})
            del self.log[:-500]

    def raw(self, text):
        for line in text.splitlines():
            if line.strip():
                self.send(line.strip())

    # ── clocks (1 s ticks) ────────────────────────────────────────────────
    def _clock_loop(self):
        while True:
            time.sleep(1)
            with self.lock:
                if self.medical:
                    self.medical_left -= 1
                    tag = f"ij{NUM[self.medical]}" if self.fop else "ij0"
                    self.send(f"{tag};{self.clock_fmt(self.medical_left)}")
                    if self.medical_left <= 0:
                        self.medical_toggle(None)
                elif self.running:
                    self.clock -= 1
                    self.send(f"clk;{self.clock_fmt(self.clock)}")
                    if self.clock <= 0:
                        self.end_round("auto")
                elif self.in_break and self.break_left > 0:
                    self.break_left -= 1
                    self.send(f"brk;{self.clock_fmt(self.break_left)}")


PAGE = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Scoreboard emulator</title>
<style>
*{box-sizing:border-box}body{margin:0;font:14px system-ui,sans-serif;background:#0e0e10;color:#ddd;display:grid;grid-template-columns:1fr 420px;height:100vh}
main{padding:14px;overflow:auto}aside{border-left:1px solid #333;display:flex;flex-direction:column;overflow:hidden}
h1{font-size:16px;margin:0 0 8px}.muted{color:#888;font-size:12px}
.card{background:#18181b;border:1px solid #2c2c31;border-radius:10px;padding:12px;margin-bottom:12px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.row>label{display:flex;flex-direction:column;font-size:12px;color:#999;gap:3px}
input,select{background:#000;color:#eee;border:1px solid #444;border-radius:6px;padding:6px;font:inherit}
button{background:#2a2a30;color:#eee;border:1px solid #4a4a52;border-radius:8px;padding:9px 12px;cursor:pointer;font:inherit}
button:hover{filter:brightness(1.25)}.go{background:#14532d}.st{background:#7f1d1d}
#board{display:grid;grid-template-columns:1fr 160px 1fr;gap:10px;align-items:stretch}
.corner{border-radius:10px;padding:12px}.blue{background:#0f2350}.red{background:#4c1010}
.big{font-size:64px;font-weight:800;line-height:1}.name{font-size:16px;font-weight:600;margin-bottom:6px}
.mid{text-align:center;display:flex;flex-direction:column;justify-content:center;gap:6px}
.clock{font:700 40px ui-monospace,monospace}.btns{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:10px}
.btns button{padding:10px 4px;font-size:13px}.turn{background:#365314}
kbd{background:#333;border-radius:3px;padding:0 4px;font-size:11px;color:#aaa}
#log{flex:1;overflow:auto;font:12px/1.4 ui-monospace,monospace;padding:8px 12px;white-space:pre}
.err{color:#f87171}.tag{display:inline-block;padding:1px 6px;border-radius:5px;background:#333;font-size:12px}
</style></head><body>
<main>
 <h1>Scoreboard emulator <span class="tag" id="sys"></span> → <span class="tag" id="tgt"></span></h1>
 <div class="card"><div class="row">
  <label>System<select id="system"><option value="fop">FOP</option><option value="gen3">TkStrike Gen3</option><option value="gen2">TkStrike Gen2</option></select></label>
  <label>Send to<input id="target" size="16"></label>
  <label>Turning bonus after (s)<input id="bonus" type="number" step="0.1" min="0" style="width:80px"></label>
  <label>Break (s)<input id="brk" type="number" style="width:70px"></label>
  <button onclick="cfg()">Apply</button>
  <button onclick="act('connection',{up:true})">UDP connected</button><button onclick="act('connection',{up:false})">UDP disconnected</button>
 </div></div>
 <div class="card"><div class="row">
  <label>Match<input id="m_id" value="101" size="5"></label><label>Phase<input id="m_phase" value="Final" size="10"></label>
  <label>Category<input id="m_cat" value="W -57kg" size="12"></label><label>Division<input id="m_div" value="Seniors" size="9"></label>
  <label>Blue<input id="m_blue" value="Ján Kováč TEST" size="15"></label><label>Ctry<input id="m_bc" value="SVK" size="3"></label>
  <label>Red<input id="m_red" value="Zoé O'Neil-Smith" size="15"></label><label>Ctry<input id="m_rc" value="IRL" size="3"></label>
  <label>Round (s)<input id="m_rt" value="120" size="4"></label><label>Hit level<input id="m_hl" value="20" size="3"></label>
  <button class="go" onclick="load()">Load match <kbd>L</kbd></button>
  <button onclick="act('sensor_test')" title="TkStrike Gen2 / Gen3 only: FOP sends nothing for its sensor test">Sensor test</button>
 </div></div>
 <div id="board">
  <div class="corner blue"><div class="name" id="bn">–</div><div class="big" id="bs">0</div><div class="muted" id="bx"></div>
   <div class="btns">
    <button onclick="sc('blue','punch')">Punch <kbd>1</kbd></button><button onclick="sc('blue','trunk')">Trunk <kbd>2</kbd></button><button onclick="sc('blue','head')">Head <kbd>3</kbd></button>
    <button class="turn" onclick="sc('blue','turn_trunk')">Turn trunk <kbd>4</kbd></button><button class="turn" onclick="sc('blue','turn_head')">Turn head <kbd>5</kbd></button><button onclick="sc('blue','below')">Hit below <kbd>6</kbd></button>
    <button onclick="sc('blue','plus1')">Manual +1</button><button onclick="sc('blue','minus1')">Manual −1</button><button onclick="sc('blue','unturn')">Undo turning</button>
    <button onclick="act('gamjeom',{corner:'blue',delta:1})">Gam-jeom <kbd>7</kbd></button><button onclick="act('gamjeom',{corner:'blue',delta:-1})">− Gam-jeom</button><button onclick="act('medical',{corner:'blue'})">Medical</button>
    <button onclick="act('ivr',{corner:'blue',action:'request'})">IVR request</button><button onclick="act('ivr',{corner:'blue',action:'accept'})">IVR accept</button><button onclick="act('ivr',{corner:'blue',action:'reject'})">IVR reject</button>
   </div></div>
  <div class="mid"><div class="muted" id="rnd">round</div><div class="clock" id="clk">–</div><div class="muted" id="phase"></div>
   <button class="go" onclick="act('start')">Start <kbd>Space</kbd></button><button class="st" onclick="act('stop')">Stop <kbd>Space</kbd></button>
   <select id="rw"><option value="auto">round winner: by score</option><option value="blue">blue</option><option value="red">red</option></select>
   <button onclick="act('end_round',{winner:document.getElementById('rw').value})">End round</button>
   <select id="dec"></select><button onclick="act('win',{corner:'blue',decision:dec.value})">Blue wins</button><button onclick="act('win',{corner:'red',decision:dec.value})">Red wins</button>
  </div>
  <div class="corner red"><div class="name" id="rn">–</div><div class="big" id="rs">0</div><div class="muted" id="rx"></div>
   <div class="btns">
    <button onclick="sc('red','punch')">Punch <kbd>Q</kbd></button><button onclick="sc('red','trunk')">Trunk <kbd>W</kbd></button><button onclick="sc('red','head')">Head <kbd>E</kbd></button>
    <button class="turn" onclick="sc('red','turn_trunk')">Turn trunk <kbd>R</kbd></button><button class="turn" onclick="sc('red','turn_head')">Turn head <kbd>T</kbd></button><button onclick="sc('red','below')">Hit below <kbd>Y</kbd></button>
    <button onclick="sc('red','plus1')">Manual +1</button><button onclick="sc('red','minus1')">Manual −1</button><button onclick="sc('red','unturn')">Undo turning</button>
    <button onclick="act('gamjeom',{corner:'red',delta:1})">Gam-jeom <kbd>U</kbd></button><button onclick="act('gamjeom',{corner:'red',delta:-1})">− Gam-jeom</button><button onclick="act('medical',{corner:'red'})">Medical</button>
    <button onclick="act('ivr',{corner:'red',action:'request'})">IVR request</button><button onclick="act('ivr',{corner:'red',action:'accept'})">IVR accept</button><button onclick="act('ivr',{corner:'red',action:'reject'})">IVR reject</button>
   </div></div>
 </div>
 <div class="card" style="margin-top:12px"><div class="muted">Raw packets (one per line, sent as typed; FOP adds the trailing ;)</div>
  <div class="row"><input id="raw" style="flex:1" placeholder="e.g. sc1;5;sc2;3"><button onclick="act('raw',{text:raw.value})">Send</button></div></div>
</main>
<aside><div class="muted" style="padding:8px 12px;border-bottom:1px solid #333">Sent packets</div><div id="log"></div></aside>
<script>
const $=id=>document.getElementById(id);let after=0,S=null;
$('dec').innerHTML=%DECISIONS%.map(d=>`<option>${d}</option>`).join('');
async function api(p,b){const r=await fetch(p,{method:b?'POST':'GET',headers:{'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined});return r.json()}
const act=(a,b={})=>api('/api/'+a,b).then(refresh);
const sc=(c,t)=>act('score',{corner:c,tech:t});
function load(){act('load',{id:m_id.value,phase:m_phase.value,category:m_cat.value,division:m_div.value,blue:m_blue.value,blue_c:m_bc.value,red:m_red.value,red_c:m_rc.value,round_time:+m_rt.value,hit_level:+m_hl.value})}
function cfg(){act('config',{system:$('system').value,target:$('target').value,bonus_delay:+$('bonus').value,break_time:+$('brk').value})}
async function refresh(){
  const d=await api('/api/state?after='+after);S=d.state;
  $('sys').textContent=S.system.toUpperCase();$('tgt').textContent=S.target;
  if(document.activeElement.tagName!=='INPUT'&&document.activeElement.tagName!=='SELECT'){$('system').value=S.system;$('target').value=S.target;$('bonus').value=S.bonus_delay;$('brk').value=S.break_time}
  const m=S.match||{};$('bn').textContent=m.blue||'–';$('rn').textContent=m.red||'–';
  $('bs').textContent=S.score.blue;$('rs').textContent=S.score.red;
  const info=c=>{const r=S.rounds[c][S.round-1]||{};return `gam-jeom ${S.gj[c]} · hits ${r.hits||0} · IVR cards ${S.ivr_cards[c]} · rounds won ${S.round_wins.filter(w=>w==(c=='blue'?1:2)).length}`};
  $('bx').textContent=info('blue');$('rx').textContent=info('red');
  $('rnd').textContent=S.match?`Match #${m.id} · round ${S.round}`:'no match loaded';
  $('clk').textContent=S.medical?`+ ${S.medical_left}`:S.in_break?`brk ${S.break}`:S.clock;
  $('phase').textContent=S.ended?'ENDED':S.medical?`medical ${S.medical}`:S.in_break?'break':S.running?'running':'stopped';
  const log=$('log'),stick=log.scrollTop+log.clientHeight>=log.scrollHeight-20;
  for(const r of d.log){after=r.seq;const div=document.createElement('div');if(r.err)div.className='err';
    div.textContent=new Date(r.t*1000).toTimeString().slice(0,8)+'  '+r.text+(r.err?'  ✗ '+r.err:'');log.appendChild(div)}
  while(log.childNodes.length>800)log.removeChild(log.firstChild);if(stick)log.scrollTop=log.scrollHeight;
}
const KEYS={'1':['blue','punch'],'2':['blue','trunk'],'3':['blue','head'],'4':['blue','turn_trunk'],'5':['blue','turn_head'],'6':['blue','below'],
 'q':['red','punch'],'w':['red','trunk'],'e':['red','head'],'r':['red','turn_trunk'],'t':['red','turn_head'],'y':['red','below']};
document.addEventListener('keydown',e=>{
  if(['INPUT','SELECT','TEXTAREA'].includes(document.activeElement.tagName)||e.ctrlKey||e.altKey||e.metaKey)return;
  const k=e.key.toLowerCase();
  if(k===' '){e.preventDefault();act(S&&S.running?'stop':'start')}
  else if(KEYS[k]){e.preventDefault();sc(...KEYS[k])}
  else if(k==='7')act('gamjeom',{corner:'blue',delta:1});else if(k==='u')act('gamjeom',{corner:'red',delta:1});
  else if(k==='l')load();
});
refresh();setInterval(refresh,400);
</script></body></html>"""


def make_handler(emu: Emulator):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                body = PAGE.replace("%DECISIONS%", json.dumps(DECISIONS)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/state"):
                try:
                    after = int(self.path.split("after=")[-1])
                except ValueError:
                    after = 0
                with emu.lock:
                    log = [r for r in emu.log if r["seq"] > after]
                self._json({"state": emu.state(), "log": log})
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            a = json.loads(self.rfile.read(n) or b"{}")
            action = self.path.rsplit("/", 1)[-1]
            try:
                if action == "load":
                    emu.load(a)
                elif action == "start":
                    emu.start()
                elif action == "stop":
                    emu.stop()
                elif action == "score":
                    emu.score(a["corner"], a["tech"], a.get("level"))
                elif action == "gamjeom":
                    emu.gamjeom(a["corner"], int(a.get("delta", 1)))
                elif action == "ivr":
                    emu.ivr(a["corner"], a["action"])
                elif action == "medical":
                    emu.medical_toggle(a["corner"])
                elif action == "end_round":
                    emu.end_round(a.get("winner", "auto"))
                elif action == "win":
                    emu.win(a["corner"], a.get("decision", "PTF"))
                elif action == "connection":
                    emu.connection(bool(a.get("up", True)))
                elif action == "sensor_test":
                    emu.sensor_test()
                elif action == "raw":
                    emu.raw(a.get("text", ""))
                elif action == "config":
                    with emu.lock:
                        if a.get("system") in ("fop", "gen2", "gen3"):
                            emu.system = a["system"]
                        if a.get("target"):
                            h, p = a["target"].rsplit(":", 1)
                            emu.target = (h, int(p))
                        if a.get("bonus_delay") is not None:
                            emu.bonus_delay = max(0.0, float(a["bonus_delay"]))
                        if a.get("break_time"):
                            emu.break_time = int(a["break_time"])
                else:
                    return self._json({"error": "unknown action"}, 404)
            except (KeyError, ValueError) as e:
                return self._json({"error": str(e)}, 400)
            self._json({"ok": True})
    return H


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--to", default="127.0.0.1:9998", help="where the listener is (host:port)")
    ap.add_argument("--system", default="fop", choices=("fop", "gen2", "gen3"))
    ap.add_argument("--http-host", default="127.0.0.1")
    ap.add_argument("--http-port", type=int, default=8770)
    a = ap.parse_args()
    h, p = a.to.rsplit(":", 1)
    emu = Emulator((h, int(p)), a.system, port_label=int(p))
    srv = ThreadingHTTPServer((a.http_host, a.http_port), make_handler(emu))
    print(f"Emulating {a.system.upper()} -> UDP {a.to}", flush=True)
    print(f"Open http://{a.http_host}:{a.http_port}  (Ctrl+C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

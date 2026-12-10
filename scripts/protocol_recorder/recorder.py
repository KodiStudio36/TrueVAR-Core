#!/usr/bin/env python3
"""Scoreboard protocol recorder with a labeling UI (TkStrike Gen2 / Gen3 / FOP).

Records every UDP datagram the scoring software sends, byte for byte, into a
JSONL file, together with labels saying what was happening at that moment.
The recordings are the ground truth for building one stable parser.

Standard library only (Python 3.8+), runs on Windows / Linux / macOS.

  record   python recorder.py record --system gen3 --version 5.7.2 --udp 9998
           then open http://127.0.0.1:8765 and follow the steps
  replay   python recorder.py replay recordings/x.jsonl --to 127.0.0.1:9998 --speed 2
  summary  python recorder.py summary recordings/x.jsonl --no-clock
  scenarios python recorder.py scenarios > my_steps.json   (edit, then --scenarios my_steps.json)

File format (one JSON object per line, "k" = kind):
  meta     session info (system, version, ports, args)
  pkt      seq, t (epoch s), port, src, hex (exact bytes), text (decoded)
  step     event start|end, id, title, result ok|different|skip|redo|abandoned,
           blue/red (score typed by the operator, empty = same as detected),
           note, det (score the recorder decoded itself + change during the step)
  mark     quick label pressed during a free recording (label, note)
  note     free text;  setup = setup notes edited in the page
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import platform
import socket
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
print = functools.partial(print, flush=True)  # noqa: A001 — show output immediately (also when piped)

STEP_DEBOUNCE_S = 0.8   # ignore Done/Skip/Redo pressed this soon after a step started (double clicks)


# ── Scenario script ─────────────────────────────────────────────────────────
# Each step: what the operator should do in the scoring software. While a step
# is active every packet is attributed to it.
#   score   ask for the scoreboard shown afterwards
#   expect  corner whose score should change ("blue"/"red"); the page warns
#           when the other corner's score changes instead

SCORER_HINT = {
    "blue": "BLUE scores = kick the protector/headgear worn by RED. Check the points appear on BLUE's side.",
    "red": "RED scores = kick the protector/headgear worn by BLUE. Check the points appear on RED's side.",
}


def _scoring_steps(corner: str) -> list:
    c = corner.upper()
    hint = SCORER_HINT[corner]
    wait = " Wait 3 s before pressing Done (late packets)."
    steps = [
        {"id": f"{corner}_punch", "title": f"{c} scores: PUNCH (1 pt)",
         "text": f"Judges give {c} a punch with the joysticks. {wait}"},
        {"id": f"{corner}_trunk", "title": f"{c} scores: TRUNK kick (2 pt)",
         "text": f"{hint} Valid trunk kick with the sensor.{wait}"},
        {"id": f"{corner}_head", "title": f"{c} scores: HEAD kick (3 pt)",
         "text": f"{hint} Valid head kick with the sensor.{wait}"},
        {"id": f"{corner}_turn_trunk", "title": f"{c} scores: TURNING TRUNK (sensor + judges' joysticks)",
         "text": f"MOST IMPORTANT STEP. {hint} Valid trunk kick, then the judges press TURNING on their "
                 f"joysticks, like in a real match. If the joysticks do not work, fix that first.{wait}"},
        {"id": f"{corner}_turn_head", "title": f"{c} scores: TURNING HEAD (sensor + judges' joysticks)",
         "text": f"MOST IMPORTANT STEP. {hint} Valid head kick, then the judges press TURNING on their "
                 f"joysticks.{wait}"},
        {"id": f"{corner}_turn_trunk_operator", "title": f"{c}: turning trunk, bonus added by the OPERATOR",
         "text": f"{hint} Valid trunk kick, then the operator adds the turning bonus by hand in the "
                 f"software (how it is done when joysticks fail).{wait}"},
        {"id": f"{corner}_turn_judges_only", "title": f"{c}: judges press TURNING, but no sensor kick",
         "text": "Judges press the turning button while there was no valid sensor hit. "
                 "Does anything get sent? Wait 5 s."},
        {"id": f"{corner}_hit_below", "title": f"{c}: light sensor hit BELOW hit level",
         "text": f"{hint} Kick lightly so the hit registers but gives no points."},
    ]
    for st in steps:
        st.update(group=f"Scoring {c}", score=True,
                  expect=None if st["id"].endswith(("judges_only", "hit_below")) else corner)
    return steps


def default_scenarios() -> list:
    s = [
        {"id": "conn_app_start", "group": "Connection", "title": "Start the scoring software",
         "text": "Begin with the scoring software CLOSED (this recorder already running). Start it and wait "
                 "until it is fully loaded (+10 s)."},
        {"id": "conn_udp_on", "group": "Connection", "title": "Enable / connect the UDP output",
         "text": "Turn on or connect the network/UDP output to this computer. Write the settings "
                 "(IP, port, options) in the note."},
        {"id": "conn_receiver", "group": "Connection", "title": "Connect the receiver / sensor hardware",
         "text": "Plug in or pair the receiver / sensors and turn them on. Wait 10 s."},
        {"id": "conn_judges", "group": "Connection", "title": "Connect the judges' joysticks",
         "text": "Connect / pair all judge joysticks (and referee device). Wait 10 s. CHECK they work: "
                 "the turning-kick steps need them."},
        {"id": "idle", "group": "Setup", "title": "Baseline: do nothing for 15 s",
         "text": "No match loaded. Do not touch anything for 15 s."},
        {"id": "load_match", "group": "Setup", "title": "Load a match",
         "text": "Load a new match. Blue 'Ján Kováč TEST' (SVK), Red \"Zoë O'Neil-Smith\" (IRL), "
                 "category e.g. 'Seniors Female -57kg'. Write match no, category, hit level, round time "
                 "and round count in the note."},
        {"id": "reload_match", "group": "Setup", "title": "Load a DIFFERENT match, then the first one again",
         "text": "Load a different match (other names/category), then load the first match again. "
                 "Note both match numbers."},
        {"id": "hw_test", "group": "Setup", "title": "Sensor / hardware test",
         "text": "Open the sensor test, kick each sensor once, close the test."},
        {"id": "ready", "group": "Setup", "title": "Match ready",
         "text": "Do whatever the operator does just before round 1 (or nothing). Wait 5 s."},

        {"id": "r1_start", "group": "Round 1", "title": "Start round 1",
         "text": "Start the clock. Let it run 5 s."},
        {"id": "pause", "group": "Round 1", "title": "Pause clock (Kye-shi / time-out)",
         "text": "Stop the clock and keep it stopped for 5 s."},
        {"id": "resume", "group": "Round 1", "title": "Resume clock",
         "text": "Restart the clock. Wait 3 s."},
    ]
    s += _scoring_steps("blue") + _scoring_steps("red")
    combos = [
        ("combo_trunk_then_turn", "BLUE trunk, then within 2 s BLUE turning trunk (judges)", "blue"),
        ("combo_turn_twice", "BLUE two turning trunks ~3 s apart (judges)", "blue"),
        ("combo_head_then_turnhead", "RED head, then within 2 s RED turning head (judges)", "red"),
        ("combo_turn_late", "BLUE trunk, judges confirm turning only after ~5 s", "blue"),
        ("combo_both_same_time", "BLUE and RED trunk at the same moment", None),
        ("combo_turn_cross", "BLUE turning head, RED turning trunk within 1-2 s", None),
        ("combo_turn_during_pause", "Pause the clock, then try to give BLUE a turning trunk", "blue"),
    ]
    s += [{"id": i, "group": "Combos (rotation edge cases)", "title": t, "expect": e,
           "text": t + ". Wait 3 s.", "score": True} for i, t, e in combos]
    s += [
        {"id": "corr_plus_blue", "group": "Corrections", "title": "Manual +1 to BLUE", "expect": "blue",
         "text": "Operator adds 1 point to BLUE by correction.", "score": True},
        {"id": "corr_minus_blue", "group": "Corrections", "title": "Manual -1 to BLUE", "expect": "blue",
         "text": "Operator removes 1 point from BLUE.", "score": True},
        {"id": "corr_plus3_red", "group": "Corrections", "title": "Manual +3 to RED", "expect": "red",
         "text": "Operator adds 3 points to RED (one action if possible).", "score": True},
        {"id": "corr_remove_turn_red", "group": "Corrections", "title": "Remove a turning bonus from RED",
         "expect": "red", "text": "Undo a RED turning bonus (the way it is done after a wrong call).", "score": True},
        {"id": "gj_blue", "group": "Penalties", "title": "Gam-jeom to BLUE", "expect": "red",
         "text": "Give BLUE a gam-jeom (RED gets the point).", "score": True},
        {"id": "gj_red", "group": "Penalties", "title": "Gam-jeom to RED", "expect": "blue",
         "text": "Give RED a gam-jeom (BLUE gets the point).", "score": True},
        {"id": "gj_remove_blue", "group": "Penalties", "title": "Remove gam-jeom from BLUE", "expect": "red",
         "text": "Cancel BLUE's gam-jeom.", "score": True},
        {"id": "medical_start", "group": "Medical", "title": "Medical / doctor time for RED",
         "text": "Start medical time for RED. Let it run 10 s."},
        {"id": "medical_end", "group": "Medical", "title": "End medical time, resume",
         "text": "End medical time and resume the clock."},
        {"id": "ivr_blue_accept", "group": "IVR", "title": "BLUE video replay ACCEPTED",
         "text": "BLUE requests IVR; accept it and change the score. Note what changed and the remaining "
                 "IVR cards.", "score": True},
        {"id": "ivr_red_reject", "group": "IVR", "title": "RED video replay REJECTED",
         "text": "RED requests IVR; reject it. Note the remaining IVR cards.", "score": True},
        {"id": "ivr_red_accept", "group": "IVR", "title": "RED video replay ACCEPTED",
         "text": "RED requests IVR (if it has a card left); accept it. Note remaining cards.", "score": True},
        {"id": "ivr_blue_reject", "group": "IVR", "title": "BLUE video replay REJECTED",
         "text": "BLUE requests IVR (if it has a card left); reject it. Note remaining cards.", "score": True},
        {"id": "ivr_cancel", "group": "IVR", "title": "IVR requested, then cancelled",
         "text": "Request IVR for any corner, then cancel/close it without a decision. Skip if impossible."},
        {"id": "r1_end", "group": "Round 1", "title": "End round 1",
         "text": "Let the clock run out. Note round winner, how (points / hits / ...) and score.", "score": True},
        {"id": "break", "group": "Break", "title": "Break running", "text": "Let the break clock run 10 s."},
        {"id": "r2_start", "group": "Round 2", "title": "Start round 2",
         "text": "Start round 2. Give a few points to both (any). Note them.", "score": True},
        {"id": "r2_end", "group": "Round 2", "title": "End round 2 (point gap if possible)",
         "text": "End round 2, ideally by point gap (PTG). Note round winner + decision.", "score": True},
        {"id": "r3", "group": "Round 3", "title": "Round 3",
         "text": "If a round 3 happens, play it with a few points. Otherwise skip.", "score": True},
        {"id": "match_end", "group": "Match end", "title": "Match winner",
         "text": "Finish the match. Note winner, decision type (PTF/PTG/SUP/RSC/WDR/DSQ/PUN, ...) and final score.",
         "score": True},
        {"id": "after_end", "group": "Match end", "title": "After the end: wait 10 s",
         "text": "Do nothing for 10 s after the winner is shown."},
    ]
    for code, how in [("PTF", "final score: let all rounds run out"), ("RSC", "referee stops contest"),
                      ("DSQ", "gam-jeom limit"), ("WDR", "withdrawal"),
                      ("PUN", "referee punitive declaration"), ("SUP", "superiority")]:
        s.append({"id": f"end_{code.lower()}", "group": "Other endings",
                  "title": f"New short match ending by {code}",
                  "text": f"Load another match, start it, give 1-2 points, then end it by {code} ({how}). "
                          "Skip if not possible.", "score": True})
    s += [
        {"id": "edge_next_unfinished", "group": "Edge cases", "title": "Load next match without finishing",
         "text": "Start a match, give a point, then load another match without finishing the first."},
        {"id": "edge_reset_match", "group": "Edge cases", "title": "Reset / restart the running match",
         "text": "Reset the current match in the middle of a round."},
        {"id": "edge_restart_app", "group": "Edge cases", "title": "Close and reopen the software mid-match",
         "text": "YOU close the scoring software during a running match, YOU start it again, continue the "
                 "match. Note what you had to do to continue."},
        {"id": "edge_hitlevel", "group": "Edge cases", "title": "Change hit level",
         "text": "Change the hit level setting and load a match. Note old -> new value."},
        {"id": "edge_network", "group": "Edge cases", "title": "Network drop",
         "text": "Unplug the network cable (or disable Wi-Fi) for 10 s during a running round, give a point "
                 "while it is unplugged, then reconnect and wait 10 s."},
        {"id": "edge_sensor_drop", "group": "Edge cases", "title": "Sensor / receiver drop mid-round",
         "text": "During a running round turn off one sensor (or unplug the receiver) for 10 s, then reconnect it."},
        {"id": "edge_judge_drop", "group": "Edge cases", "title": "Judge joystick drop mid-round",
         "text": "During a running round disconnect one judge joystick for 10 s, then reconnect it."},
        {"id": "free", "group": "Free", "title": "Anything else weird you know about",
         "text": "Reproduce any situation that broke TrueVAR before. Describe it in the note. Use Redo for more."},
        {"id": "disc_judges", "group": "Disconnection", "title": "Disconnect the judges' joysticks",
         "text": "Disconnect / turn off all judge joysticks. Wait 10 s."},
        {"id": "disc_receiver", "group": "Disconnection", "title": "Disconnect the receiver / sensors",
         "text": "Turn off the sensors and unplug the receiver. Wait 10 s."},
        {"id": "disc_udp_off", "group": "Disconnection", "title": "Disable the UDP output",
         "text": "Turn off / disconnect the network output in the scoring software (skip if impossible). Wait 10 s."},
        {"id": "disc_app_close", "group": "Disconnection", "title": "Close the scoring software",
         "text": "Close the scoring software normally. Wait 10 s."},
    ]
    return s


QUICK_MARKS = [
    # (key, label)
    ("1", "blue punch"), ("2", "blue trunk"), ("3", "blue head"), ("4", "blue turn trunk"),
    ("5", "blue turn head"), ("6", "blue gam-jeom"), ("7", "blue IVR"),
    ("q", "red punch"), ("w", "red trunk"), ("e", "red head"), ("r", "red turn trunk"),
    ("t", "red turn head"), ("y", "red gam-jeom"), ("u", "red IVR"),
    ("a", "round start"), ("s", "pause"), ("d", "resume"), ("f", "round end"),
    ("g", "correction"), ("h", "medical"), ("j", "winner shown"), ("x", "WEIRD / BUG"),
]


# ── Live decoder (best effort, only for the page; the file keeps raw bytes) ──

class LiveDecoder:
    """Understands the TkStrike text commands seen so far (sc1, wg1, rnd, clk...).

    Unknown systems simply show nothing; recording is never affected.
    """
    CLOCKS = ("clk", "brk", "ij0")

    def __init__(self):
        self.blue = self.red = None
        self.gj_blue = self.gj_red = None
        self.round = None
        self.clock = ""          # e.g. "clk 01:23"
        self.clock_t = 0.0

    def feed(self, text: str, t: float) -> None:
        for line in text.replace("\r", "\n").split("\n"):
            p = line.strip().split(";")
            c = p[0].lower()
            try:
                if c == "sc1" and len(p) >= 4:
                    self.blue, self.red = int(p[1]), int(p[3])
                elif c == "wg1" and len(p) >= 4:
                    self.gj_blue, self.gj_red = int(p[1]), int(p[3])
                elif c == "rnd" and len(p) >= 2:
                    self.round = int(p[1])
                elif c in self.CLOCKS and len(p) >= 2:
                    self.clock, self.clock_t = f"{c} {p[1]}", t
            except ValueError:
                pass

    def snapshot(self) -> dict:
        return {"blue": self.blue, "red": self.red, "gj_blue": self.gj_blue, "gj_red": self.gj_red,
                "round": self.round}


def _delta(a, b):
    return None if a is None or b is None else b - a


# ── Recorder core ───────────────────────────────────────────────────────────

class Session:
    def __init__(self, path: Path, scenarios: list, meta: dict):
        self.path = path
        self.lock = threading.RLock()
        self.fh = open(path, "a", encoding="utf-8")
        self.seq = 0
        self.recent: list = []          # last records for the UI
        self.pkt_count = 0
        self.last_pkt_t = 0.0
        self.live = LiveDecoder()
        self.scenarios = scenarios
        self.status = [""] * len(scenarios)   # last result per step
        self.step_idx = 0
        self.step_started = 0.0
        self.step_base: dict = {}
        self.step_pkts: list = []             # non-clock packets of the current step
        self.setup_note = meta.get("notes", "")
        self.write(dict(meta, k="meta"))
        if scenarios:
            self._start_step()

    def write(self, rec: dict) -> dict:
        with self.lock:
            self.seq += 1
            rec.setdefault("t", time.time())
            rec["seq"] = self.seq
            self.fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.fh.flush()
            self.recent.append(rec)
            del self.recent[:-800]
            return rec

    def packet(self, data: bytes, port: int, src) -> None:
        text = data.decode("utf-8", errors="replace")
        with self.lock:
            rec = self.write({"k": "pkt", "port": port, "src": f"{src[0]}:{src[1]}",
                              "hex": data.hex(), "text": text})
            self.pkt_count += 1
            self.last_pkt_t = rec["t"]
            self.live.feed(text, rec["t"])
            if text.split(";")[0].strip().lower() not in LiveDecoder.CLOCKS:
                self.step_pkts.append(text.strip())
                del self.step_pkts[:-40]

    # steps
    def current(self) -> dict | None:
        if 0 <= self.step_idx < len(self.scenarios):
            return self.scenarios[self.step_idx]
        return None

    def detected(self) -> dict:
        now = self.live.snapshot()
        base = self.step_base or {}
        return dict(now, d_blue=_delta(base.get("blue"), now["blue"]),
                    d_red=_delta(base.get("red"), now["red"]),
                    pkts=list(self.step_pkts))

    def _start_step(self) -> None:
        st = self.current()
        if st:
            self.step_started = time.time()
            self.step_base = self.live.snapshot()
            self.step_pkts = []
            self.write({"k": "step", "event": "start", "id": st["id"], "title": st["title"],
                        "det": self.step_base})

    def end_step(self, result: str, blue: str = "", red: str = "", note: str = "", idx=None) -> bool:
        with self.lock:
            st = self.current()
            # stale page (another tab / double click) or too fast: ignore
            if not st or (idx is not None and idx != self.step_idx) \
                    or time.time() - self.step_started < STEP_DEBOUNCE_S:
                return False
            self.write({"k": "step", "event": "end", "id": st["id"], "title": st["title"],
                        "result": result, "blue": blue, "red": red, "note": note,
                        "det": self.detected(), "duration": round(time.time() - self.step_started, 3)})
            self.status[self.step_idx] = result
            if result != "redo":
                self.step_idx += 1
            self._start_step()
            return True

    def goto(self, idx: int) -> None:
        with self.lock:
            st = self.current()
            if st:
                self.write({"k": "step", "event": "end", "id": st["id"], "title": st["title"],
                            "result": "abandoned", "blue": "", "red": "", "note": "",
                            "det": self.detected()})
            self.step_idx = max(0, min(idx, len(self.scenarios)))
            self._start_step()


def udp_thread(session: Session, host: str, port: int, forward) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError as e:
        print(f"!! Cannot bind UDP {host}:{port}: {e}\n   Is TrueVAR (or another listener) using it? "
              f"Stop it or run TrueVAR on another port and use --forward.", file=sys.stderr)
        os._exit(2)
    fwd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if forward else None
    print(f"   listening UDP {host}:{port}" + (f"  -> forwarding to {forward[0]}:{forward[1]}" if forward else ""))
    while True:
        try:
            data, src = sock.recvfrom(65535)
        except OSError:          # Windows: ICMP port unreachable from a previous send
            continue
        session.packet(data, port, src)
        if fwd:
            try:
                fwd.sendto(data, forward)
            except OSError:
                pass


PAGE = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Protocol recorder</title>
<style>
*{box-sizing:border-box}body{margin:0;font:14px/1.4 system-ui,sans-serif;background:#111;color:#ddd;display:grid;grid-template-columns:480px 1fr;height:100vh}
#l{padding:14px;overflow:auto;border-right:1px solid #333}#r{display:flex;flex-direction:column;overflow:hidden}
h1{font-size:15px;margin:0 0 6px}.muted{color:#888;font-size:12px}
.card{background:#1b1b1b;border:1px solid #333;border-radius:8px;padding:12px;margin:10px 0}
.grp{color:#8ab4f8;font-size:12px;text-transform:uppercase}.ttl{font-size:18px;font-weight:600;margin:4px 0}
input,textarea,select{width:100%;background:#000;color:#eee;border:1px solid #444;border-radius:5px;padding:6px;font:inherit}
textarea{height:56px}.row{display:flex;gap:8px;margin-top:8px}.row>*{flex:1}
button{background:#2a2a2a;color:#eee;border:1px solid #555;border-radius:6px;padding:8px;cursor:pointer;font:inherit}
button:hover{background:#383838}button:disabled{opacity:.4;cursor:wait}.ok{background:#1e4620;border-color:#2e7d32}.diff{background:#4a3b10}
.blue{border-left:4px solid #3b82f6}.red{border-left:4px solid #ef4444}
#marks{display:grid;grid-template-columns:repeat(4,1fr);gap:5px}#marks button{padding:5px;font-size:12px;text-align:left}
kbd{background:#333;border-radius:3px;padding:0 4px;font-size:11px;color:#aaa}
#status{padding:8px 12px;border-bottom:1px solid #333;display:flex;gap:18px;flex-wrap:wrap}#status b{color:#fff}
#board{display:flex;gap:10px;margin-top:8px}#board div{flex:1;border-radius:6px;padding:6px 10px;font-size:22px;font-weight:700}
#board .b{background:#13284d}#board .r{background:#4d1414}#board small{font-size:12px;font-weight:400;color:#bbb;display:block}
.chk{display:flex;gap:6px;align-items:center;font-size:12px;color:#aaa}.chk input{width:auto}
#log{flex:1;overflow:auto;font:12px/1.35 ui-monospace,monospace;padding:6px 12px}
.p{white-space:pre-wrap;word-break:break-all}.p.cur{background:#16233a}.p.clk{color:#666}.s{color:#8ab4f8;font-weight:bold;margin-top:4px}.m{color:#facc15}
.warn{color:#f87171;font-weight:bold}.alert{background:#5b1a1a;border:1px solid #f87171;border-radius:6px;padding:6px 8px;margin-top:8px;font-weight:600}
.info{background:#3d3410;border:1px solid #facc15;border-radius:6px;padding:6px 8px;margin-top:8px}
.det{font:12px ui-monospace,monospace;color:#9ca3af;margin-top:6px;white-space:pre-wrap}
</style></head><body>
<div id="l">
 <h1>Protocol recorder</h1><div class="muted" id="file"></div>
 <div class="card"><div class="muted">Setup notes (hardware, joysticks working?, hit level, round time, rules)</div>
  <div class="row"><textarea id="setup"></textarea></div><div class="row"><button onclick="saveSetup()">Save setup notes</button></div></div>
 <div class="card" id="step"></div>
 <div class="card"><div class="row" style="margin-top:0"><label class="chk"><input type="checkbox" id="keys"> keyboard quick marks (only for free recording)</label></div>
  <div id="marks" style="margin-top:6px"></div><div class="row"><input id="mnote" placeholder="note for next mark / free note"><button onclick="freeNote()" style="flex:0 0 70px">Note</button></div></div>
</div>
<div id="r"><div id="status"></div><div id="log"></div></div>
<script>
let after=0, st=null, shownIdx=-1, renderedAt=0;
const $=id=>document.getElementById(id);
async function api(path, body){const r=await fetch(path,{method:body?'POST':'GET',headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});return r.json()}
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
const ICON={ok:'✓',different:'≠',skip:'↷',redo:'⟲',abandoned:'·'};
const sg=n=>n==null?'?':(n>0?'+'+n:String(n));
function renderStep(){
  const s=st.step, el=$('step'); shownIdx=st.idx; renderedAt=Date.now();
  if(!st.total){el.innerHTML='<div class="ttl">Free recording</div><div class="muted">No step script. Use quick marks and notes.</div>';return}
  if(!s){el.innerHTML='<div class="ttl">All steps done 🎉</div><div class="muted">Keep recording free, or stop with Ctrl+C in the terminal.</div><div class="row"><button onclick="go('+(st.idx-1)+')">← back</button></div>';return}
  el.innerHTML=`<div class="grp">${esc(s.group)} · step ${st.idx+1}/${st.total}</div><div class="ttl">${esc(s.title)}</div><div>${esc(s.text)}</div>
  <div id="board"></div><div id="detinfo"></div>
  ${s.score?'<div class="muted" style="margin-top:8px">Type the score only if the screen shows something different from the detected score above:</div><div class="row"><input id="sb" class="blue" placeholder="BLUE on screen"><input id="sr" class="red" placeholder="RED on screen"></div>':''}
  <textarea id="note" style="margin-top:8px" placeholder="what really happened / what the screen shows (required for Different)"></textarea>
  <div class="row"><button class="ok sb" onclick="end('ok')">✓ Done as described <kbd>Ctrl+Enter</kbd></button></div>
  <div class="row"><button class="diff sb" onclick="end('different')">≠ Different</button><button class="sb" onclick="end('redo')">⟲ Redo</button><button class="sb" onclick="end('skip')">↷ Skip</button></div>
  <div class="row"><button onclick="go(${st.idx-1})">← back</button><select onchange="go(+this.value)" style="flex:3">${st.titles.map((t,i)=>`<option value="${i}" ${i==st.idx?'selected':''}>${ICON[st.status[i]]||'  '} ${i+1}. ${esc(t)}</option>`).join('')}</select></div>`;
  // debounce: buttons unusable for a moment after a new step appears
  document.querySelectorAll('.sb').forEach(b=>{b.disabled=true;setTimeout(()=>b.disabled=false,800)});
  renderLive();
}
function renderLive(){
  const d=st.det, s=st.step; if(!s||!$('board'))return;
  const gj=(n)=>n==null?'':` <small>gam-jeom ${n}</small>`;
  $('board').innerHTML=`<div class="b">${d.blue??'–'} <small>BLUE ${sg(d.d_blue)} this step</small>${gj(d.gj_blue)}</div><div class="r">${d.red??'–'} <small>RED ${sg(d.d_red)} this step</small>${gj(d.gj_red)}</div>`;
  let html='';
  if(s.expect){
    const mine=s.expect==='blue'?d.d_blue:d.d_red, other=s.expect==='blue'?d.d_red:d.d_blue, O=s.expect==='blue'?'RED':'BLUE';
    if(other)html+=`<div class="alert">⚠ ${O}'s score changed (${sg(other)}) but this step expects ${s.expect.toUpperCase()}. Wrong protector / wrong button? If it was a mistake press Redo.</div>`;
    else if(!mine&&Date.now()-renderedAt>4000)html+=`<div class="info">No score change detected yet for ${s.expect.toUpperCase()}.</div>`;
  }
  html+=`<div class="det">packets this step: ${d.pkts.length?esc(d.pkts.join('  |  ')):'none'}</div>`;
  $('detinfo').innerHTML=html;
}
async function end(result){
  const note=($('note')||{}).value||'';
  if(result==='different'&&!note.trim()){alert('Describe what was different in the note.');return}
  if(Date.now()-renderedAt<800)return;
  document.querySelectorAll('.sb').forEach(b=>b.disabled=true);
  await api('/api/step',{idx:shownIdx,result,note,blue:($('sb')||{}).value||'',red:($('sr')||{}).value||''});
  await refresh(true);
}
async function go(i){await api('/api/goto',{idx:i});await refresh(true)}
async function mark(label){const n=$('mnote').value;$('mnote').value='';await api('/api/mark',{label,note:n});}
async function freeNote(){const n=$('mnote').value.trim();if(n){$('mnote').value='';await api('/api/note',{text:n})}}
async function saveSetup(){await api('/api/setup',{text:$('setup').value});$('setup').style.borderColor='#2e7d32'}
let showClock=false;
async function refresh(force){
  const d=await api('/api/poll?after='+after);
  const changed=force||!st||d.idx!==st.idx; st=d;
  if(changed)renderStep();else renderLive();
  $('file').textContent=d.file;
  const now=Date.now()/1000, age=d.last_pkt?(now-d.last_pkt).toFixed(1)+' s ago':'never';
  $('status').innerHTML=`<span>system <b>${esc(d.system)}</b></span><span>packets <b>${d.pkts}</b></span><span>last packet <b class="${!d.last_pkt||now-d.last_pkt>15?'warn':''}">${age}</b></span><span>clock <b>${esc(d.clock||'–')}</b>${d.clock&&now-d.clock_t>1.6?' <b class="warn">stopped</b>':''}</span><span>round <b>${d.det.round??'–'}</b></span><span>ports <b>${esc(d.ports)}</b></span><label class="chk"><input type="checkbox" ${showClock?'checked':''} onchange="showClock=this.checked;document.body.classList.toggle('sc',showClock)"> show clock packets</label>`;
  const log=$('log'), stick=log.scrollTop+log.clientHeight>=log.scrollHeight-30;
  for(const r of d.records){
    after=Math.max(after,r.seq);const div=document.createElement('div');
    const tm=new Date(r.t*1000).toTimeString().slice(0,8)+'.'+String(Math.floor(r.t*1000)%1000).padStart(3,'0');
    if(r.k==='pkt'){
      const c=r.text.split(';')[0].trim().toLowerCase(), isClk=['clk','brk','ij0'].includes(c)&&!/;(start|show)/.test(r.text);
      div.className='p cur'+(isClk?' clk':'');div.textContent=`${tm} :${r.port} ${r.src}  ${r.text.trim()}`;
      if(isClk)div.dataset.clk=1;
    }
    else if(r.k==='step'){div.className='s';div.textContent=`${tm} ── ${r.event==='start'?'▶':'■'} ${r.title}${r.result?' ['+r.result+']':''}${r.blue||r.red?' screen B '+r.blue+' : R '+r.red:''}${r.note?' — '+r.note:''}`;if(r.event==='start')log.querySelectorAll('.p.cur').forEach(e=>e.classList.remove('cur'))}
    else if(r.k==='mark'){div.className='m';div.textContent=`${tm} ★ ${r.label}${r.note?' — '+r.note:''}`}
    else if(r.k==='note'||r.k==='setup'){div.className='m';div.textContent=`${tm} ✎ ${r.text}`}
    else continue;
    log.appendChild(div);
  }
  while(log.childNodes.length>2500)log.removeChild(log.firstChild);
  if(stick)log.scrollTop=log.scrollHeight;
}
(async()=>{
  const q=await api('/api/marks'), first=await api('/api/poll?after=0');
  $('setup').value=first.setup||'';
  $('keys').checked=!first.total;
  $('marks').innerHTML=q.map(([k,l])=>`<button class="${l.startsWith('blue')?'blue':l.startsWith('red')?'red':''}" onclick="mark('${l}')"><kbd>${k}</kbd> ${l}</button>`).join('');
  document.addEventListener('keydown',e=>{
    if(e.ctrlKey&&e.key==='Enter'){e.preventDefault();end('ok');return}
    if(!$('keys').checked||['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName)||e.ctrlKey||e.altKey||e.metaKey)return;
    const m=q.find(([k])=>k===e.key.toLowerCase());if(m){e.preventDefault();mark(m[1])}
  });
  await refresh(true);setInterval(()=>refresh(false).catch(()=>{}),300);
})();
</script>
<style>.p.clk{display:none}body.sc .p.clk{display:block}</style>
</body></html>"""


def make_handler(session: Session, info: dict):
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
            if self.path == "/" or self.path.startswith("/?"):
                body = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/poll"):
                try:
                    after = int(self.path.split("after=")[-1]) if "after=" in self.path else 0
                except ValueError:
                    after = 0
                with session.lock:
                    recs = [r for r in session.recent if r["seq"] > after]
                    payload = {
                        "records": recs, "idx": session.step_idx, "step": session.current(),
                        "total": len(session.scenarios), "titles": [s["title"] for s in session.scenarios],
                        "status": session.status, "pkts": session.pkt_count,
                        "last_pkt": session.last_pkt_t or None, "det": session.detected(),
                        "clock": session.live.clock, "clock_t": session.live.clock_t,
                        "setup": session.setup_note, "file": str(session.path), **info,
                    }
                self._json(payload)
            elif self.path == "/api/marks":
                self._json(QUICK_MARKS)
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            if self.path == "/api/step":
                ok = session.end_step(body.get("result", "ok"), body.get("blue", ""),
                                      body.get("red", ""), body.get("note", ""), body.get("idx"))
                return self._json({"ok": ok})
            elif self.path == "/api/goto":
                session.goto(int(body.get("idx", 0)))
            elif self.path == "/api/mark":
                session.write({"k": "mark", "label": body.get("label", ""), "note": body.get("note", "")})
            elif self.path == "/api/note":
                session.write({"k": "note", "text": body.get("text", "")})
            elif self.path == "/api/setup":
                session.setup_note = body.get("text", "")
                session.write({"k": "setup", "text": session.setup_note})
            else:
                return self._json({"error": "not found"}, 404)
            self._json({"ok": True})
    return H


def cmd_record(a) -> None:
    if a.scenarios == "none":
        scenarios = []
    elif a.scenarios:
        scenarios = json.loads(Path(a.scenarios).read_text(encoding="utf-8"))
    else:
        scenarios = default_scenarios()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    tag = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in (a.tag or "session"))
    path = out / f"{stamp}_{a.system}_{tag}.jsonl"
    forward = None
    if a.forward:
        h, p = a.forward.rsplit(":", 1)
        forward = (h, int(p))
    meta = {
        "system": a.system, "version": a.version, "tag": a.tag, "notes": a.notes,
        "udp_ports": a.udp, "bind": a.bind, "forward": a.forward,
        "host": platform.node(), "os": platform.platform(), "python": platform.python_version(),
        "started": datetime.now().isoformat(timespec="seconds"), "format": 2,
    }
    session = Session(path, scenarios, meta)
    print(f"Recording to {path}")
    for port in a.udp:
        threading.Thread(target=udp_thread, args=(session, a.bind, port, forward), daemon=True).start()
    info = {"system": f"{a.system} {a.version}".strip(), "ports": ",".join(map(str, a.udp))}
    srv = ThreadingHTTPServer((a.http_host, a.http_port), make_handler(session, info))
    print(f"Open http://{'127.0.0.1' if a.http_host == '0.0.0.0' else a.http_host}:{a.http_port}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        session.write({"k": "note", "text": "recording stopped"})
        print(f"\nSaved {session.pkt_count} packets to {path}")


def load(path: str) -> list:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def cmd_replay(a) -> None:
    recs = [r for r in load(a.file) if r["k"] == "pkt" and (not a.port or r["port"] in a.port)]
    h, p = a.to.rsplit(":", 1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    print(f"Replaying {len(recs)} packets to {h}:{p} at {a.speed}x")
    prev = None
    for r in recs:
        if prev is not None and a.speed > 0:
            time.sleep(max(0.0, (r["t"] - prev) / a.speed))
        prev = r["t"]
        sock.sendto(bytes.fromhex(r["hex"]), (h, int(p)))
        if a.verbose:
            print(r["text"].strip())


def cmd_summary(a) -> None:
    recs = load(a.file)
    meta = next((r for r in recs if r["k"] == "meta"), {})
    pkts = [r for r in recs if r["k"] == "pkt"]
    print(f"{meta.get('system')} {meta.get('version')} · {meta.get('started')} · {len(pkts)} packets")
    cmds: dict = {}
    for r in pkts:
        c = r["text"].strip().split(";")[0]
        cmds[c] = cmds.get(c, 0) + 1
    print("commands:", ", ".join(f"{k}×{v}" for k, v in sorted(cmds.items(), key=lambda x: -x[1])))
    for r in recs:
        tm = datetime.fromtimestamp(r["t"]).strftime("%H:%M:%S.%f")[:-3]
        if r["k"] == "step":
            if r["event"] == "start":
                print(f"\n{tm} ▶ {r['title']}")
            else:
                extra = f" screen B {r['blue']} : R {r['red']}" if r.get("blue") or r.get("red") else ""
                det = r.get("det") or {}
                if det.get("blue") is not None:
                    extra += f" · detected B {det['blue']} ({det.get('d_blue')}) R {det['red']} ({det.get('d_red')})"
                print(f"{tm} ■ [{r['result']}]{extra} {r.get('note', '')}")
        elif r["k"] == "pkt":
            if a.no_clock and r["text"].startswith(("clk", "brk", "ij0")) \
                    and ";start" not in r["text"] and ";show" not in r["text"]:
                continue
            print(f"{tm}   {r['text'].strip()}")
        elif r["k"] in ("mark", "note", "setup"):
            print(f"{tm} ★ {r.get('label') or r.get('text')} {r.get('note', '')}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("record", help="record UDP + label in the browser")
    r.add_argument("--system", required=True, help="gen2 | gen3 | fop | other")
    r.add_argument("--version", default="", help="scoring software version, e.g. 5.7.2")
    r.add_argument("--tag", default="", help="short name, e.g. rotations or worlds-day1")
    r.add_argument("--notes", default="", help="setup notes (can also be edited in the page)")
    r.add_argument("--udp", type=int, action="append", help="UDP port to listen on (repeatable, default 9998)")
    r.add_argument("--bind", default="0.0.0.0")
    r.add_argument("--forward", default="", help="also send every packet to host:port (e.g. TrueVAR on 127.0.0.1:9997)")
    r.add_argument("--scenarios", default="", help="JSON step file, or 'none' for free recording")
    r.add_argument("--out", default=str(HERE / "recordings"))
    r.add_argument("--http-host", default="127.0.0.1")
    r.add_argument("--http-port", type=int, default=8765)

    p = sub.add_parser("replay", help="send a recording back over UDP")
    p.add_argument("file")
    p.add_argument("--to", default="127.0.0.1:9998")
    p.add_argument("--speed", type=float, default=1.0, help="0 = as fast as possible")
    p.add_argument("--port", type=int, action="append", help="only packets recorded on this port")
    p.add_argument("-v", "--verbose", action="store_true")

    s = sub.add_parser("summary", help="print steps with their packets")
    s.add_argument("file")
    s.add_argument("--no-clock", action="store_true", help="hide clock ticks (keeps ;start / ;show)")

    sub.add_parser("scenarios", help="print the default step list as JSON (to edit)")

    a = ap.parse_args()
    if a.cmd == "record":
        a.udp = a.udp or [9998]
        cmd_record(a)
    elif a.cmd == "replay":
        cmd_replay(a)
    elif a.cmd == "summary":
        cmd_summary(a)
    else:
        json.dump(default_scenarios(), sys.stdout, indent=2, ensure_ascii=False)
        print()


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:      # e.g. `summary ... | head`
        sys.stderr.close()

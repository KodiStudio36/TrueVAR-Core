"""True Kyorugi: kyorugi scored by judges on TrueVAR PE tablets.

Like True Poomsae: an operator panel (static/panel.html) with the court's
match queue, judges connected by QR code, and an audience scoreboard
(static/screen.html). Unlike TkStrike there is no PSS: each judge presses
PUNCH (1) or TRUNK (2) for a corner and this plugin decides, with
scoring.PressArbiter, whether enough judges agreed in time for a point.
Head and turning kicks, gam-jeoms and corrections are entered by the
operator.

To the rest of TrueVAR it looks exactly like the TkStrike listener: it
publishes the same scoreboard.* events with the same data shape
(scoring.tkstrike_points), so Firebase Sync writes match_data and archives
the result on WIN, and the TkStrike livestream extension works unchanged.

Realtime Database, under /tournaments/{tid}/courts/{court}/:
    match_data         Firebase Sync (TkStrike shape) — never written here
    kyorugi/live       this plugin's state of the live match: what the
                       panel, the scoreboard and the judges' tablets show
    kyorugi/presses    the judges' presses: {judge, corner, tech, t, token}
                       (written by TrueVAR PE, read here)
    kyorugi_settings   the court's settings (Settings in the panel)
    judges             judge slots 1..judge_count (shared with Poomsae)
"""
from __future__ import annotations

import asyncio
import copy
import math
import re
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from plugins.base_plugin import BasePlugin, Namespace, PluginState


def _load_local_module(module_name: str, file_name: str):
    """scoring.py, loaded by path like the Poomsae plugin's helpers, so it
    works however the plugin loader imports this file."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(module_name, Path(__file__).with_name(file_name))
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


ks = _load_local_module("true_kyorugi_scoring", "scoring.py")

STATIC = Path(__file__).parent / "static"
PANEL_HTML_PATH = STATIC / "panel.html"
SCREEN_HTML_PATH = STATIC / "screen.html"

TICK_SECONDS = 0.2            # presses + clock
REGISTRY_SECONDS = 2.0        # judges registry (panel chips)
SETTINGS_RETRY_SECONDS = 10
RECENT_DECISIONS = 14         # judge decisions kept for the panel / tablets

# Stages of the LIVE match
READY = "ready"               # round N not started (timer full, stopped)
ROUND = "round"               # round N under way (timer running or paused)
DECISION = "decision"         # round (or match) tied: superiority needed
BREAK = "break"               # rest between rounds
FINISHED = "finished"         # match decided (win set)
STAGE_LABELS = {READY: "Ready", ROUND: "Round", DECISION: "Decision", BREAK: "Break", FINISHED: "Finished"}

# TkStrike listener states (match_data.state)
TK_STATE = {READY: "ready", ROUND: "fight", DECISION: "fight", BREAK: "brk", FINISHED: "init"}

ROUND_PHASE_LABELS = {"PR": "Preliminary Round", "QF": "Quarter-Final", "SF": "Semi-Final",
                      "F": "Final", "EXH": "Exhibition", "R3": "Bronze"}


def round_phase_label(code: Optional[str]) -> str:
    if not code:
        return ""
    if code in ROUND_PHASE_LABELS:
        return ROUND_PHASE_LABELS[code]
    if code.startswith("R") and code[1:].isdigit():
        return f"Round of {code[1:]}"
    return code


def category_label(match: Optional[dict]) -> str:
    """"individual_juniors_male_plus_68" → "Individual Juniors Male +68kg"."""
    if not match:
        return ""
    if match.get("categoryLabel"):
        return match["categoryLabel"]
    code = str(match.get("categoryCode") or "").replace("ev-", "")
    weight = ""
    m = re.search(r"_plus_(\d+)$", code)
    if m:
        weight, code = f"+{m.group(1)}kg", code[:m.start()]
    else:
        m = re.search(r"_(\d+)$", code)
        if m:
            weight, code = f"-{m.group(1)}kg", code[:m.start()]
    words = " ".join(w[:1].upper() + w[1:] for w in code.split("_") if w)
    return f"{words} {weight}".strip()


def format_number(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)


def corner_country(corner: Optional[dict]):
    for key in ("country", "countryCode", "nationality", "nation"):
        if corner and corner.get(key):
            return corner[key]
    return None


def _flags(country) -> tuple[str, str]:
    """(flag2, flag3) as TkStrike sends them: alpha-2 lowercase + IOC code."""
    code = str(country or "").strip()
    if not code:
        return "", ""
    if len(code) == 2:
        return code.lower(), code.upper()
    try:
        from plugins.tkstrike.listener.universal.countries import ALPHA3_TO_ALPHA2
        return ALPHA3_TO_ALPHA2.get(code.upper(), "un"), code.upper()
    except Exception:
        return "", code.upper()


def _seconds(value, fallback: int) -> int:
    """"2:00" / "1:30" / 120 → seconds."""
    if value in (None, ""):
        return fallback
    try:
        if isinstance(value, str) and ":" in value:
            m, s = value.split(":", 1)
            return int(m) * 60 + int(s)
        return int(float(value))
    except (TypeError, ValueError):
        return fallback


def _clk(seconds: Optional[float]) -> str:
    s = max(0, math.ceil(seconds or 0))
    return f"{s // 60}:{s % 60:02d}"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _normalize_map(value) -> dict:
    """RTDB returns integer-like keys ("1", "2") as a list sometimes."""
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        return {str(i): v for i, v in enumerate(value) if v is not None}
    return {}


class TrueKyorugiSettings(BaseModel):
    # Judges on this court (slots 1..judge_count, connected by QR code).
    judge_count: int = Field(3, ge=1, le=5)
    # How many judges must press the same technique for a point.
    # 0 = majority (1 of 1, 2 of 2, 2 of 3, 3 of 4, 3 of 5).
    judges_required: int = Field(0, ge=0, le=5)
    # The judges' presses must fall within this many ms of the first one.
    agreement_window_ms: int = Field(1000, ge=200, le=3000)
    # Round / rest time when the match doc has no roundTime / breakTime.
    round_seconds: int = Field(120, ge=10, le=600)
    break_seconds: int = Field(60, ge=0, le=600)
    rounds: int = Field(3, ge=1, le=5)
    # True: best of three rounds (WT since 2022). False: total points.
    best_of_three: bool = True
    # A round ends at this point difference (WT: 15 from June 2026, 12
    # before). 0 = off.
    point_gap: int = Field(15, ge=0, le=60)
    # Gam-jeoms in a round that lose it (0 = off).
    gamjeom_limit: int = Field(5, ge=0, le=20)
    punch_points: int = Field(1, ge=0, le=10)
    trunk_points: int = Field(2, ge=0, le=10)
    head_points: int = Field(3, ge=0, le=10)
    turning_trunk_points: int = Field(4, ge=0, le=10)
    turning_head_points: int = Field(6, ge=0, le=10)
    # Start the rest timer by itself when a round is decided.
    auto_break: bool = True
    # External screen: RED on the left (RED | BLUE) instead of BLUE | RED.
    screen_red_left: bool = False
    # The judges' tablets (TrueVAR PE), buttons from the bottom up:
    # "punch_trunk" punch +1, trunk +2; "punch_trunk_head" adds head +3.
    # A double tap on trunk / head counts as the turning kick.
    judge_layout: Literal["punch_trunk", "punch_trunk_head"] = "punch_trunk"


PERSISTED_SETTINGS = tuple(TrueKyorugiSettings.model_fields)


class TechniquePayload(BaseModel):
    corner: str = Field(pattern="^(blue|red)$")
    technique: str = Field(pattern="^(punch|trunk|head|turning_trunk|turning_head)$")
    # -1 removes the last one of that technique in the current round
    delta: int = Field(1, ge=-1, le=1)


class GamjeomPayload(BaseModel):
    corner: str = Field(pattern="^(blue|red)$")
    # 2 = passivity in the last 10 seconds (WT 2026): one gam-jeom, 2 points
    points: int = Field(1, ge=1, le=2)
    delta: int = Field(1, ge=-1, le=1)


class AdjustPayload(BaseModel):
    corner: str = Field(pattern="^(blue|red)$")
    value: int = Field(ge=-20, le=20)


class EventDeletePayload(BaseModel):
    id: str


class TimerSetPayload(BaseModel):
    seconds: float = Field(ge=0, le=3600)


class WinnerPayload(BaseModel):
    corner: str = Field(pattern="^(blue|red)$")
    type: str = Field("SUP", pattern="^(PTF|PTG|TB|SUP|PUN|RSC|WDR|DSQ|DQB)$")


class RoundResultPayload(BaseModel):
    round: int = Field(ge=1, le=5)
    corner: Optional[str] = Field(None, pattern="^(blue|red)$")   # None: clear the result
    type: str = Field("SUP", pattern="^(PTF|PTG|TB|SUP|PUN)$")


class TrueKyorugiPlugin(BasePlugin):
    name_ = "True Kyorugi"

    def __init__(self, core_context: dict, logger):
        super().__init__(core_context, logger)
        self.tournament = None
        self.tournament_id: Optional[str] = None
        self.court_id: Optional[str] = None
        self.sport_id: Optional[str] = None
        self.discipline_id: Optional[str] = None
        self.matches: list[dict] = []
        self.active_index = 0
        # The LIVE match's state, mirrored to RTDB kyorugi/live. None:
        # nothing is live on this court.
        self.live: Optional[dict] = None
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._settings_override: dict = {}
        self._settings_loaded = False
        self._settings_retry: Optional[asyncio.Task] = None
        self._arbiter: Optional[ks.PressArbiter] = None
        self._seen_presses: set = set()
        self._paused_at: Optional[float] = None       # time.time() of the last stop
        self._end_due: Optional[float] = None         # round over at time: decide then
        self._last_clk: Optional[str] = None
        self._judge_activity: dict = {}               # judge -> {"at", "count"}
        self._sent_result: Optional[str] = None       # matchId whose WIN was published
        # kyorugi/live is written by a background writer (_writer), never
        # inside an operator's request: a click answers as soon as the state
        # has changed in memory. Only the newest payload is written.
        self._pending_save: Optional[dict] = None
        self._save_event = asyncio.Event()
        self._writer_task: Optional[asyncio.Task] = None
        self._registry_cache: dict = {}               # judges registry, refreshed by _loop
        self._registry_read_at = 0.0

    # ── BasePlugin ───────────────────────────────────────────────────
    @property
    def name(self) -> str:
        return self.name_

    @property
    def requires_internet(self) -> bool:
        return True

    @property
    def settings_schema(self):
        return TrueKyorugiSettings

    namespace: str = Namespace.TRUEVAR
    settings_ui: Optional[str] = None

    @property
    def db(self):
        return self.core_context["db"]

    def _base_settings(self) -> TrueKyorugiSettings:
        return self.core_context["settings_manager"].get_settings(self.name)

    def _settings(self) -> TrueKyorugiSettings:
        base = self._base_settings()
        return base.model_copy(update=self._settings_override) if self._settings_override else base

    def _rules(self) -> "ks.Rules":
        s = self._settings()
        return ks.Rules(
            values={"punch": s.punch_points, "trunk": s.trunk_points, "head": s.head_points,
                    "turning_trunk": s.turning_trunk_points, "turning_head": s.turning_head_points},
            point_gap=s.point_gap, gamjeom_limit=s.gamjeom_limit, rounds=s.rounds,
            best_of_three=s.best_of_three)

    def _ref(self, path: str):
        full = f"tournaments/{self.tournament_id}/courts/{self.court_id}/{path}"
        if hasattr(type(self.db), "rtdb_reference"):
            return self.db.rtdb_reference(full)
        from firebase_admin import db as rtdb
        return rtdb.reference(full, app=getattr(self.db, "app", None))

    async def _rtdb(self, fn):
        return await asyncio.to_thread(fn)

    # ── Lifecycle ────────────────────────────────────────────────────
    def _bind_context(self) -> bool:
        t = self.core_context.get("tournament")
        court = self.core_context.get("court_id")
        if t is None or not court:
            return False
        self.tournament = t
        self.tournament_id, self.court_id = t.id, str(court)
        self.sport_id, self.discipline_id = t.sport, t.discipline
        return True

    async def start(self) -> None:
        self.set_status(PluginState.STARTING)
        if not self._bind_context():
            self.set_status(PluginState.WAITING, "No tournament/court bound yet.")
            return
        await self._reload_matches()
        self._settings_loaded = await self._load_settings()
        if self._settings_loaded:
            await self._safe_reconcile_judges()
        else:
            self._settings_retry = asyncio.create_task(self._retry_settings())
        await self._resume_live()
        self._save_event = asyncio.Event()
        self._writer_task = asyncio.create_task(self._writer())
        self._task = asyncio.create_task(self._loop())
        self.set_status(PluginState.ACTIVE)

    async def stop(self) -> None:
        for task in (self._task, self._settings_retry, self._writer_task):
            if task:
                task.cancel()
        self._task = self._settings_retry = self._writer_task = None
        await self._flush_save()
        self.set_status(PluginState.STOPPED)

    async def on_settings_changed(self, new_settings) -> None:
        await self.stop()
        await self.start()

    # ── Settings (RTDB kyorugi_settings) ─────────────────────────────
    async def _load_settings(self) -> bool:
        try:
            saved = await self._rtdb(lambda: self._ref("kyorugi_settings").get())
        except Exception as exc:
            self.logger.warning(f"[{self.name}] couldn't read settings: {exc}")
            return False
        if saved is None:
            self._settings_override = {}
            return True
        if not isinstance(saved, dict):
            return False
        try:
            values = {k: saved[k] for k in PERSISTED_SETTINGS if k in saved}
            valid = TrueKyorugiSettings.model_validate({**self._base_settings().model_dump(), **values})
        except Exception as exc:
            self.logger.warning(f"[{self.name}] saved settings invalid, ignored: {exc}")
            return False
        self._settings_override = valid.model_dump()
        return True

    async def _retry_settings(self) -> None:
        while not self._settings_loaded:
            await asyncio.sleep(SETTINGS_RETRY_SECONDS)
            if await self._load_settings():
                self._settings_loaded = True
                await self._safe_reconcile_judges()

    async def _safe_reconcile_judges(self) -> None:
        """Judge slots are exactly 1..judge_count (only once the court's
        settings are known: a default count must never delete slots)."""
        try:
            target = self._settings().judge_count
            registry = _normalize_map(await self.db.fetch_judges_registry(self.tournament_id, self.court_id))
            existing = {int(k) for k in registry if str(k).isdigit()}
            for n in range(1, target + 1):
                if n not in existing:
                    await self.db.create_judge_slot(self.tournament_id, self.court_id, n)
            for n in existing:
                if n > target:
                    await self.db.delete_judge_slot(self.tournament_id, self.court_id, n)
        except Exception as exc:
            self.logger.warning(f"[{self.name}] judge slot sync failed: {exc}")
        self._registry_read_at = 0.0     # show the new slots at the next tick

    # ── Schedule ─────────────────────────────────────────────────────
    async def _reload_matches(self) -> None:
        selected = self.current_match.get("id") if self.current_match else None
        from google.cloud.firestore_v1.base_query import FieldFilter

        def fetch():
            q = (self.db.firestore_db.collection("sports").document(self.sport_id)
                 .collection("disciplines").document(self.discipline_id).collection("matches")
                 .where(filter=FieldFilter("tournamentId", "==", self.tournament_id))
                 .where(filter=FieldFilter("courtId", "==", self.court_id))
                 .order_by("queuePosition"))
            out = []
            for doc in q.stream():
                d = doc.to_dict()
                d["id"] = doc.id
                out.append(d)
            return out

        try:
            self.matches = await asyncio.to_thread(fetch)
        except Exception as exc:
            self.logger.warning(f"[{self.name}] couldn't load the schedule: {exc}")
            self.matches = []
        idx = self._index_of(selected or (self.live or {}).get("matchId"))
        self.active_index = idx if idx is not None else 0

    def _index_of(self, match_id) -> Optional[int]:
        return next((i for i, m in enumerate(self.matches) if m.get("id") == match_id), None) if match_id else None

    @property
    def current_match(self) -> Optional[dict]:
        return self.matches[self.active_index] if 0 <= self.active_index < len(self.matches) else None

    def _corner_name(self, corner: Optional[dict]) -> Optional[str]:
        if not corner:
            return None
        if corner.get("name"):
            return corner["name"]
        src = corner.get("source") or {}
        if src.get("matchId"):
            feeder = next((m for m in self.matches if m.get("id") == src["matchId"]), None)
            if feeder is not None:
                return f"Winner of №{format_number(feeder.get('displayNumber'))}"
            return "Winner of previous match"
        return "To be decided"

    def _corner(self, corner: Optional[dict]) -> dict:
        corner = corner or {}
        return {"entryId": corner.get("entryId"), "name": self._corner_name(corner),
                "club": corner.get("clubName") or corner.get("club"), "country": corner_country(corner)}

    def _category_bounds(self, index: int) -> tuple[int, int]:
        code = self.matches[index].get("categoryCode")
        a = b = index
        while a > 0 and self.matches[a - 1].get("categoryCode") == code:
            a -= 1
        while b + 1 < len(self.matches) and self.matches[b + 1].get("categoryCode") == code:
            b += 1
        return a, b

    def _queue(self) -> list[dict]:
        live_id = (self.live or {}).get("matchId")
        return [{
            "id": m.get("id"), "index": i,
            "number": format_number(m.get("displayNumber")),
            "category": category_label(m), "phase": round_phase_label(m.get("roundPhase")),
            "blue": self._corner_name(m.get("blue")), "red": self._corner_name(m.get("red")),
            "status": m.get("status"), "winner": m.get("win") or None,
            "isSelected": i == self.active_index, "isLive": m.get("id") == live_id,
        } for i, m in enumerate(self.matches)]

    def _match_number(self, match: dict) -> str:
        """The match's number as TkStrike sends it (match_data.match_id):
        Firebase Sync archives to `{tournamentId}_{match_id}`, which is the
        match doc's own id when it was pushed by the bracket builder."""
        doc_id = str(match.get("id") or "")
        prefix = f"{self.tournament_id}_"
        if doc_id.startswith(prefix):
            return doc_id[len(prefix):]
        return format_number(match.get("displayNumber"))

    # ── Live match state ─────────────────────────────────────────────
    def _new_live(self, m: dict) -> dict:
        s = self._settings()
        round_s = _seconds(m.get("roundTime"), s.round_seconds)
        return {
            "matchId": m.get("id"),
            "number": self._match_number(m),
            "displayNumber": format_number(m.get("displayNumber")),
            "categoryCode": m.get("categoryCode"),
            "categoryLabel": category_label(m),
            "roundPhase": m.get("roundPhase"),
            "roundPhaseLabel": round_phase_label(m.get("roundPhase")),
            "hitLevel": m.get("hitLevel") or 0,
            # New per activation: the tablets clear their screens, and
            # presses of an earlier match are ignored.
            "token": secrets.token_hex(6),
            "activatedAt": datetime.now(timezone.utc).isoformat(),
            "stage": READY, "round": 1, "roundCount": s.rounds,
            "roundSeconds": round_s,
            "breakSeconds": _seconds(m.get("breakTime"), s.break_seconds),
            "timerRunning": False, "timerRemainingSeconds": round_s,
            "timerStartedAt": None,
            "fightStartedAt": None,
            "corners": {"blue": self._corner(m.get("blue")), "red": self._corner(m.get("red"))},
            "events": {},
            "roundResults": {},
            "win": None,
            "recent": [],
            "judgeCount": s.judge_count,
            "judgesRequired": ks.required_judges(s.judge_count, s.judges_required),
            "windowMs": s.agreement_window_ms,
            "judgeLayout": s.judge_layout,
        }

    def _events(self) -> list[dict]:
        evs = _normalize_map((self.live or {}).get("events"))
        return [dict(v, id=k) for k, v in sorted(evs.items())]

    def _summary(self) -> dict:
        if not self.live:
            return ks.summarize([], {}, self._rules(), 1)
        return ks.summarize(self._events(), _normalize_map(self.live.get("roundResults")),
                            self._rules(), int(self.live.get("round") or 1))

    def _remaining(self, allow_negative=False) -> Optional[float]:
        lv = self.live or {}
        base = lv.get("timerRemainingSeconds")
        if base is None:
            return None
        if not lv.get("timerRunning"):
            return float(base)
        try:
            started = datetime.fromisoformat(lv["timerStartedAt"])
        except Exception:
            return float(base)
        left = float(base) - (datetime.now(timezone.utc) - started).total_seconds()
        return left if allow_negative else max(0.0, left)

    def _new_arbiter(self) -> None:
        s = self._settings()
        self._arbiter = ks.PressArbiter(ks.required_judges(s.judge_count, s.judges_required),
                                        s.agreement_window_ms)

    async def _resume_live(self) -> None:
        """After a restart: carry on with the live match from RTDB."""
        try:
            saved = await self._rtdb(lambda: self._ref("kyorugi/live").get())
        except Exception as exc:
            self.logger.info(f"[{self.name}] couldn't read kyorugi/live: {exc}")
            saved = None
        if isinstance(saved, dict) and self._index_of(saved.get("matchId")) is not None:
            saved.setdefault("events", {})
            saved.setdefault("roundResults", {})
            saved["recent"] = list(saved.get("recent") or [])
            self.live = saved
            self.active_index = self._index_of(saved["matchId"])
            if self.live.get("win"):
                self._sent_result = self.live["matchId"]
        self._new_arbiter()

    async def _save(self) -> None:
        """Writes kyorugi/live (what the panel, the scoreboard and the
        tablets read) and tells the rest of TrueVAR (stable_update)."""
        if not self.live:
            return
        payload = copy.deepcopy(self.live)
        payload["summary"] = self._summary()
        payload["updatedAt"] = {".sv": "timestamp"}
        self._pending_save = payload
        self._save_event.set()
        await self._publish("stable_update", self._tk_payload())

    async def _writer(self) -> None:
        """Writes the newest kyorugi/live payload; clicks made while a write
        is on its way are merged into the next one."""
        while True:
            await self._save_event.wait()
            self._save_event.clear()
            payload, self._pending_save = self._pending_save, None
            if payload is None:
                continue
            try:
                await self._write_live(payload)
            except asyncio.CancelledError:
                if self._pending_save is None:
                    self._pending_save = payload      # written by stop()
                raise
            except Exception as exc:
                self.logger.info(f"[{self.name}] kyorugi/live write failed, retrying: {exc}")
                if self._pending_save is None:
                    self._pending_save = payload
                await asyncio.sleep(1.0)
                self._save_event.set()

    async def _write_live(self, payload: dict) -> None:
        # Written only when something changes (score, start / stop, round):
        # the tablets show no clock, so nothing is written every second.
        await self._rtdb(lambda: self._ref("kyorugi/live").set(payload))

    async def _flush_save(self) -> None:
        """Writes a payload still waiting for the writer (on stop)."""
        payload, self._pending_save = self._pending_save, None
        if payload is not None:
            try:
                await self._write_live(payload)
            except Exception as exc:
                self.logger.info(f"[{self.name}] final kyorugi/live write failed: {exc}")

    async def _publish(self, event: str, data: Optional[dict] = None) -> None:
        bus = self.core_context.get("event_bus")
        if bus is None:
            return
        try:
            await bus.publish(f"scoreboard.{event}", data if data is not None else {})
        except Exception as exc:
            self.logger.info(f"[{self.name}] publish scoreboard.{event} failed: {exc}")

    def _tk_payload(self) -> dict:
        """The live match as the TkStrike listener describes it."""
        lv = self.live or {}
        pts = ks.tkstrike_points(self._summary())
        win = lv.get("win") or {}
        corners = lv.get("corners") or {}

        def fighter(c):
            corner = corners.get(c) or {}
            flag2, flag3 = _flags(corner.get("country"))
            return {"name": corner.get("name") or "", "flag2": flag2, "flag3": flag3, "points": pts[c]}

        return {
            "match_id": lv.get("number"),
            "title": " · ".join(x for x in (lv.get("categoryLabel"), lv.get("roundPhaseLabel")) if x),
            "category": lv.get("categoryCode") or "",
            "hitLevel": lv.get("hitLevel") or 0,
            "round": min(3, int(lv.get("round") or 1)),
            "clk": _clk(self._remaining()),
            "state": TK_STATE.get(lv.get("stage"), "init"),
            "win": win.get("winner") or "",
            "win_score": win.get("score") or "",
            "win_type": (win.get("type") or "").lower(),
            "fight_started": bool(lv.get("fightStartedAt")),
            "start_time": lv.get("fightStartedAt"),
            "doctor": False,
            "blue": fighter("blue"),
            "red": fighter("red"),
        }

    # ── Timer ────────────────────────────────────────────────────────
    async def _timer_start(self) -> None:
        lv = self.live
        left = self._remaining()
        if left is not None and left <= 0:
            raise HTTPException(status_code=400, detail="The clock is at 0:00. Set the time first.")
        lv["timerRunning"] = True
        lv["timerRemainingSeconds"] = left
        lv["timerStartedAt"] = datetime.now(timezone.utc).isoformat()
        self._paused_at = None
        self._end_due = None

    def _timer_stop(self, remaining: Optional[float] = None) -> None:
        lv = self.live
        lv["timerRemainingSeconds"] = self._remaining() if remaining is None else remaining
        lv["timerRunning"] = False
        lv["timerStartedAt"] = None
        self._paused_at = time.time()

    # ── Scoring ──────────────────────────────────────────────────────
    def _add_event(self, corner: str, kind: str, source: str, value: Optional[int] = None,
                   judges: Optional[list] = None, round_no: Optional[int] = None) -> dict:
        e = {"corner": corner, "kind": kind, "round": round_no or int(self.live["round"]),
             "count": 1, "source": source, "at": _now_ms(),
             "clock": _clk(self._remaining())}
        if value is not None:
            e["value"] = value
        if judges:
            e["judges"] = judges
        eid = ks.event_id(e["at"])
        self.live.setdefault("events", {})[eid] = e
        return dict(e, id=eid)

    def _remove_last(self, corner: str, kind: str, value: Optional[int] = None) -> bool:
        evs = _normalize_map(self.live.get("events"))
        rnd = int(self.live["round"])
        for eid in sorted(evs, reverse=True):
            e = evs[eid]
            if (e.get("corner") == corner and e.get("kind") == kind and int(e.get("round") or 0) == rnd
                    and (value is None or int(e.get("value") or 1) == value)):
                del evs[eid]
                self.live["events"] = evs
                return True
        return False

    async def _after_score_change(self) -> None:
        """Point gap / gam-jeom limit end the round at once."""
        if self.live.get("stage") != ROUND:
            return
        stats = ks.round_stats(self._events(), int(self.live["round"]))
        early = ks.round_status(stats, self._rules())
        if early:
            self._timer_stop()
            await self._end_round(early)

    async def _end_round(self, result: Optional[dict] = None) -> None:
        """Records the current round's result (decided at time if None)
        and moves on: next round / break, decision, or the end."""
        lv = self.live
        rnd = int(lv["round"])
        if result is None:
            result = ks.decide_round_at_time(ks.round_stats(self._events(), rnd), self._rules())
        self._end_due = None
        if lv.get("timerRunning"):
            self._timer_stop()
        if result.get("winner") is None:
            lv["stage"] = DECISION
            lv["pendingDecision"] = {"round": rnd, "reason": result.get("reason")}
            return
        lv.setdefault("roundResults", {})[str(rnd)] = {**result, "decidedAt": _now_ms()}
        lv.pop("pendingDecision", None)
        await self._after_round_result()

    async def _after_round_result(self) -> None:
        lv = self.live
        rules = self._rules()
        rnd = int(lv["round"])
        summary = self._summary()
        winner = ks.match_winner(summary, rules, rnd)
        if winner:
            await self._finish(winner)
            return
        if rnd >= rules.rounds:
            # total-points system tied after the last round
            lv["stage"] = DECISION
            lv["pendingDecision"] = {"round": None, "reason": "tied after the last round: superiority"}
            return
        await self._start_break()

    async def _start_break(self) -> None:
        lv = self.live
        brk = int(lv.get("breakSeconds") or 0)
        if brk <= 0:
            self._next_round()
            return
        lv["stage"] = BREAK
        lv["timerRemainingSeconds"] = brk
        if self._settings().auto_break:
            await self._timer_start()
        await self._publish("START_BREAK")

    def _next_round(self) -> None:
        lv = self.live
        lv["round"] = int(lv["round"]) + 1
        lv["stage"] = READY
        lv["timerRunning"] = False
        lv["timerRemainingSeconds"] = lv.get("roundSeconds")
        lv["timerStartedAt"] = None
        self._new_arbiter()

    async def _finish(self, winner: dict) -> None:
        lv = self.live
        if lv.get("timerRunning"):
            self._timer_stop()
        lv["stage"] = FINISHED
        lv["win"] = {**winner, "decidedAt": _now_ms()}
        lv.pop("pendingDecision", None)
        await self._save()
        if self._sent_result != lv["matchId"]:
            self._sent_result = lv["matchId"]
            data = self._tk_payload()
            await self._publish("WIN", copy.deepcopy(data))
            self.logger.info(f"[{self.name}] WIN {winner['winner']} {winner.get('type')} "
                             f"{winner.get('score')} — match {lv['number']}")
        # the queue shows it
        m = self.matches[self._index_of(lv["matchId"])] if self._index_of(lv["matchId"]) is not None else None
        if m is not None:
            m["win"], m["status"] = winner["winner"], "completed"

    # ── Judge presses ────────────────────────────────────────────────
    def _press_ok_now(self) -> Optional[str]:
        """None when presses count right now, else why not."""
        lv = self.live
        if not lv or lv.get("stage") != ROUND:
            return "no round under way"
        if lv.get("timerRunning"):
            return None
        window = (self._settings().agreement_window_ms / 1000.0) + 0.7
        if self._paused_at and time.time() - self._paused_at <= window:
            return None             # pressed just before the clock stopped
        return "clock stopped"

    def _remember(self, decision: "ks.Decision", why: Optional[str] = None) -> None:
        recent = list(self.live.get("recent") or [])
        recent.append({"corner": decision.corner, "tech": decision.tech, "judges": decision.judges,
                       "ok": decision.ok, "at": _now_ms(), "round": int(self.live["round"]),
                       **({"why": why} if why else {})})
        self.live["recent"] = recent[-RECENT_DECISIONS:]

    async def _process_presses(self, raw) -> tuple[bool, list]:
        """Applies presses already read from kyorugi/presses (read outside
        the lock by _tick). Returns (changed, keys to delete)."""
        lv = self.live
        presses = []
        raw = _normalize_map(raw)
        done = [k for k in raw if k not in self._seen_presses]
        for key, p in raw.items():
            if key in self._seen_presses or not isinstance(p, dict):
                continue
            self._seen_presses.add(key)
            if p.get("token") != lv.get("token"):
                continue
            try:
                press = ks.Press(key, int(p["judge"]), str(p["corner"]), str(p["tech"]),
                                 int(p.get("t") or p.get("at") or _now_ms()))
            except (KeyError, TypeError, ValueError):
                continue
            if press.corner not in ks.CORNERS or press.tech not in ks.JUDGE_TECHNIQUES:
                continue
            if not 1 <= press.judge <= int(lv.get("judgeCount") or self._settings().judge_count):
                continue
            presses.append(press)
        changed = False
        now = time.monotonic()
        for press in sorted(presses, key=lambda x: x.t):
            act = self._judge_activity.setdefault(press.judge, {"at": 0, "count": 0})
            act["at"], act["count"] = time.time(), act["count"] + 1
            why = self._press_ok_now()
            if why:
                self._remember(ks.Decision(press.corner, press.tech, [press.judge], press.t, False), why)
                changed = True
                continue
            decision = self._arbiter.feed(press, now)
            if decision:
                self._add_event(decision.corner, decision.tech, "judges", judges=decision.judges)
                self._remember(decision)
                await self._publish(f"{decision.corner.upper()}_SCORE",
                                    {"p_type": ks.TKSTRIKE_P_TYPE[decision.tech]})
                await self._after_score_change()
                changed = True
        for decision in self._arbiter.expire(now):
            self._remember(decision, "not confirmed")
            changed = True
        return changed, done

    # ── The loop: presses, clock ─────────────────────────────────────
    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(TICK_SECONDS)
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.info(f"[{self.name}] loop error (non-fatal): {exc}")

    async def _refresh_registry(self) -> None:
        """The judges registry for the panel's judge chips, re-read every
        couple of seconds here instead of on every /state request."""
        if not self.tournament_id or time.monotonic() - self._registry_read_at < REGISTRY_SECONDS:
            return
        self._registry_read_at = time.monotonic()
        try:
            self._registry_cache = _normalize_map(
                await self.db.fetch_judges_registry(self.tournament_id, self.court_id))
        except Exception as exc:
            self.logger.info(f"[{self.name}] judges registry read failed: {exc}")

    async def _tick(self) -> None:
        await self._refresh_registry()
        if not self.live:
            return
        # Network reads happen OUTSIDE the lock: an operator's click must
        # never wait for a round-trip to Firebase.
        try:
            raw = await self._rtdb(lambda: self._ref("kyorugi/presses").get())
        except Exception as exc:
            self.logger.info(f"[{self.name}] presses read failed: {exc}")
            raw = None
        done: list = []
        async with self._lock:
            lv = self.live
            if not lv:
                return
            changed = False
            # Presses are read in every stage: outside a round they are
            # shown as not counted (and never kept for later).
            if raw is not None:
                changed, done = await self._process_presses(raw)
            if lv.get("stage") == ROUND:
                if lv.get("timerRunning") and lv.get("timerRunning") and self._remaining(True) <= 0:
                    # Time: the clock stops at 0:00; presses made just before
                    # the bell still count, so the round is decided a moment later.
                    self._timer_stop(0)
                    self._end_due = time.time() + self._settings().agreement_window_ms / 1000.0 + 0.8
                    changed = True
                if self._end_due and time.time() >= self._end_due and lv.get("stage") == ROUND:
                    await self._end_round()
                    changed = True
            elif lv.get("stage") == BREAK and lv.get("timerRunning") and self._remaining(True) <= 0:
                self._next_round()
                changed = True
            if lv.get("timerRunning"):
                clk = _clk(self._remaining())
                if clk != self._last_clk:
                    self._last_clk = clk
                    await self._publish("clock_update", {"clk": clk})
            if changed:
                await self._save()
        if done:
            # Read once is enough: keeps kyorugi/presses (read 5× a second) small.
            try:
                await self._rtdb(lambda: self._ref("kyorugi/presses").update({k: None for k in done}))
            except Exception as exc:
                self.logger.info(f"[{self.name}] couldn't clear read presses: {exc}")

    # ── Operator actions ─────────────────────────────────────────────
    def _need_live(self) -> dict:
        if not self.live:
            raise HTTPException(status_code=400, detail="No match is live. Click Start match first.")
        return self.live

    def _need_open(self) -> dict:
        lv = self._need_live()
        if lv.get("stage") == FINISHED:
            raise HTTPException(status_code=400, detail="The match is finished. Reopen it to change it.")
        return lv

    async def activate(self) -> None:
        m = self.current_match
        if m is None:
            raise HTTPException(status_code=400, detail="No match selected.")
        if m.get("red") is None:
            raise HTTPException(status_code=400, detail="This match has no red corner.")
        self.live = self._new_live(m)
        self._seen_presses = set()
        self._sent_result = None
        self._end_due = None
        self._new_arbiter()
        await self._rtdb(lambda: self._ref("kyorugi/presses").delete())
        await self._save()
        await self._publish("NEW_FIGHT", self._tk_payload())

    async def timer_start(self) -> None:
        lv = self._need_open()
        stage = lv.get("stage")
        if stage == DECISION:
            raise HTTPException(status_code=400, detail="The round needs a decision first.")
        if stage == READY:
            lv["stage"] = ROUND
            first = not lv.get("fightStartedAt")
            if first:
                lv["fightStartedAt"] = datetime.now(timezone.utc).isoformat()
            await self._timer_start()
            await self._save()
            if first:
                await self._publish("START_FIGHT")
            await self._publish("START_ROUND")
            return
        if lv.get("timerRunning"):
            return
        await self._timer_start()
        await self._save()

    async def timer_toggle(self) -> None:
        """Start / stop decided here, on the current state: two quick clicks
        always mean start then stop."""
        if self._need_open().get("timerRunning"):
            await self.timer_pause()
        else:
            await self.timer_start()

    async def timer_pause(self) -> None:
        lv = self._need_open()
        if lv.get("timerRunning"):
            self._timer_stop()
            await self._save()

    async def timer_set(self, seconds: float) -> None:
        lv = self._need_open()
        running = lv.get("timerRunning")
        lv["timerRemainingSeconds"] = seconds
        if running:
            lv["timerStartedAt"] = datetime.now(timezone.utc).isoformat()
        self._end_due = None
        await self._save()

    async def technique(self, p: TechniquePayload) -> None:
        lv = self._need_open()
        if lv.get("stage") not in (ROUND, DECISION, READY):
            raise HTTPException(status_code=400, detail="Points can only be given during a round.")
        if p.delta > 0:
            self._add_event(p.corner, p.technique, "operator")
            await self._publish(f"{p.corner.upper()}_SCORE", {"p_type": ks.TKSTRIKE_P_TYPE[p.technique]})
        elif not self._remove_last(p.corner, p.technique):
            label = ks.TECHNIQUE_LABELS.get(p.technique, p.technique)
            raise HTTPException(status_code=400, detail=f"No {label} for {p.corner} to remove in this round.")
        await self._after_score_change()
        await self._save()

    async def gamjeom(self, p: GamjeomPayload) -> None:
        lv = self._need_open()
        if lv.get("stage") not in (ROUND, DECISION, READY):
            raise HTTPException(status_code=400, detail="Gam-jeoms can only be given during a round.")
        if p.delta > 0:
            self._add_event(p.corner, "gamjeom", "operator", value=p.points)
        elif not self._remove_last(p.corner, "gamjeom", p.points):
            kind = "passive (2-point) gam-jeom" if p.points == 2 else "gam-jeom"
            raise HTTPException(status_code=400, detail=f"No {kind} to remove for {p.corner} in this round.")
        await self._after_score_change()
        await self._save()

    async def adjust(self, p: AdjustPayload) -> None:
        self._need_open()
        self._add_event(p.corner, "adjust", "operator", value=p.value)
        await self._after_score_change()
        await self._save()

    async def delete_event(self, eid: str) -> None:
        lv = self._need_open()
        evs = _normalize_map(lv.get("events"))
        if eid not in evs:
            raise HTTPException(status_code=404, detail="No such scoring event.")
        del evs[eid]
        lv["events"] = evs
        await self._save()

    async def end_round(self) -> None:
        lv = self._need_open()
        if lv.get("stage") != ROUND:
            raise HTTPException(status_code=400, detail="No round under way.")
        await self._end_round()
        await self._save()

    async def round_winner(self, p: WinnerPayload) -> None:
        """Superiority (or an operator's decision) for the pending round."""
        lv = self._need_open()
        if lv.get("stage") not in (DECISION, ROUND):
            raise HTTPException(status_code=400, detail="No round waiting for a decision.")
        pending = lv.get("pendingDecision") or {}
        if lv.get("stage") == DECISION and pending.get("round") is None:
            await self._finish({"winner": p.corner, "type": p.type, "score": self._score_text()})
            return
        if lv.get("timerRunning"):
            self._timer_stop()
        await self._end_round({"winner": p.corner, "type": p.type, "reason": "operator decision"})
        await self._save()

    async def set_round_result(self, p: RoundResultPayload) -> None:
        """Change a recorded round result (corrections)."""
        lv = self._need_open()
        results = _normalize_map(lv.get("roundResults"))
        if p.corner is None:
            results.pop(str(p.round), None)
        else:
            results[str(p.round)] = {"winner": p.corner, "type": p.type, "reason": "corrected",
                                     "decidedAt": _now_ms()}
        lv["roundResults"] = results
        winner = ks.match_winner(self._summary(), self._rules(), int(lv["round"]))
        if winner:
            await self._finish(winner)
            return
        await self._save()

    def _score_text(self) -> str:
        sm = self._summary()
        if self._rules().best_of_three:
            return f"{sm['roundsWon']['blue']}-{sm['roundsWon']['red']}"
        return f"{sm['total']['blue']}-{sm['total']['red']}"

    async def match_winner(self, p: WinnerPayload) -> None:
        self._need_open()
        await self._finish({"winner": p.corner, "type": p.type, "score": self._score_text()})

    async def reopen(self) -> None:
        """Takes a finished match back (wrong decision). The result already
        sent stays in Firestore until the match is finished again."""
        lv = self._need_live()
        if lv.get("stage") != FINISHED:
            raise HTTPException(status_code=400, detail="The match isn't finished.")
        lv["win"] = None
        lv["stage"] = ROUND
        self._sent_result = None
        await self._save()

    async def next_round(self) -> None:
        lv = self._need_open()
        if lv.get("stage") != BREAK:
            raise HTTPException(status_code=400, detail="Not in a break.")
        self._next_round()
        await self._save()

    async def save_settings(self, values: dict) -> None:
        try:
            valid = TrueKyorugiSettings.model_validate({**self._settings().model_dump(), **values})
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        data = valid.model_dump()
        try:
            await self._rtdb(lambda: self._ref("kyorugi_settings").set(data))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Settings not saved: {exc}")
        self._settings_override = data
        self._settings_loaded = True
        await self._safe_reconcile_judges()
        if self.live and self.live.get("stage") == FINISHED \
                and self.live.get("judgeLayout") != data["judge_layout"]:
            self.live["judgeLayout"] = data["judge_layout"]     # tablets between matches
            await self._save()
        if self.live and self.live.get("stage") != FINISHED:
            self.live["judgeCount"] = data["judge_count"]
            self.live["judgesRequired"] = ks.required_judges(data["judge_count"], data["judges_required"])
            self.live["windowMs"] = data["agreement_window_ms"]
            self.live["judgeLayout"] = data["judge_layout"]
            self.live["roundCount"] = data["rounds"]
            self._new_arbiter()
            await self._save()

    # ── State for the pages ──────────────────────────────────────────
    async def state(self) -> dict:
        """No network I/O: answered from memory, so polls and the reply to
        every click are instant."""
        if not self._registry_read_at:
            await self._refresh_registry()
        registry = self._registry_cache
        sel = self.current_match
        s = self._settings()
        now = time.time()
        judges = sorted(int(k) for k in registry if str(k).isdigit())
        bounds = self._category_bounds(self.active_index) if sel else (0, 0)
        return {
            "tournamentId": self.tournament_id, "courtId": self.court_id,
            "tournamentTitle": getattr(self.tournament, "title", None),
            "index": self.active_index, "total": len(self.matches),
            "selected": None if sel is None else {
                "id": sel.get("id"), "number": format_number(sel.get("displayNumber")),
                "category": category_label(sel), "phase": round_phase_label(sel.get("roundPhase")),
                "blue": self._corner(sel.get("blue")), "red": self._corner(sel.get("red")),
                "roundSeconds": _seconds(sel.get("roundTime"), s.round_seconds),
                "status": sel.get("status"),
            },
            "selectedIsLive": bool(self.live and sel and sel.get("id") == self.live.get("matchId")),
            "categoryNav": {"hasPrevious": bounds[0] > 0, "hasNext": bounds[1] + 1 < len(self.matches)},
            "queue": self._queue(),
            "live": self.live,
            "remaining": self._remaining(),
            "clock": _clk(self._remaining()) if self.live else None,
            "summary": self._summary(),
            "events": self._events() if self.live else [],
            "judges": [{"number": n, "lastPressAgo": (now - self._judge_activity[n]["at"])
                        if n in self._judge_activity else None,
                        "presses": self._judge_activity.get(n, {}).get("count", 0)} for n in judges],
            "settings": s.model_dump(),
            "settingsLoaded": self._settings_loaded,
            "values": self._rules().values,
            "decisions": ks.DECISIONS,
            "labels": {"stage": STAGE_LABELS, "technique": ks.TECHNIQUE_LABELS},
        }

    # ── Router ───────────────────────────────────────────────────────
    def get_router(self) -> APIRouter:
        router = APIRouter(prefix="/api/true-kyorugi", tags=["True Kyorugi"])

        @router.get("/panel")
        async def panel():
            return FileResponse(str(PANEL_HTML_PATH), headers={"Cache-Control": "no-store"})

        @router.get("/screen")
        async def screen():
            return FileResponse(str(SCREEN_HTML_PATH), headers={"Cache-Control": "no-store"})

        @router.get("/layout/{name}.png")
        async def layout_picture(name: str):
            """Screenshots of the judges' tablet layouts (Settings)."""
            if name not in ("punch_trunk", "punch_trunk_head"):
                raise HTTPException(status_code=404)
            return FileResponse(str(PANEL_HTML_PATH.parent / f"layout_{name}.png"))

        @router.get("/state")
        async def get_state():
            return await self.state()

        def select(index: int):
            if not 0 <= index < len(self.matches):
                raise HTTPException(status_code=400, detail="No such match on this court.")
            self.active_index = index

        @router.post("/select/{index}")
        async def select_index(index: int):
            select(index)
            return {"ok": True, "state": await self.state()}

        @router.post("/next-match")
        async def next_match():
            select(self.active_index + 1)
            return {"ok": True, "state": await self.state()}

        @router.post("/previous-match")
        async def previous_match():
            select(self.active_index - 1)
            return {"ok": True, "state": await self.state()}

        @router.post("/next-category")
        async def next_category():
            if not self.matches:
                raise HTTPException(status_code=400, detail="No matches.")
            select(self._category_bounds(self.active_index)[1] + 1)
            return {"ok": True, "state": await self.state()}

        @router.post("/previous-category")
        async def previous_category():
            if not self.matches:
                raise HTTPException(status_code=400, detail="No matches.")
            start = self._category_bounds(self.active_index)[0]
            select(self._category_bounds(start - 1)[0] if start > 0 else -1)
            return {"ok": True, "state": await self.state()}

        @router.post("/reload")
        async def reload():
            await self._reload_matches()
            return {"ok": True, "total": len(self.matches)}

        def action(fn):
            # Answers with the new state, so the panel shows the click's
            # effect without another request.
            async def run(*args):
                async with self._lock:
                    await fn(*args)
                return {"ok": True, "state": await self.state()}
            return run

        @router.post("/activate")
        async def activate():
            return await action(self.activate)()

        @router.post("/timer/start")
        async def timer_start():
            return await action(self.timer_start)()

        @router.post("/timer/toggle")
        async def timer_toggle():
            return await action(self.timer_toggle)()

        @router.post("/timer/pause")
        async def timer_pause():
            return await action(self.timer_pause)()

        @router.post("/timer/set")
        async def timer_set(p: TimerSetPayload):
            return await action(self.timer_set)(p.seconds)

        @router.post("/technique")
        async def technique(p: TechniquePayload):
            return await action(self.technique)(p)

        @router.post("/gamjeom")
        async def gamjeom(p: GamjeomPayload):
            return await action(self.gamjeom)(p)

        @router.post("/adjust")
        async def adjust(p: AdjustPayload):
            return await action(self.adjust)(p)

        @router.post("/event/delete")
        async def event_delete(p: EventDeletePayload):
            return await action(self.delete_event)(p.id)

        @router.post("/round/end")
        async def round_end():
            return await action(self.end_round)()

        @router.post("/round/winner")
        async def round_winner(p: WinnerPayload):
            return await action(self.round_winner)(p)

        @router.post("/round/result")
        async def round_result(p: RoundResultPayload):
            return await action(self.set_round_result)(p)

        @router.post("/round/next")
        async def round_next():
            return await action(self.next_round)()

        @router.post("/match/winner")
        async def match_winner(p: WinnerPayload):
            return await action(self.match_winner)(p)

        @router.post("/match/reopen")
        async def match_reopen():
            return await action(self.reopen)()

        @router.post("/settings")
        async def settings(values: dict):
            async with self._lock:
                await self.save_settings(values)
            return {"ok": True, "settings": self._settings().model_dump()}

        return router

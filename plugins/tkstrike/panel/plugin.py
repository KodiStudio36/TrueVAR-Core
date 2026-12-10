"""TkStrike Panel: the operator's page for a kyorugi court scored by TkStrike.

TkStrike (Gen2 or Gen3, the Daedo scoring software) runs on the same
computer. Two other plugins of the stack talk to it:

    TkStrike Server     (server/gen2|gen3) the OVR JSON:API at the root of
                        this app (GET /matches, ...): TkStrike loads the
                        court's next fights from it. Fights come live from
                        Firestore.
    TkStrike Listener   (listener/universal: Gen2, Gen3, FOP) the UDP port TkStrike writes its
                        scoreboard to. Every packet is parsed into
                        scoreboard.* events; Firebase Sync pushes them to the
                        Realtime Database (match_data) and archives the
                        result in Firestore on WIN — exactly as on a TrueVAR
                        case.

This plugin only SHOWS that: the court's fights on the left, on the right
the server address and the listener's UDP port to enter in TkStrike (with
copy buttons), and what TkStrike writes to the listener (raw packets and
the parsed events, from the log hub). It writes nothing to Firebase itself.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from core.log_hub import log_hub
from plugins.base_plugin import BasePlugin, Namespace, PluginState
from plugins.kyorugi.true_kyorugi.plugin import (
    category_label, corner_country, format_number, round_phase_label,
)

PANEL_HTML_PATH = Path(__file__).resolve().parent / "static" / "panel.html"
LOG_SOURCES = ("udp", "scoreboard")
RELOAD_AFTER_WIN_SECONDS = 4.0   # Firebase Sync has archived the result by then


class TkStrikePanelSettings(BaseModel):
    pass


class ListenerPortPayload(BaseModel):
    port: int = Field(ge=1024, le=65535)


class TkStrikePanelPlugin(BasePlugin):
    name_ = "TkStrike Panel"
    namespace: str = Namespace.TKSTRIKE

    def __init__(self, core_context: dict, logger):
        super().__init__(core_context, logger)
        self.tournament = None
        self.tournament_id: Optional[str] = None
        self.court_id = None
        self.sport_id: Optional[str] = None
        self.discipline_id: Optional[str] = None
        self.matches: list[dict] = []
        self.schedule_error: Optional[str] = None
        self.live: Optional[dict] = None          # last scoreboard.stable_update
        self.clock: Optional[str] = None
        self.last_event: Optional[dict] = None    # {"name", "at"}
        self.last_packet_at: Optional[float] = None
        self._subscriptions: list = []
        self._reload_task: Optional[asyncio.Task] = None

    # ── BasePlugin ───────────────────────────────────────────────────
    @property
    def name(self) -> str:
        return self.name_

    @property
    def requires_internet(self) -> bool:
        return True

    @property
    def settings_schema(self):
        return TkStrikePanelSettings

    @property
    def db(self):
        return self.core_context["db"]

    async def start(self) -> None:
        self.set_status(PluginState.STARTING)
        t = self.core_context.get("tournament")
        if t is None or not self.core_context.get("court_id"):
            self.set_status(PluginState.WAITING, "No tournament/court bound yet.")
            return
        self.tournament, self.tournament_id = t, t.id
        # Match docs store courtId as a string ("1"); the core passes a number.
        self.court_id = str(self.core_context.get("court_id"))
        self.sport_id, self.discipline_id = t.sport, t.discipline
        await self._reload_matches()
        bus = self.core_context.get("event_bus")
        if bus:
            self._subscriptions = [
                ("scoreboard.stable_update", self._on_stable),
                ("scoreboard.clock_update", self._on_clock),
                ("scoreboard.NEW_FIGHT", self._on_event("NEW_FIGHT")),
                ("scoreboard.START_FIGHT", self._on_event("START_FIGHT")),
                ("scoreboard.WIN", self._on_win),
            ]
            bus.subscribe_many(self._subscriptions)
        self.set_status(PluginState.ACTIVE)

    async def stop(self) -> None:
        bus = self.core_context.get("event_bus")
        if bus and self._subscriptions:
            bus.unsubscribe_many(self._subscriptions)
        self._subscriptions = []
        if self._reload_task:
            self._reload_task.cancel()
            self._reload_task = None
        self.set_status(PluginState.STOPPED)

    async def on_settings_changed(self, new_settings) -> None:
        pass

    # ── Scoreboard events (published by the listener) ────────────────
    async def _on_stable(self, data: dict) -> None:
        if isinstance(data, dict):
            self.live = data
            self.clock = data.get("clk") or self.clock

    async def _on_clock(self, data: dict) -> None:
        if isinstance(data, dict) and data.get("clk"):
            self.clock = data["clk"]

    def _on_event(self, name: str):
        async def handler(data=None):
            self.last_event = {"name": name, "at": time.time()}
        return handler

    async def _on_win(self, data=None) -> None:
        self.last_event = {"name": "WIN", "at": time.time()}
        # The fight's result is in Firestore a moment later: show it.
        if self._reload_task:
            self._reload_task.cancel()
        self._reload_task = asyncio.create_task(self._reload_later())

    async def _reload_later(self) -> None:
        await asyncio.sleep(RELOAD_AFTER_WIN_SECONDS)
        await self._reload_matches()

    # ── Schedule ─────────────────────────────────────────────────────
    async def _reload_matches(self) -> None:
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
            self.schedule_error = None
        except Exception as exc:
            self.schedule_error = str(exc)
            self.logger.warning(f"[{self.name}] couldn't load the schedule: {exc}")

    def _is_live(self, m: dict) -> bool:
        """The fight TkStrike has loaded: its match_id is the fight number
        (the archive's doc id is {tournamentId}_{match_id})."""
        mid = (self.live or {}).get("match_id")
        if mid in (None, "", 0, "0"):
            return False
        return m.get("id") == f"{self.tournament_id}_{mid}" or format_number(m.get("displayNumber")) == str(mid)

    @staticmethod
    def _corner_name(corner: Optional[dict]) -> str:
        if not corner:
            return "—"
        if corner.get("name"):
            return corner["name"]
        return "Winner of previous match" if (corner.get("source") or {}).get("matchId") else "To be decided"

    def _fights(self) -> list[dict]:
        out = []
        for m in self.matches:
            out.append({
                "id": m.get("id"),
                "number": format_number(m.get("displayNumber")),
                "category": category_label(m),
                "phase": round_phase_label(m.get("roundPhase")),
                "blue": self._corner_name(m.get("blue")),
                "red": self._corner_name(m.get("red")),
                "blueCountry": corner_country(m.get("blue")),
                "redCountry": corner_country(m.get("red")),
                "status": m.get("status"),
                "winner": m.get("win") or m.get("winner") or None,
                "score": m.get("win_score") or m.get("winScore") or None,
                "isLive": self._is_live(m),
            })
        return out

    # ── Server / listener info ───────────────────────────────────────
    def _listener_info(self) -> dict:
        plugin = self.core_context.get("tkstrike_listener_plugin")
        if plugin is None:
            return {"name": None, "running": False}
        try:
            s = self.core_context["settings_manager"].get_settings(plugin.name)
            host, port = s.bind_host, s.bind_port
        except Exception:
            host, port = None, None
        inner = getattr(plugin, "listener", None)
        return {"name": plugin.name, "host": host, "port": port,
                "running": bool(inner is not None and getattr(inner, "transport", None) is not None)}

    @staticmethod
    def _server_port(request: Optional[Request]) -> Optional[int]:
        """The port this app (and so the TkStrike server) listens on."""
        if request is None:
            return None
        server = request.scope.get("server") or (None, None)
        return request.url.port or server[1]

    def state(self, request: Optional[Request] = None) -> dict:
        lv = self.live or {}
        return {
            "tournamentId": self.tournament_id,
            "tournamentTitle": getattr(self.tournament, "title", None),
            "courtId": self.court_id,
            "fights": self._fights(),
            "scheduleError": self.schedule_error,
            "live": lv or None,
            "clock": self.clock,
            "lastEvent": self.last_event,
            "listener": self._listener_info(),
            # TkStrike runs on this computer: it reaches the server on localhost.
            "serverPort": self._server_port(request),
        }

    # ── Router ───────────────────────────────────────────────────────
    def get_router(self) -> APIRouter:
        router = APIRouter(prefix="/api/tkstrike-panel", tags=["TkStrike Panel"])

        @router.get("/panel")
        async def panel():
            return FileResponse(str(PANEL_HTML_PATH), headers={"Cache-Control": "no-store"})

        @router.get("/state")
        async def get_state(request: Request):
            return self.state(request)

        @router.get("/log")
        async def get_log(since: int = 0, limit: int = 400):
            """What TkStrike wrote to the listener: raw packets ("udp") and
            the events parsed from them ("scoreboard")."""
            lines = [e for e in log_hub.since(since, limit=2000) if e["source"] in LOG_SOURCES]
            return {"lines": lines[-limit:], "seq": log_hub.last_seq}

        @router.post("/reload")
        async def reload(request: Request):
            await self._reload_matches()
            return {"ok": True, "total": len(self.matches), "state": self.state(request)}

        @router.post("/listener/port")
        async def listener_port(p: ListenerPortPayload, request: Request):
            plugin = self.core_context.get("tkstrike_listener_plugin")
            if plugin is None:
                raise HTTPException(status_code=409, detail="The TkStrike listener is not running.")
            sm = self.core_context["settings_manager"]
            values = sm.get_settings(plugin.name).model_dump()
            values["bind_port"] = p.port
            await sm.update_settings(plugin.name, values)     # the listener rebinds
            info = self._listener_info()
            if not info["running"]:
                raise HTTPException(status_code=409, detail=f"UDP port {p.port} could not be opened "
                                                            "(is another program using it?).")
            return {"ok": True, "state": self.state(request)}

        return router

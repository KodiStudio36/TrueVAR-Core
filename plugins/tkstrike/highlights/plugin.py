"""
Highlights — automatic replays of the best moments for the livestream.

Fully automatic:
  • kicks and live punches are cut from the OBS replay buffer; body kicks
    and the referee's round decision are cut as fillers so a reel reaches
    min_reel_s (see engine.py; slow-motion versions rendered in the
    background when enabled);
  • a point taken away removes its clip; a new fight deletes the clips of the
    previous ones; the working folder is emptied at every start;
  • in each break, after the round results hide, this round's clips play
    until `return_before_break_end_s` before the break ends → stinger back to
    the fight;
  • after the winner and the stats, every clip of the fight plays, best first,
    until the reel ends or the next fight is loaded (→ stinger back).
The playback itself is driven by the livestream automation (its killable
flows), which finds this plugin as core_context["highlights"].

Must load BEFORE the livestream extension: it asks the OBS adapter to enable
the replay buffer in the OBS profile, which OBS reads only at startup.
"""
from fastapi import APIRouter

from plugins.base_plugin import BasePlugin, Namespace, PluginState
from plugins.tkstrike.highlights.engine import HighlightsEngine
from plugins.tkstrike.highlights.settings import HighlightsSettings


class HighlightsPlugin(BasePlugin):
    def __init__(self, core_context: dict, logger):
        super().__init__(core_context, logger)
        self.engine: HighlightsEngine | None = None
        self._subscriptions: list[tuple] = []

    @property
    def name(self) -> str: return "Highlights"

    @property
    def requires_internet(self) -> bool: return False

    @property
    def settings_schema(self): return HighlightsSettings

    dependencies = ["LivestreamCorePlugin"]
    namespace: str = Namespace.TKSTRIKE

    def _settings(self) -> HighlightsSettings:
        return self.core_context["settings_manager"].get_settings(self.name)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        s = self._settings()
        obs = self.core_context.get("obs_adapter")
        if obs is None:
            self.set_status(PluginState.ERROR, "Livestream Core is not running (no OBS)")
            return
        if hasattr(obs, "profile_requirements"):
            obs.profile_requirements.update(replay_buffer=True, replay_buffer_seconds=s.replay_buffer_s)
        self.engine = HighlightsEngine(obs, self.core_context.get("overlay_broadcaster"), s, self.logger)
        self.engine.start()
        e = self.engine
        self._subscriptions = [
            ("scoreboard.stable_update",   e.on_stable),
            ("scoreboard.clock_update",    e.on_clock),
            ("scoreboard.NEW_FIGHT",       e.on_new_fight),
            ("scoreboard.START_ROUND",     e.on_start_round),
            ("scoreboard.START_BREAK",     e.on_start_break),
            ("scoreboard.WIN",             e.on_win),
            ("scoreboard.BLUE_SCORE",      lambda d: e.on_score("blue", d)),
            ("scoreboard.RED_SCORE",       lambda d: e.on_score("red", d)),
            ("scoreboard.SCORE_CORRECTION", e.on_correction),
            ("scoreboard.PAUSE",           e.on_pause),
            ("scoreboard.RESUME",          e.on_resume),
            ("scoreboard.ROUND_END",       e.on_round_end),
            ("scoreboard.GAMJEOM",         e.on_gamjeom),
        ]
        bus = self.core_context.get("event_bus")
        if bus:
            bus.subscribe_many(self._subscriptions)
        self.core_context["highlights"] = e
        self.set_status(PluginState.ACTIVE if s.enabled else PluginState.WAITING,
                        None if s.enabled else "Disabled in settings")

    async def stop(self) -> None:
        bus = self.core_context.get("event_bus")
        if bus and self._subscriptions:
            bus.unsubscribe_many(self._subscriptions)
        self._subscriptions = []
        if self.core_context.get("highlights") is self.engine:
            self.core_context.pop("highlights", None)
        obs = self.core_context.get("obs_adapter")
        if obs is not None and hasattr(obs, "profile_requirements"):
            obs.profile_requirements["replay_buffer"] = False
        if self.engine:
            await self.engine.stop()
            self.engine = None
        self.set_status(PluginState.STOPPED)

    async def on_settings_changed(self, new_settings: HighlightsSettings) -> None:
        if not self.engine:
            return
        old = self.engine.s
        restart = any(getattr(old, k) != getattr(new_settings, k) for k in (
            "clips_dir", "obs_scene_highlights", "obs_player_source", "obs_overlay_source",
            "overlay_url", "obs_shared_sources", "replay_buffer_s"))
        if restart:
            self.logger.info("Highlights settings changed — restarting.")
            await self.stop()
            await self.start()
            return
        self.engine.apply_settings(new_settings)
        self.set_status(PluginState.ACTIVE if new_settings.enabled else PluginState.WAITING,
                        None if new_settings.enabled else "Disabled in settings")

    # ------------------------------------------------------------------ dashboard
    def get_dashboard_controls(self) -> list[dict]:
        s = self._settings()
        st = self.engine.status() if self.engine else {}
        return [
            {"id": "highlights", "label": "Highlights", "type": "toggle", "state": s.enabled,
             "endpoint": "/api/highlights/toggle", "error": st.get("error")},
            {"id": "highlights_slow_motion", "label": "Slow-motion highlights", "type": "toggle",
             "state": s.slow_motion, "endpoint": "/api/highlights/toggle-slow-motion",
             "disabled": not s.enabled},
        ]

    async def _toggle(self, key: str) -> dict:
        sm = self.core_context["settings_manager"]
        data = sm.get_settings(self.name).model_dump()
        data[key] = not data[key]
        await sm.update_settings(self.name, data)
        return {key: data[key]}

    def get_router(self) -> APIRouter:
        router = APIRouter(prefix="/api/highlights", tags=["Highlights"])

        @router.get("/status", summary="Clips of this fight, OBS / replay buffer state, what is on air")
        async def status():
            return self.engine.status() if self.engine else {"enabled": False}

        @router.get("/info", summary="What the highlights badge (highlights.html) shows now")
        async def info():
            return (self.engine.on_air if self.engine else None) or {"visible": False}

        @router.post("/toggle", summary="Highlights on / off")
        async def toggle():
            return await self._toggle("enabled")

        @router.post("/toggle-slow-motion", summary="Slow-motion highlights on / off")
        async def toggle_slow_motion():
            return await self._toggle("slow_motion")

        return router

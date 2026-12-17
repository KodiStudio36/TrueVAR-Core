import asyncio

from fastapi import APIRouter

from core.log_hub import log_hub
from plugins.base_plugin import BasePlugin, Namespace
from plugins.tkstrike.listener.universal.listener import ScoreboardListener
from plugins.tkstrike.listener.universal.settings import ScoreboardListenerSettings


def _event_summary(event_name: str, data) -> str:
    """One short line per scoreboard event for the dashboard log."""
    d = data if isinstance(data, dict) else {}
    if event_name == "NEW_FIGHT":
        return (f"NEW_FIGHT #{d.get('match_id')} {d.get('blue', {}).get('name', '?')} vs "
                f"{d.get('red', {}).get('name', '?')} ({d.get('category', '')}) [{d.get('source') or '?'}]")
    if event_name in ("BLUE_SCORE", "RED_SCORE"):
        extra = f" (turning bonus +{d.get('points')}, {d.get('delay_s')} s after the kick)" if d.get("bonus") else ""
        return f"{event_name} {d.get('tech')} type {d.get('p_type')}{extra}"
    if event_name == "SCORE_CORRECTION":
        return f"SCORE_CORRECTION {d.get('corner')} {d.get('delta'):+d} ({d.get('undo') or d.get('reason')})"
    if event_name == "GAMJEOM":
        return f"GAMJEOM {d.get('corner')} {d.get('delta'):+d} (now {d.get('count')})"
    if event_name == "WIN":
        return f"WIN {str(d.get('win', '')).upper()} {d.get('win_score', '')} {d.get('win_type', '')}".strip()
    if event_name in ("ROUND_END", "IVR", "IVR_DECISION", "IVR_CLOSED", "MEDICAL_START", "MEDICAL_END"):
        return f"{event_name} {', '.join(f'{k}={v}' for k, v in d.items())}"
    return event_name


class TkStrikeListenerUniversalPlugin(BasePlugin):
    """One UDP listener for TkStrike Gen2, TkStrike Gen3 and FOP.

    Publishes the same scoreboard.* events (and stable_update shape) as the
    Gen2 / Gen3 listeners, plus turning kicks detected from score changes and
    new events (SCORE_CORRECTION, PAUSE, RESUME, MEDICAL_*, ROUND_END, IVR_*,
    RESYNC, SCOREBOARD_*). Parser: plugins/tkstrike/listener/universal/parser.py.
    """

    def __init__(self, core_context: dict, logger):
        super().__init__(core_context, logger)
        self.listener: ScoreboardListener | None = None

    @property
    def name(self) -> str: return "TkStrike Universal Listener"   # no "/": it is the config file name

    @property
    def requires_internet(self) -> bool: return False

    @property
    def settings_schema(self): return ScoreboardListenerSettings

    namespace: str = Namespace.TKSTRIKE

    async def start(self) -> None:
        settings: ScoreboardListenerSettings = self.core_context["settings_manager"].get_settings(self.name)
        bus = self.core_context["event_bus"]
        # The TkStrike panel finds the listener here (port, running state).
        self.core_context["tkstrike_listener_plugin"] = self

        def on_stable(data: dict):
            asyncio.create_task(bus.publish("scoreboard.stable_update", data))

        def on_clock(clk: str):
            asyncio.create_task(bus.publish("scoreboard.clock_update", {"clk": clk}))

        def on_event(event_name: str, data: dict | None = None):
            data = {} if data is None else data
            log_hub.push("scoreboard", _event_summary(event_name, data), event=event_name)
            asyncio.create_task(bus.publish(f"scoreboard.{event_name}", data))

        def on_raw(line: str):
            try:                      # runs before parsing: must never raise
                log_hub.push("udp", line)
            except Exception:
                pass

        def on_error(message: str):
            log_hub.push("udp", message, level="error")

        def on_log(message: str, level: str = "info"):
            log_hub.push("scoreboard", message, level=level)

        self.listener = ScoreboardListener(
            logger=self.logger, on_stable=on_stable, on_clock=on_clock, on_event=on_event,
            on_log=on_log, settle_s=settings.settle_ms / 1000, bonus_window_s=settings.bonus_window_s,
            start_fight_on_sensor_test=settings.start_fight_on_sensor_test)
        ok = await self.listener.connect_to_hardware(
            settings.bind_host, settings.bind_port, log_callback=on_raw, error_callback=on_error)
        if ok:
            log_hub.push("udp", f"Listening for TkStrike Gen2/Gen3 / FOP on UDP {settings.bind_host}:{settings.bind_port}")

    async def stop(self) -> None:
        if self.listener:
            await self.listener.disconnect()
            self.listener = None
            log_hub.push("udp", "Scoreboard listener stopped", level="warning")

    async def on_settings_changed(self, new_settings: ScoreboardListenerSettings) -> None:
        self.logger.info("Scoreboard listener settings changed — rebinding.")
        await self.stop()
        await self.start()

    def get_router(self) -> APIRouter:
        return APIRouter(prefix="/api/scoreboard-listener", tags=["Scoreboard Listener"])

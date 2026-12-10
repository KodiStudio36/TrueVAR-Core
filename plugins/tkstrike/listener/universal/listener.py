import asyncio
import time

from core.domain.ports.listener_port import BaseListener
from plugins.tkstrike.listener.universal.parser import ScoreboardParser

TICK_S = 0.05   # closes scoreboard bursts and detects pauses


class _UDPProtocol(asyncio.DatagramProtocol):
    def __init__(self, parser: ScoreboardParser, logger, log_callback, error_callback=None):
        self.parser = parser
        self.logger = logger
        self.log_callback = log_callback
        self.error_callback = error_callback

    def datagram_received(self, data, addr):
        message = ""
        try:
            message = data.decode("utf-8", errors="replace").strip()
            if message:
                self.log_callback(f"[{addr[0]}] {message}")
                self.parser.feed(message, time.monotonic())
        except Exception as e:
            self.logger.error("Error processing scoreboard packet", error=str(e))
            if self.error_callback:
                self.error_callback(f"Parser error on [{addr[0]}] {message!r}: {e}")

    def error_received(self, exc):
        self.logger.error("Scoreboard UDP socket error", error=str(exc))
        if self.error_callback:
            self.error_callback(f"UDP socket error: {exc}")

    def connection_lost(self, exc):
        if exc and self.error_callback:
            self.error_callback(f"UDP socket closed with error: {exc}")


class ScoreboardListener(BaseListener):
    """UDP listener for TkStrike Gen2 / Gen3 and FOP (same text protocol)."""

    def __init__(self, logger, on_stable, on_clock, on_event, *, on_log=None,
                 settle_s=0.08, bonus_window_s=20.0, start_fight_on_sensor_test=False):
        super().__init__(logger, on_stable, on_clock, on_event)
        self.parser = ScoreboardParser(
            on_stable, on_clock, on_event, on_log=on_log, settle_s=settle_s,
            bonus_window_s=bonus_window_s, start_fight_on_sensor_test=start_fight_on_sensor_test)
        self.transport = None
        self.protocol = None
        self._ticker: asyncio.Task | None = None

    async def connect_to_hardware(self, ip: str, port: int, log_callback=None, error_callback=None) -> bool:
        loop = asyncio.get_running_loop()
        default_logger = lambda msg: self.logger.info(f"[Scoreboard raw] {msg}")
        self.logger.info(f"Binding scoreboard UDP listener to {ip}:{port}...")
        try:
            self.transport, self.protocol = await loop.create_datagram_endpoint(
                lambda: _UDPProtocol(self.parser, self.logger, log_callback or default_logger, error_callback),
                local_addr=(ip, port))
        except Exception as e:
            self.logger.error(f"Could not bind UDP {ip}:{port}", error=str(e))
            if error_callback:
                error_callback(f"Could not bind UDP {ip}:{port}: {e}")
            return False
        self._ticker = asyncio.create_task(self._tick_loop(error_callback))
        self.logger.info(f"Scoreboard listener active on {ip}:{port}")
        return True

    async def _tick_loop(self, error_callback):
        while True:
            await asyncio.sleep(TICK_S)
            try:
                self.parser.tick(time.monotonic())
            except Exception as e:      # never let the ticker die
                self.logger.error("Scoreboard parser tick failed", error=str(e))
                if error_callback:
                    error_callback(f"Parser tick error: {e}")

    async def disconnect(self):
        if self._ticker:
            self._ticker.cancel()
            self._ticker = None
        if self.transport:
            self.transport.close()
            self.logger.warning("Scoreboard UDP listener closed.")
            self.transport = None

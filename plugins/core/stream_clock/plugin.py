"""
Stream Clock — "where in this court's YouTube video is this moment?"
─────────────────────────────────────────────────────────────────────
Every performance (a poomsae loaded, a kyorugi fight / round starting) is
marked with its position in the court's YouTube live video, so the app can
open the recording right there later.

YouTube has no API for a live stream's current position. The API server
(TrueVAR-API2.0, POST /api/youtube/stream-position) computes it. On its
own it only knows wall-clock time since the broadcast went live minus the
outages it notices (it checks every 15 s) — a short drop or an OBS
auto-reconnect it misses shifts every later position. This plugin tells it
exactly how much video OBS has actually sent:

  • OBS is polled locally every obs_poll_seconds (GetStreamStatus →
    outputActive / outputReconnecting / outputDuration). Each OBS streaming
    session (StartStream … StopStream) is kept as
        {id, start (epoch s), duration (s of video output), ended}
    outputDuration is frame-count based: seconds of video OBS sent, which
    is what ends up in the YouTube recording. No network, no quota.
  • Sync ping: every sync_interval_minutes, and right away when a session
    starts, stops or comes back from reconnecting, the sessions are POSTed
    to …/stream-sync. The server keeps them in youtube_sync/{broadcastId},
    so a core restart doesn't lose the earlier sessions of the day.
  • mark(): called the instant something starts. Captures the time and a
    snapshot of the sessions (duration interpolated to that exact moment)
    synchronously, then asks …/stream-position in the background. Callers
    await resolve(mark) when they save results; a request that failed is
    retried there with the original time and snapshot.

Without OBS (not streaming from this case, OBS not connected) marks still
work: the server falls back to wall clock minus outages.

core_context["stream_clock"] = this plugin (Poomsae Control Panel and
Firebase Sync use it). mark() returns None when disabled / no court bound.
"""

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import APIRouter

from plugins.base_plugin import BasePlugin, PluginState
from plugins.core.stream_clock.settings import StreamClockSettings

REQUEST_TIMEOUT_SECONDS = 8.0
MAX_SESSIONS = 50


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


@dataclass
class VideoMark:
    """One moment to find in the video. Created by StreamClockPlugin.mark()."""
    at: str                              # ISO UTC — when it happened
    sessions: list                       # OBS sessions as they were at that moment
    lead_seconds: Optional[float] = None
    result: Optional[dict] = None        # last /stream-position response
    error: Optional[str] = None
    task: Optional[asyncio.Task] = None

    @property
    def video(self) -> Optional[dict]:
        """{"id": YouTube video id, "t": seconds} once known."""
        r = self.result or {}
        if r.get("t") is None or not r.get("videoId"):
            return None
        return {"id": r["videoId"], "t": int(r["t"])}


class StreamClockPlugin(BasePlugin):

    def __init__(self, core_context: dict, logger):
        super().__init__(core_context, logger)
        self._settings: Optional[StreamClockSettings] = None
        self._tournament_id: Optional[str] = None
        self._court_id: Optional[str] = None

        self._sessions: list[dict] = []
        self._current: Optional[dict] = None
        self._reconnecting = False

        self._poll_task: Optional[asyncio.Task] = None
        self._sync_task: Optional[asyncio.Task] = None
        self._background: set[asyncio.Task] = set()

        self._obs_error: Optional[str] = None
        self._last_sync: Optional[dict] = None
        self._mark_count = 0

    # ------------------------------------------------------------------ identity

    @property
    def name(self) -> str:
        return "Stream Clock"

    @property
    def requires_internet(self) -> bool:
        return True

    @property
    def settings_schema(self):
        return StreamClockSettings

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self._settings = self.core_context["settings_manager"].get_settings(self.name)
        tournament = self.core_context.get("tournament")
        self._tournament_id = getattr(tournament, "id", None)
        self._court_id = self.core_context.get("court_id")
        self.core_context["stream_clock"] = self

        if not self._settings.enabled:
            self.set_status(PluginState.WAITING, "Disabled in settings — performances get no video position.")
            return
        if not self._tournament_id or not self._court_id:
            self.set_status(PluginState.WAITING, "No tournament / court bound.")
            return

        self._poll_task = asyncio.create_task(self._poll_loop())
        self._sync_task = asyncio.create_task(self._sync_loop())
        self.logger.info("Stream Clock started", tournament_id=self._tournament_id, court_id=self._court_id)

    async def stop(self) -> None:
        for task in (self._poll_task, self._sync_task):
            if task and not task.done():
                task.cancel()
        self._poll_task = self._sync_task = None

        # Report the last known duration of the running session — OBS is
        # usually being shut down right now too.
        if self._current is not None:
            self._current["ended"] = True
            self._current = None
            try:
                await asyncio.wait_for(self._sync("shutdown"), timeout=4)
            except Exception:
                pass

        if self.core_context.get("stream_clock") is self:
            self.core_context.pop("stream_clock", None)
        self.set_status(PluginState.STOPPED)

    async def on_settings_changed(self, new_settings: StreamClockSettings) -> None:
        await self.stop()
        self._settings = new_settings
        await self.start()

    def _enabled(self) -> bool:
        return bool(self._settings and self._settings.enabled and self._tournament_id and self._court_id)

    # ------------------------------------------------------------------ public API

    def mark(self, lead_seconds: Optional[float] = None) -> Optional[VideoMark]:
        """
        Marks NOW. Never blocks: time + session snapshot are captured here,
        the server is asked in the background. Keep the returned mark and
        `await resolve(mark)` when saving. None when the clock is off.
        lead_seconds overrides the server's default lead (how many seconds
        earlier than the moment the link should start).
        """
        if not self._enabled():
            return None
        now = time.time()
        mark = VideoMark(at=_iso(now), sessions=self._snapshot(now), lead_seconds=lead_seconds)
        mark.task = asyncio.create_task(self._ask(mark, retry=False))
        self._mark_count += 1
        return mark

    async def resolve(self, mark: Optional[VideoMark], timeout: float = 10.0) -> Optional[dict]:
        """{"id", "t"} for a mark — waits for its request, re-asks once
        (with the mark's original time) if that failed. None if unknown."""
        if mark is None:
            return None
        if mark.task is not None and not mark.task.done():
            await asyncio.wait([mark.task], timeout=timeout)
        if mark.video is None:
            try:
                await asyncio.wait_for(self._ask(mark, retry=True), timeout=timeout)
            except (asyncio.TimeoutError, Exception):
                pass
        return mark.video

    # ------------------------------------------------------------------ OBS sessions

    async def _poll_loop(self) -> None:
        while True:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._obs_error = str(exc)
            await asyncio.sleep(self._settings.obs_poll_seconds)

    async def _poll_once(self) -> None:
        obs = self.core_context.get("obs_adapter")
        if obs is None or not getattr(obs, "connected", False) or getattr(obs, "client", None) is None:
            # Unknown, not "stopped": a running session stays open with its
            # last known duration until OBS answers again.
            self._obs_error = "OBS not connected"
            return

        def _status():
            from obswebsocket import requests as obs_requests
            resp = obs.client.call(obs_requests.GetStreamStatus())
            if getattr(resp, "status", True) is False:
                raise RuntimeError("GetStreamStatus failed")
            data = getattr(resp, "datain", None) or {}
            return (bool(data.get("outputActive")), bool(data.get("outputReconnecting")),
                    float(data.get("outputDuration") or 0) / 1000.0)

        active, reconnecting, duration = await asyncio.to_thread(_status)
        self._obs_error = None
        event = self._apply(time.time(), active, reconnecting, duration)
        if event:
            self._update_status()
            self._spawn(self._sync(event))

    def _apply(self, now: float, active: bool, reconnecting: bool, duration: float) -> Optional[str]:
        """Updates the sessions from one OBS sample. Returns the sync event
        to send right away, if any."""
        event = None
        cur = self._current
        if active and duration > 0:
            # A new StartStream: nothing running, or OBS's counter went back.
            if cur is None or duration + 1.0 < cur["duration"]:
                if cur is not None:
                    cur["ended"] = True
                start = now - duration
                cur = {"id": str(int(start * 1000)), "start": start, "duration": duration, "ended": False}
                self._sessions.append(cur)
                self._sessions = self._sessions[-MAX_SESSIONS:]
                self._current = cur
                event = "start"
                self.logger.info(f"Stream Clock: OBS stream session started ({_iso(start)})")
            else:
                cur["duration"] = duration
            cur["sampledAt"] = now
            if reconnecting != self._reconnecting:
                self.logger.info(f"Stream Clock: OBS {'reconnecting' if reconnecting else 'reconnected'}")
                if not reconnecting:
                    event = event or "reconnected"
            self._reconnecting = reconnecting
        elif not active and cur is not None:
            cur["ended"] = True
            self._current = None
            self._reconnecting = False
            event = "stop"
            self.logger.info(f"Stream Clock: OBS stream session ended after {_hms(cur['duration'])}")
        return event

    def _snapshot(self, now: float) -> list[dict]:
        out = []
        for s in self._sessions:
            duration = s["duration"]
            # Running session: add the time since the last sample (bounded,
            # in case OBS stopped answering).
            if s is self._current and not self._reconnecting and s.get("sampledAt"):
                duration += max(0.0, min(now - s["sampledAt"], 2 * self._settings.obs_poll_seconds))
            out.append({"id": s["id"], "start": round(s["start"], 3),
                        "duration": round(duration, 3), "ended": bool(s["ended"])})
        return out

    def _update_status(self) -> None:
        if self._current is not None:
            self.set_status(PluginState.ACTIVE, f"OBS streaming — {_hms(self._current['duration'])} sent this session")
        else:
            self.set_status(PluginState.ACTIVE, "OBS not streaming — marks fall back to the server's wall clock")

    # ------------------------------------------------------------------ server

    def _secret(self) -> str:
        if self._settings.internal_secret:
            return self._settings.internal_secret
        from plugins.core.firebase_sync.plugin import INTERNAL_SECRET_HEADER_VALUE
        return INTERNAL_SECRET_HEADER_VALUE

    async def _post(self, path: str, body: dict) -> dict:
        url = self._settings.api_url.rstrip("/") + path
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, json=body, headers={"X-Internal-Secret": self._secret()})
            resp.raise_for_status()
            return resp.json()

    async def _ask(self, mark: VideoMark, retry: bool) -> None:
        body = {"tournamentId": self._tournament_id, "courtId": str(self._court_id)}
        if mark.sessions:
            body["sessions"] = mark.sessions
        if retry:
            # First try uses the server's clock (no skew); a retry has to
            # say when it happened.
            body["at"] = mark.at
        if mark.lead_seconds is not None:
            body["leadSeconds"] = mark.lead_seconds
        try:
            mark.result = await self._post("/stream-position", body)
            mark.error = None
            drift = mark.result.get("drift")
            if drift is not None and abs(drift) > 10:
                self.logger.warning(f"Stream Clock: encoder and wall clock disagree by {drift}s", at=mark.at)
        except Exception as exc:
            mark.error = str(exc)
            self.logger.info(f"Stream Clock: stream-position request failed ({'retry' if retry else 'will retry on save'}): {exc}")

    async def _sync(self, event: str) -> None:
        if not self._sessions or not self._enabled():
            return
        now = time.time()
        body = {"tournamentId": self._tournament_id, "courtId": str(self._court_id),
                "at": _iso(now), "event": event, "sessions": self._snapshot(now)}
        try:
            response = await self._post("/stream-sync", body)
            self._last_sync = {"at": body["at"], "event": event, "ok": True, "response": response}
        except Exception as exc:
            self._last_sync = {"at": body["at"], "event": event, "ok": False, "error": str(exc)}
            self.logger.info(f"Stream Clock: sync ({event}) failed: {exc}")

    async def _sync_loop(self) -> None:
        while True:
            await asyncio.sleep(self._settings.sync_interval_minutes * 60)
            await self._sync("heartbeat")

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    # ------------------------------------------------------------------ HTTP

    def get_router(self) -> APIRouter:
        router = APIRouter(prefix="/api/stream_clock", tags=["Stream Clock"])

        @router.get("/status")
        async def status():
            now = time.time()
            return {
                "enabled": self._enabled(),
                "streaming": self._current is not None,
                "reconnecting": self._reconnecting,
                "obsError": self._obs_error,
                "sessions": self._snapshot(now) if self._settings else [],
                "lastSync": self._last_sync,
                "marks": self._mark_count,
            }

        @router.post("/sync", summary="Send a sync ping to the server now")
        async def sync_now():
            await self._sync("manual")
            return {"lastSync": self._last_sync}

        @router.post("/mark", summary="Test: mark now and return the resolved video position")
        async def mark_now():
            mark = self.mark()
            video = await self.resolve(mark)
            return {"video": video, "response": mark.result if mark else None,
                    "error": mark.error if mark else "Stream Clock is off"}

        return router

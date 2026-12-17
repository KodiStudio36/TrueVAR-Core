"""Operator App Link: this court's TrueVAR as TrueVAR PE (the operators'
phone app) sees it.

Station — /tournaments/{tid}/courts/{court}/station, written to Firebase
ONLY WHEN IT CHANGES (checked locally every CHECK_S, or at once after
publish_soon()); online=false on a clean stop:
    online, at (server time of the last change), host
    cameras   [{id, label, ip, rtsp}]  the phone plays them directly (same
              network: every device of the court has its own static IP).
              The URL carries the camera login: only signed-in operators can
              read courts/$court (RTDB rules).
    + whatever other plugins add: core_context["station_providers"][name] =
      async () -> dict, merged in (e.g. A/V calibration: obs, streaming,
      inputs, calibrated…). core_context["operator_link"].publish_soon()
      sends a fresh station right away.
"""
from __future__ import annotations

import asyncio
import socket
from typing import Optional

from fastapi import APIRouter

from core.log_hub import log_hub
from plugins.base_plugin import BasePlugin, PluginState
from plugins.core.operator_link.settings import OperatorLinkSettings

CHECK_S = 5.0          # local check; Firebase is written only on a change


class OperatorLinkPlugin(BasePlugin):
    _GSTREAMER_SETTINGS_NAME = "GStreamer Core Plugin"

    def __init__(self, core_context: dict, logger):
        super().__init__(core_context, logger)
        self._task: Optional[asyncio.Task] = None
        self._kick = asyncio.Event()

    @property
    def name(self) -> str: return "Operator App Link"

    @property
    def requires_internet(self) -> bool: return True

    @property
    def settings_schema(self): return OperatorLinkSettings

    def _settings(self) -> OperatorLinkSettings:
        return self.core_context["settings_manager"].get_settings(self.name)

    # ------------------------------------------------------------------ station

    def cameras(self) -> list[dict]:
        s = self._settings()
        try:
            cam = self.core_context["settings_manager"].get_settings(self._GSTREAMER_SETTINGS_NAME)
        except Exception:
            cam = None
        if not s.share_cameras or cam is None:
            return []
        from urllib.parse import urlparse
        from plugins.core.gstreamer_core.settings import camera_rtsp_url
        out = []
        for i, entry in enumerate(cam.camera_ips, start=1):
            url = camera_rtsp_url(entry)
            ip = urlparse(url).hostname or entry
            if s.preview_url_template and not entry.startswith("rtsp://"):
                url = s.preview_url_template.format(ip=ip)
            out.append({"id": f"camera{i}", "label": f"Camera {i}", "ip": ip, "rtsp": url})
        return out

    async def station(self) -> dict:
        st = {"online": True, "at": {".sv": "timestamp"}, "host": socket.gethostname(), "cameras": self.cameras()}
        for name, provider in list(self.core_context.get("station_providers", {}).items()):
            try:
                st.update(await provider() or {})
            except Exception as exc:
                self.logger.warning(f"Station provider {name} failed", error=str(exc))
        return st

    def publish_soon(self) -> None:
        self._kick.set()

    def _ref(self):
        t, court = self.core_context["tournament"], self.core_context["court_id"]
        path = f"tournaments/{t.id}/courts/{court}/station"
        db = self.core_context["db"]
        if hasattr(type(db), "rtdb_reference"):
            return db.rtdb_reference(path)
        from firebase_admin import db as rtdb
        return rtdb.reference(path, app=getattr(db, "app", None))

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self.core_context["operator_link"] = self
        self.core_context.setdefault("station_providers", {})
        t, court = self.core_context.get("tournament"), self.core_context.get("court_id")
        if t is None or not court:
            self.set_status(PluginState.WAITING, "No tournament / court (offline mode): nothing to publish")
            return
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            try:
                await asyncio.to_thread(lambda: self._ref().update({"online": False, "at": {".sv": "timestamp"}}))
            except Exception:
                pass

    async def on_settings_changed(self, new_settings) -> None:
        self.publish_soon()

    async def _run(self):
        published_ok = None
        last: Optional[dict] = None          # content last written (without "at")
        while True:
            try:
                st = await self.station()
                content = {k: v for k, v in st.items() if k != "at"}
                if content != last:
                    await asyncio.to_thread(lambda: self._ref().set(st))
                    last = content
                    if published_ok is not True:
                        log_hub.push("check", f"Operator app link: court station online "
                                              f"({len(st['cameras'])} cameras)")
                    published_ok = True
                    self.set_status(PluginState.ACTIVE, f"Station online · {len(st['cameras'])} cameras")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last = None                          # write again once Firebase is back
                if published_ok is not False:
                    log_hub.push("check", f"Operator app link: can't publish the station: {exc}", level="warning")
                published_ok = False
                self.set_status(PluginState.WAITING, f"Station not published: {exc}")
            try:
                await asyncio.wait_for(self._kick.wait(), CHECK_S)
            except asyncio.TimeoutError:
                pass
            self._kick.clear()

    def get_router(self) -> APIRouter:
        router = APIRouter(prefix="/api/link", tags=["Operator App Link"])

        @router.get("/station", summary="What this court publishes for TrueVAR PE (camera logins hidden)")
        async def station():
            st = await self.station()
            for c in st.get("cameras", []):
                c["rtsp"] = c["rtsp"].split("@")[-1]
            return st

        return router

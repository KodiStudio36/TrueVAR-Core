"""Keeps OBS's browser sources on the current overlay files.

The OBS browser (CEF) keeps a disk cache across OBS restarts, and an ES module
that was cached before the server sent Cache-Control (NoCacheStaticFiles) can
stay in use for days: the page then runs new HTML with old JS. Pressing
"Refresh cache of current page" fixed it by hand; this does it by itself:

  * every time the core (re)connects to OBS, and
  * whenever a file under the overlay directory changes (edit, git pull,
    deploy) — once the files have stopped changing for a moment,

every browser source that loads a page from this machine (localhost /
127.0.0.1) is reloaded bypassing the cache. Sources showing other sites are
left alone.
"""
import asyncio
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}


def is_local_url(url: str) -> bool:
    try:
        return (urlparse(url or "").hostname or "") in _LOCAL_HOSTS
    except ValueError:
        return False


def refresh_local_browser_sources(obs, logger=None) -> list[str]:
    """Reloads (no cache) every OBS browser source with a local URL; returns
    their names. Synchronous (obs-websocket calls): run it in a thread."""
    inputs = (obs.try_call("GetInputList", inputKind="browser_source") or {}).get("inputs", [])
    done = []
    for i in inputs:
        name = i.get("inputName")
        settings = (obs.try_call("GetInputSettings", inputName=name) or {}).get("inputSettings", {})
        if settings.get("is_local_file") or not is_local_url(settings.get("url", "")):
            continue
        if obs.try_call("PressInputPropertiesButton", inputName=name, propertyName="refreshnocache") is not None:
            done.append(name)
        elif logger:
            logger.warning(f"Overlay cache: could not refresh browser source '{name}'")
    return done


def files_signature(root: Path) -> tuple:
    """Changes whenever a file under root is added, removed or modified."""
    sig = []
    for p in sorted(root.rglob("*")):
        try:
            if p.is_file():
                st = p.stat()
                sig.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    return tuple(sig)


class OverlayCacheGuard:
    def __init__(self, obs, overlay_dir: str | Path, logger,
                 poll_s: float = 2.0, settle_s: float = 1.0, after_connect_s: float = 2.0):
        self.obs = obs
        self.root = Path(overlay_dir)
        self.logger = logger
        self.poll_s = poll_s
        self.settle_s = settle_s
        self.after_connect_s = after_connect_s
        self._task: Optional[asyncio.Task] = None
        # For the system check: when OBS last reloaded the overlays, and which
        self.last_refresh_at: Optional[float] = None      # time.time()
        self.last_refreshed: list[str] = []

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self):
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def refresh(self, reason: str) -> list[str]:
        names = await asyncio.to_thread(refresh_local_browser_sources, self.obs, self.logger)
        self.last_refresh_at, self.last_refreshed = time.time(), names
        if names:
            self.logger.info(f"Overlay cache: reloaded {', '.join(names)} without cache ({reason})")
        return names

    async def _run(self):
        seen_client = None
        sig = await asyncio.to_thread(files_signature, self.root)
        while True:
            try:
                await asyncio.sleep(self.poll_s)
                client = self.obs.client if self.obs.connected else None
                if client is not None and client is not seen_client:
                    # a new OBS connection (core start, OBS restarted): its
                    # pages may run cached files from an older session
                    seen_client = client
                    await asyncio.sleep(self.after_connect_s)
                    await self.refresh("OBS connected")
                    sig = await asyncio.to_thread(files_signature, self.root)
                    continue
                new = await asyncio.to_thread(files_signature, self.root)
                if new == sig:
                    continue
                while True:          # wait until a pull / save has finished
                    await asyncio.sleep(self.settle_s)
                    newer = await asyncio.to_thread(files_signature, self.root)
                    if newer == new:
                        break
                    new = newer
                sig = new
                if self.obs.connected:
                    await self.refresh("overlay files changed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:     # never let the guard die
                self.logger.error("Overlay cache guard failed", exception=exc)

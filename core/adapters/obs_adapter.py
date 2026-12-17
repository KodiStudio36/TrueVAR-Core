import asyncio
import os
import signal
import threading
import time
from pathlib import Path
from obswebsocket import obsws, requests
from core.domain.ports.broadcaster_port import BroadcasterPort
from core.use_cases.application_bootstrapper import ApplicationBootstrapper

# OBS marks every run with a file in this folder and deletes it on a clean exit.
# A leftover file (OBS was killed) makes the next start block on the
# "OBS did not shut down properly — launch in Safe Mode?" dialog.
_OBS_DIR = Path.home() / ".config" / "obs-studio"
_OBS_SENTINEL_DIR = _OBS_DIR / ".sentinel"
_STOP_TIMEOUT_S = 15.0       # OBS gets this long to quit cleanly before SIGKILL
_CONNECT_TIMEOUT_S = 45.0    # a fresh OBS with browser sources can take a while to open its WebSocket


def _obs_pids() -> list[int]:
    """PIDs of every running OBS main process (comm == "obs"), whoever started it."""
    pids = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/comm") as f:
                if f.read().strip() == "obs":
                    pids.append(int(entry))
        except OSError:
            continue
    return pids


class OBSAdapter(BroadcasterPort):
    def __init__(self, host: str, port: int, password: str, logger):
        self.host = host
        self.port = int(port)
        self.password = password
        self.logger = logger
        self._bootstrapper = ApplicationBootstrapper(logger)
        
        self.client = None
        self.connected = False
        self._obs_process = None
        # Output settings other plugins need, written into the OBS profile before
        # OBS starts (OBS only reads them at startup), e.g. the replay buffer:
        #     {"replay_buffer": True, "replay_buffer_seconds": 30}
        self.profile_requirements: dict = {}

    async def boot_application(self, collection_name: str, workspace: int) -> bool:
        """(Re)starts OBS with the given scene collection — always a FRESH process.

        OBS is single-instance: if an old OBS is still running (still shutting
        down after a plugin restart, or left over from a previous run) the new
        `obs` never takes over and we would just reconnect to the old one with
        its old state. So every OBS is stopped (and waited for) first."""
        await self.shutdown()                      # the OBS this adapter started
        await self._stop_foreign_obs()             # any other OBS (orphans, other adapters)
        self._clear_unclean_shutdown_marker()
        self._apply_profile_requirements()
        cmd = ["obs", "--collection", collection_name, "--disable-missing-files-check"]
        return await self._bootstrapper.boot(
            cmd=cmd, 
            window_class="obs", 
            workspace=workspace, 
            startup_delay=4.0
        )

    async def connect(self, max_retries: int | None = None, timeout: float = _CONNECT_TIMEOUT_S) -> bool:
        """Connects to the OBS WebSocket, retrying every 2 s for up to `timeout`
        seconds. Gives up early if the OBS process we started has exited.
        (`max_retries` is accepted for compatibility and ignored.)"""
        deadline = time.monotonic() + timeout
        attempt = 0
        while True:
            attempt += 1
            try:
                self.logger.info(f"Attempting OBS WebSocket connection (attempt {attempt})...")

                # Connect synchronously in a thread to avoid blocking FastAPI
                def _connect():
                    self.client = obsws(self.host, self.port, self.password)
                    self.client.connect()

                await asyncio.to_thread(_connect)
                self.connected = True
                self.logger.info(f"Successfully connected to OBS at {self.host}:{self.port}")
                return True

            except Exception:
                proc = self._bootstrapper._process
                if proc is not None and proc.returncode is not None:
                    self.logger.error(f"OBS exited during startup (code {proc.returncode}).")
                    break
                if time.monotonic() >= deadline:
                    break
                self.logger.warning("OBS WebSocket not ready yet. Retrying in 2s...")
                await asyncio.sleep(2)

        self.logger.error(f"Failed to connect to OBS WebSocket within {timeout:.0f}s.")
        self.connected = False
        return False

    def _close_websocket(self) -> None:
        if self.client and self.connected:
            try:
                self.client.disconnect()
            except Exception:
                pass                                # OBS already gone
            self.logger.info("Disconnected from OBS.")
        self.connected = False

    def disconnect(self):
        """Legacy, non-blocking: closes the WebSocket and sends OBS SIGTERM without
        waiting. Prefer `await shutdown()`, which waits for OBS to really exit."""
        self._close_websocket()
        self._bootstrapper.terminate()

    async def shutdown(self) -> None:
        """Closes the WebSocket and stops the OBS this adapter started, waiting until
        the process has really exited (SIGKILL after _STOP_TIMEOUT_S)."""
        self._close_websocket()
        await self._bootstrapper.terminate_and_wait(_STOP_TIMEOUT_S)

    async def _stop_foreign_obs(self) -> None:
        pids = _obs_pids()
        if not pids:
            return
        self.logger.warning(f"OBS already running (pid {', '.join(map(str, pids))}) — stopping it "
                            f"so the new session gets a fresh OBS.")
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        deadline = time.monotonic() + _STOP_TIMEOUT_S
        while time.monotonic() < deadline:
            if not any(p in _obs_pids() for p in pids):
                return
            await asyncio.sleep(0.25)
        for pid in pids:
            if pid in _obs_pids():
                self.logger.warning(f"OBS (pid {pid}) did not quit within {_STOP_TIMEOUT_S:.0f}s — killing it.")
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        for _ in range(20):                         # SIGKILL is asynchronous: let it land
            if not any(p in _obs_pids() for p in pids):
                return
            await asyncio.sleep(0.1)

    def _clear_unclean_shutdown_marker(self) -> None:
        """Only with no OBS running: removes the run markers a killed OBS left
        behind, so startup doesn't block on the Safe Mode question."""
        if _obs_pids():
            return
        try:
            stale = [f for f in _OBS_SENTINEL_DIR.iterdir() if f.is_file()]
        except OSError:
            return
        for f in stale:
            try:
                f.unlink()
            except OSError:
                pass
        if stale:
            self.logger.info(f"Cleared {len(stale)} stale OBS unclean-shutdown marker(s).")

    # --- Profile (output settings OBS reads only at startup) ---

    def _current_profile_ini(self) -> Path | None:
        """basic.ini of the profile OBS will start with (user.ini, older OBS: global.ini)."""
        for name in ("user.ini", "global.ini"):
            ini = _OBS_DIR / name
            if not ini.exists():
                continue
            section = None
            for line in ini.read_text(errors="replace").splitlines():
                s = line.strip()
                if s.startswith("["):
                    section = s
                elif section == "[Basic]" and s.startswith("ProfileDir="):
                    path = _OBS_DIR / "basic" / "profiles" / s.split("=", 1)[1] / "basic.ini"
                    return path if path.exists() else None
        return None

    def _apply_profile_requirements(self) -> None:
        """Writes self.profile_requirements into the profile OBS is about to load.
        Only with OBS stopped (it rewrites the file on exit)."""
        req = self.profile_requirements
        if not req.get("replay_buffer") or _obs_pids():
            return
        ini = self._current_profile_ini()
        if ini is None:
            self.logger.warning("OBS profile not found — replay buffer could not be enabled.")
            return
        seconds = str(int(req.get("replay_buffer_seconds", 30)))
        wanted = {"RecRB": "true", "RecRBTime": seconds}
        lines = ini.read_text(errors="replace").splitlines()
        section, seen, out, changed = None, set(), [], False

        def flush_missing():
            nonlocal changed
            if section in ("[SimpleOutput]", "[AdvOut]"):
                for k, v in wanted.items():
                    if (section, k) not in seen:
                        out.append(f"{k}={v}")
                        changed = True

        for line in lines:
            s = line.strip()
            if s.startswith("["):
                flush_missing()
                section = s
            elif section in ("[SimpleOutput]", "[AdvOut]") and "=" in s:
                k = s.split("=", 1)[0]
                if k in wanted:
                    seen.add((section, k))
                    if s != f"{k}={wanted[k]}":
                        line, changed = f"{k}={wanted[k]}", True
            out.append(line)
        flush_missing()
        if changed:
            ini.write_text("\n".join(out) + "\n")
            self.logger.info(f"OBS profile: replay buffer enabled ({seconds} s) in {ini}")

    # --- Generic requests (obs-websocket v5) ---

    def call(self, request_name: str, **data) -> dict:
        """Any obs-websocket request, e.g. call("SaveReplayBuffer").
        Returns the response data; raises RuntimeError when OBS refuses or is not connected."""
        if not self.connected or not self.client:
            raise RuntimeError("OBS is not connected")
        r = self.client.call(getattr(requests, request_name)(**data))
        if not r.status:
            raise RuntimeError(f"OBS {request_name} failed: {r.datain}")
        return r.datain

    def try_call(self, request_name: str, **data) -> dict | None:
        try:
            return self.call(request_name, **data)
        except Exception:
            return None

    # --- Broadcaster Controls ---

    def set_scene(self, scene_name: str):
        if not self.connected: return
        try:
            self.client.call(requests.SetCurrentProgramScene(sceneName=scene_name))
            self.logger.info(f"Switched scene to '{scene_name}'")
        except Exception as e:
            self.logger.error("OBS error switching scene", error=str(e))

    def set_transition(self, transition_name: str):
        if not self.connected: return
        try:
            self.client.call(requests.SetCurrentSceneTransition(transitionName=transition_name))
            self.logger.info(f"Set transition to '{transition_name}'")
        except Exception as e:
            self.logger.error("OBS error setting transition", error=str(e))

    def set_stream_key(self, stream_key: str):
        if not self.connected: return
        try:
            # First, get current settings to preserve the server URL
            current = self.client.call(requests.GetStreamServiceSettings())
            settings = current.getStreamServiceSettings()
            
            # Update just the key
            settings["key"] = stream_key
            
            self.client.call(requests.SetStreamServiceSettings(
                streamServiceType=current.getStreamServiceType(),
                streamServiceSettings=settings
            ))
            self.logger.info("Successfully updated YouTube stream key.")
        except Exception as e:
            self.logger.error("OBS error changing stream key", error=str(e))

    def set_streaming_state(self, active: bool):
        if not self.connected: return
        try:
            if active:
                self.client.call(requests.StartStream())
                self.logger.info("Livestream STARTED.")
            else:
                self.client.call(requests.StopStream())
                self.logger.info("Livestream STOPPED.")
        except Exception as e:
            self.logger.error("OBS error changing stream state", error=str(e))

    def reload_source(self, source_name: str, source_type: str):
        """
        OBS handles refreshing different sources in weird ways.
        This normalizes the behavior.
        """
        if not self.connected: return
        try:
            if source_type.lower() == "browser":
                # For browser sources, we can simulate pressing the "Refresh cache of current page" button
                self.client.call(requests.PressInputPropertiesButton(
                    inputName=source_name, 
                    propertyName="refreshnocache"
                ))
                self.logger.info(f"Reloaded Browser Source: {source_name}")
                
            elif source_type.lower() in ["camera", "microphone"]:
                # To reset hardware, we toggle it off and on quickly by disabling the item in the scene
                # Note: This requires knowing the active scene, or using SetInputSettings to force a restart.
                # A common hack is to alter the 'active' property slightly if the source supports it.
                self.logger.warning(f"Hardware reload requested for {source_name}. Implement specific toggle logic here based on your OBS composition.")
                
        except Exception as e:
            self.logger.error(f"OBS error reloading source {source_name}", error=str(e))
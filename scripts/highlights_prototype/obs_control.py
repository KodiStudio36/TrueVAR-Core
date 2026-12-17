"""OBS for the highlights prototype: its own profile + scene collection, the
replay buffer, and the scenes, all built over obs-websocket v5.

The prototype never touches the "TrueVAR" profile or the TrueVAR scene
collections: it launches OBS with "TrueVAR Highlights Proto" for both, and
when it stops OBS it puts user.ini's current profile / collection back, so the
core's OBS adapter (which passes only --collection) finds things as they were.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from obswebsocket import obsws, requests as rq

OBS_DIR = Path.home() / ".config" / "obs-studio"
NAME = "TrueVAR Highlights Proto"
DIR_NAME = "TrueVAR_Highlights_Proto"

SCENE_LIVE = "HL Live"
SCENE_REPLAY = "HL Replay"
IN_CAMERA = "HL Camera"            # the test video stands in for the camera feed
IN_TOAST_BG = "HL Toast Bg"
IN_TOAST = "HL Toast"
IN_REEL = "HL Reel"
IN_BAR = "HL Caption Bar"
IN_CAPTION = "HL Caption"
IN_BADGE_BG = "HL Badge Bg"
IN_BADGE = "HL Badge"

W, H = 1280, 720
BLUE = 0xE0C05A1E                  # ABGR (OBS colour order): #1E5AC0
RED = 0xE02A2AD0                   # #D02A2A
DARK = 0xD0201A14
REPLAY_RED = 0xFF2A2AD0


def _profile_ini(clip_dir: Path) -> str:
    # Simple output: x264 "same as stream" also feeds the replay buffer, which
    # then needs no streaming or recording to be running.
    return f"""[General]
Name={NAME}

[Output]
Mode=Simple

[SimpleOutput]
FilePath={clip_dir}
RecFormat2=mkv
VBitrate=6000
ABitrate=160
UseAdvanced=false
Preset=veryfast
StreamEncoder=x264
RecQuality=Stream
RecEncoder=x264
RecRB=true
RecRBTime=25
RecRBSize=512
RecRBPrefix=Replay

[Video]
BaseCX={W}
BaseCY={H}
OutputCX={W}
OutputCY={H}
FPSType=0
FPSCommon=30
ScaleType=bicubic
ColorFormat=NV12

[Audio]
SampleRate=48000
ChannelSetup=Stereo
"""


def prepare_files(clip_dir: Path) -> None:
    """Writes the prototype's profile (always, so its output settings are known)
    and an empty scene collection (once; the scenes are built over websocket)."""
    prof = OBS_DIR / "basic" / "profiles" / DIR_NAME
    prof.mkdir(parents=True, exist_ok=True)
    (prof / "basic.ini").write_text(_profile_ini(clip_dir))
    coll = OBS_DIR / "basic" / "scenes" / f"{DIR_NAME}.json"
    if not coll.exists():
        coll.write_text(json.dumps({
            "name": NAME, "current_scene": "", "current_program_scene": "",
            "scene_order": [], "sources": [], "groups": [], "transitions": [], "modules": {},
        }))


# ── user.ini: remember / restore the current profile and collection ─────────

_BASIC_KEYS = ("Profile", "ProfileDir", "SceneCollection", "SceneCollectionFile")


def _user_ini() -> Path:
    p = OBS_DIR / "user.ini"
    return p if p.exists() else OBS_DIR / "global.ini"


def read_current_selection() -> dict:
    out, section = {}, None
    for line in _user_ini().read_text().splitlines():
        s = line.strip()
        if s.startswith("["):
            section = s
        elif section == "[Basic]" and "=" in s:
            k, v = s.split("=", 1)
            if k in _BASIC_KEYS:
                out[k] = v
    return out


def restore_selection(saved: dict) -> None:
    if not saved:
        return
    path = _user_ini()
    lines, section = path.read_text().splitlines(), None
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("["):
            section = s
        elif section == "[Basic]" and "=" in s:
            k = s.split("=", 1)[0]
            if k in saved:
                lines[i] = f"{k}={saved[k]}"
    path.write_text("\n".join(lines) + "\n")


_SAVED = OBS_DIR / "basic" / "profiles" / DIR_NAME / "previous_selection.json"


def remember_selection() -> dict:
    """The user's own profile / collection, kept on disk while the prototype runs.
    If an earlier run crashed and left OBS on the prototype profile, the file
    still holds the real selection, which is put back first."""
    current = read_current_selection()
    if current.get("Profile") == NAME or current.get("SceneCollection") == NAME:
        if _SAVED.exists():
            saved = json.loads(_SAVED.read_text())
            restore_selection(saved)
            return saved
        return {}
    _SAVED.parent.mkdir(parents=True, exist_ok=True)
    _SAVED.write_text(json.dumps(current))
    return current


def heal_selection() -> None:
    """Called at startup while OBS is not running: undo a crashed run's selection."""
    current = read_current_selection()
    if (current.get("Profile") == NAME or current.get("SceneCollection") == NAME) and _SAVED.exists():
        restore_selection(json.loads(_SAVED.read_text()))


def obs_running() -> list[int]:
    pids = []
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                if Path(f"/proc/{entry}/comm").read_text().strip() == "obs":
                    pids.append(int(entry))
            except OSError:
                pass
    return pids


class OBS:
    """Thread-safe obs-websocket client (obswebsocket is not: one call at a time)."""

    def __init__(self, host: str, port: int, password: str, log):
        self.host, self.port, self.password = host, port, password
        self.log = log
        self.ws: obsws | None = None
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._saved_selection: dict = {}

    # ── process ───────────────────────────────────────────────────────────
    def launch(self) -> None:
        self._saved_selection = remember_selection()
        (OBS_DIR / ".sentinel").mkdir(exist_ok=True)
        for f in (OBS_DIR / ".sentinel").iterdir():   # skip the "unclean shutdown" dialog
            f.unlink(missing_ok=True)
        cmd = ["obs", "--profile", NAME, "--collection", NAME,
               "--disable-missing-files-check", "--disable-shutdown-check"]
        self.log(f"Launching OBS ({NAME})")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True)

    def connect(self, timeout: float = 45.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                ws = obsws(self.host, self.port, self.password)
                ws.connect()
                self.ws = ws
                self.log(f"Connected to OBS websocket {self.host}:{self.port}")
                return
            except Exception as e:
                if self.proc and self.proc.poll() is not None:
                    raise RuntimeError(f"OBS exited during startup (code {self.proc.returncode})")
                if time.monotonic() > deadline:
                    raise RuntimeError(f"OBS websocket not reachable: {e}")
                time.sleep(1.5)

    def shutdown(self) -> None:
        try:
            self.call("StopReplayBuffer")
        except Exception:
            pass
        if self.ws:
            try:
                self.ws.disconnect()
            except Exception:
                pass
            self.ws = None
        if self.proc and self.proc.poll() is None:
            self.log("Stopping OBS")
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(5)
        if self.proc:
            restore_selection(self._saved_selection)
            self.log(f"OBS profile/collection selection restored: {self._saved_selection}")

    # ── requests ──────────────────────────────────────────────────────────
    def call(self, name: str, **data) -> dict:
        """Calls a request, returns its responseData; raises when OBS says no."""
        with self._lock:
            if not self.ws:
                raise RuntimeError("OBS not connected")
            r = self.ws.call(getattr(rq, name)(**data))
        if not r.status:
            raise RuntimeError(f"OBS {name} failed: {r.datain}")
        return r.datain

    def try_call(self, name: str, **data) -> dict | None:
        try:
            return self.call(name, **data)
        except Exception:
            return None

    async def acall(self, name: str, **data) -> dict:
        return await asyncio.to_thread(self.call, name, **data)

    # ── scene building ────────────────────────────────────────────────────
    def _input_names(self) -> set[str]:
        return {i["inputName"] for i in self.call("GetInputList")["inputs"]}

    def _scene_names(self) -> set[str]:
        return {s["sceneName"] for s in self.call("GetSceneList")["scenes"]}

    def _ensure_input(self, scene: str, name: str, kind: str, settings: dict) -> int:
        if name in self._input_names():
            self.call("SetInputSettings", inputName=name, inputSettings=settings, overlay=True)
            items = self.call("GetSceneItemList", sceneName=scene)["sceneItems"]
            for it in items:
                if it["sourceName"] == name:
                    return it["sceneItemId"]
            return self.call("CreateSceneItem", sceneName=scene, sourceName=name)["sceneItemId"]
        return self.call("CreateInput", sceneName=scene, inputName=name, inputKind=kind,
                         inputSettings=settings, sceneItemEnabled=True)["sceneItemId"]

    def _place(self, scene, item_id, x, y, w=None, h=None):
        t = {"positionX": float(x), "positionY": float(y)}
        if w and h:
            t.update({"boundsType": "OBS_BOUNDS_SCALE_INNER", "boundsWidth": float(w),
                      "boundsHeight": float(h), "boundsAlignment": 0})
        self.call("SetSceneItemTransform", sceneName=scene, sceneItemId=item_id, sceneItemTransform=t)

    @staticmethod
    def _text(text: str, size: int, bold=True) -> dict:
        return {"text": text, "font": {"face": "DejaVu Sans", "size": size,
                                       "style": "Bold" if bold else "Regular", "flags": 1 if bold else 0},
                "color1": 0xFFFFFFFF, "color2": 0xFFFFFFFF, "drop_shadow": True}

    def build_scenes(self, video: Path) -> None:
        scenes = self._scene_names()
        for s in (SCENE_LIVE, SCENE_REPLAY):
            if s not in scenes:
                self.call("CreateScene", sceneName=s)

        cam = self._ensure_input(SCENE_LIVE, IN_CAMERA, "ffmpeg_source", {
            "local_file": str(video), "is_local_file": True, "looping": False,
            "restart_on_activate": False, "close_when_inactive": False, "clear_on_media_end": False,
            "hw_decode": False})
        self._place(SCENE_LIVE, cam, 0, 0, W, H)
        bg = self._ensure_input(SCENE_LIVE, IN_TOAST_BG, "color_source_v3",
                                {"color": DARK, "width": 760, "height": 56})
        self._place(SCENE_LIVE, bg, W - 760 - 24, H - 56 - 24)
        toast = self._ensure_input(SCENE_LIVE, IN_TOAST, "text_ft2_source_v2", self._text(" ", 26))
        self._place(SCENE_LIVE, toast, W - 760 - 8, H - 56 - 14)
        self.set_toast(None)

        # The live camera also sits under the reel in the replay scene: it keeps
        # playing (and stays in sync) whichever scene is on air.
        cam2 = self._ensure_input(SCENE_REPLAY, IN_CAMERA, "ffmpeg_source", {})
        self._place(SCENE_REPLAY, cam2, 0, 0, W, H)
        reel = self._ensure_input(SCENE_REPLAY, IN_REEL, "ffmpeg_source", {
            "is_local_file": True, "looping": False, "restart_on_activate": False,
            "close_when_inactive": False, "clear_on_media_end": False})
        self._place(SCENE_REPLAY, reel, 0, 0, W, H)
        bar = self._ensure_input(SCENE_REPLAY, IN_BAR, "color_source_v3",
                                 {"color": BLUE, "width": W, "height": 84})
        self._place(SCENE_REPLAY, bar, 0, H - 84)
        cap = self._ensure_input(SCENE_REPLAY, IN_CAPTION, "text_ft2_source_v2", self._text(" ", 38))
        self._place(SCENE_REPLAY, cap, 36, H - 70)
        bbg = self._ensure_input(SCENE_REPLAY, IN_BADGE_BG, "color_source_v3",
                                 {"color": REPLAY_RED, "width": 300, "height": 52})
        self._place(SCENE_REPLAY, bbg, W - 300 - 28, 28)      # top right: the scoreboard sits top left
        badge = self._ensure_input(SCENE_REPLAY, IN_BADGE, "text_ft2_source_v2", self._text(" ", 28))
        self._place(SCENE_REPLAY, badge, W - 300 - 12, 36)
        # Live arena sound continues under the replay: mute the reel itself.
        self.try_call("SetInputMute", inputName=IN_REEL, inputMuted=True)
        self.call("SetCurrentProgramScene", sceneName=SCENE_LIVE)

    def set_toast(self, text: str | None) -> None:
        for name in (IN_TOAST_BG, IN_TOAST):
            item = self.try_call("GetSceneItemId", sceneName=SCENE_LIVE, sourceName=name)
            if item:
                self.try_call("SetSceneItemEnabled", sceneName=SCENE_LIVE,
                              sceneItemId=item["sceneItemId"], sceneItemEnabled=bool(text))
        if text:
            self.try_call("SetInputSettings", inputName=IN_TOAST, inputSettings={"text": text})

    def ensure_replay_buffer(self) -> None:
        st = self.try_call("GetReplayBufferStatus")
        if st is None:
            raise RuntimeError("Replay buffer is not available in this OBS profile")
        if not st.get("outputActive"):
            self.call("StartReplayBuffer")
            for _ in range(20):
                time.sleep(0.25)
                if self.call("GetReplayBufferStatus").get("outputActive"):
                    break
        self.log("Replay buffer running")


def which_ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise RuntimeError("ffmpeg not found")
    return path

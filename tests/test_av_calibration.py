"""A/V calibration analysis (plugins/core/av_calibration/analysis.py) on
synthetic OBS-like recordings (H.264 + AAC in MKV, like OBS writes them)
with a known delay between the phone's flashes and beeps.

    python tests/test_av_calibration.py      (or pytest)
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from plugins.core.av_calibration import analysis as an  # noqa: E402

W, H, FPS, RATE = 320, 180, 30, 48000


def make_recording(path: Path, delay_ms: float, *, lead_s: float = 2.3, length_s: float = 12.0,
                   phone: bool = True, beeps: bool = True, seed: int = 1) -> None:
    """Phone (a 40x60 px patch) flashes at lead_s + delay + pattern, beeps at lead_s + pattern."""
    rng = np.random.default_rng(seed)
    n = int(length_s * FPS)
    scene = rng.integers(40, 120, size=(H, W)).astype(np.float32)
    frames = np.empty((n, H, W), dtype=np.uint8)
    flash_starts = [lead_s * 1000 + delay_ms + p for p in an.PATTERN_MS]
    for i in range(n):
        t = i * 1000.0 / FPS
        img = scene + rng.normal(0, 4, size=(H, W)) + 10 * np.sin(i / 7)     # noise + light drift
        img[:, (i * 3) % W:(i * 3) % W + 20] += 30                          # something moving
        if phone:
            lit = any(s <= t < s + an.FLASH_MS for s in flash_starts)
            img[60:120, 200:240] = 235 if lit else 25
        frames[i] = np.clip(img, 0, 255).astype(np.uint8)
    samples = int(length_s * RATE)
    audio = rng.normal(0, 0.03, samples).astype(np.float32)                  # hall noise
    for t in rng.uniform(0.5, length_s - 0.5, 6):                             # claps / kicks (broadband)
        k = int(t * RATE)
        audio[k:k + 2000] += rng.normal(0, 0.5, len(audio[k:k + 2000])).astype(np.float32)
    if beeps:
        tt = np.arange(int(an.TONE_MS / 1000 * RATE)) / RATE
        tone = 0.25 * np.sin(2 * np.pi * an.TONE_HZ * tt).astype(np.float32)
        for p in an.PATTERN_MS:
            k = int((lead_s * 1000 + p) / 1000 * RATE)
            audio[k:k + len(tone)] += tone
    tmp = path.parent
    (tmp / "v.raw").write_bytes(frames.tobytes())
    (tmp / "a.raw").write_bytes(audio.tobytes())
    subprocess.run(["ffmpeg", "-v", "error", "-y",
                    "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}", "-r", str(FPS), "-i", str(tmp / "v.raw"),
                    "-f", "f32le", "-ar", str(RATE), "-ac", "1", "-i", str(tmp / "a.raw"),
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "160k", str(path)], check=True)


def _measure(delay_ms, **kw):
    tmp = Path(tempfile.mkdtemp())
    try:
        make_recording(tmp / "rec.mkv", delay_ms, **kw)
        return an.analyze_file(str(tmp / "rec.mkv"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_measures_known_delays():
    for delay in (0, 240, 2000, -150, 3400):          # 2000 / 3400: longer than gaps between pulses
        m = _measure(delay, seed=delay % 7 + 1)
        assert m.quality == "good", (delay, m.message, m.video, m.audio)
        assert abs(m.delay_ms - delay) <= 12, (delay, m.delay_ms)
        print(f"      delay {delay:5d} ms → measured {m.delay_ms:7.1f} ms "
              f"(video ±{m.video.spread_ms} ms, audio ±{m.audio.spread_ms} ms)")


def test_reports_what_is_missing():
    m = _measure(500, phone=False)
    assert m.quality == "failed" and m.delay_ms is None and "no flashes seen" in m.message, m.message
    m = _measure(500, beeps=False)
    assert m.quality == "failed" and "no beeps heard" in m.message, m.message


# ---------------------------------------------------------------------- plugin protocol (fake RTDB + OBS)

class FakeRef:
    def __init__(self, store, path):
        self.store, self.path = store, [p for p in path.split("/") if p]

    def _node(self, create=False):
        d = self.store
        for k in self.path[:-1]:
            if k not in d:
                if not create:
                    return None, None
                d[k] = {}
            d = d[k]
        return d, self.path[-1]

    @staticmethod
    def _resolve(v):
        if isinstance(v, dict):
            if v == {".sv": "timestamp"}:
                import time
                return int(time.time() * 1000)
            return {k: FakeRef._resolve(x) for k, x in v.items()}
        return v

    def get(self):
        import copy
        d, k = self._node()
        return copy.deepcopy(d.get(k)) if d is not None else None

    def set(self, value):
        d, k = self._node(create=True)
        d[k] = self._resolve(value)

    def update(self, value):
        d, k = self._node(create=True)
        d.setdefault(k, {}).update(self._resolve(value))


class FakeDB:
    def __init__(self):
        self.store = {}

    def rtdb_reference(self, path):
        return FakeRef(self.store, path)


class FakeOBS:
    def __init__(self):
        self.connected, self.client = True, object()
        self.offsets = {"Microphone": 2000, "Scoreboard audio": 2000}
        self.calls = []
        self.replay = None

    def try_call(self, req, **d):
        try:
            return self.call(req, **d)
        except Exception:
            return None

    def call(self, req, **d):
        self.calls.append(req)
        if req == "GetInputList":
            return {"inputs": [{"inputName": n} for n in self.offsets]}
        if req == "GetInputAudioSyncOffset":
            return {"inputAudioSyncOffset": self.offsets[d["inputName"]]}
        if req == "SetInputAudioSyncOffset":
            self.offsets[d["inputName"]] = d["inputAudioSyncOffset"]
            return {}
        if req == "GetReplayBufferStatus":
            return {"outputActive": True}
        if req == "SaveReplayBuffer":
            self.replay = tempfile.mktemp(suffix=".mkv")
            Path(self.replay).write_bytes(b"x")
            return {}
        if req == "GetLastReplayBufferReplay":
            return {"savedReplayPath": self.replay}
        if req in ("GetStreamStatus", "GetCurrentProgramScene"):
            return {}
        raise RuntimeError(f"unexpected {req}")


async def _protocol_flow(tmp: Path):
    import asyncio
    from types import SimpleNamespace
    from plugins.core.av_calibration import plugin as pl
    from plugins.core.av_calibration.settings import AVCalibrationSettings

    pl.STATE_FILE, pl.POLL_S = tmp / "av.json", 0.05
    analyzed = {}

    def fake_analyze(path, pattern, *a):
        analyzed["path"], analyzed["pattern"] = path, pattern
        tr = an.TrackResult(True, 1.0, 8, 8, 1.0, 9.0)
        return an.Measurement(np.float64(437.4), "good", tr, tr, "picture is 437 ms later than the sound")
    pl.analysis.analyze_file = fake_analyze

    db, obs = FakeDB(), FakeOBS()
    settings = AVCalibrationSettings(max_delay_s=1.0)
    ctx = {"db": db, "obs_adapter": obs, "tournament": SimpleNamespace(id="T1"), "court_id": 2,
           "settings_manager": SimpleNamespace(get_settings=lambda name: settings)}

    class Log:
        def __getattr__(self, n):
            return lambda *a, **k: None
    p = pl.AVCalibrationPlugin(ctx, Log())
    await p.start()
    node = lambda: db.store["tournaments"]["T1"]["courts"]["2"]["av_calibration"]

    async def wait_state(state, timeout=5.0):
        end = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < end:
            st = (node().get("status") or {}) if db.store else {}
            if st.get("state") == state:
                return st
            if st.get("state") == "error":
                raise AssertionError(st)
            await asyncio.sleep(0.02)
        raise AssertionError(f"no {state}: {db.store}")

    import time as _t
    db.rtdb_reference("tournaments/T1/courts/2/av_calibration/request").set(
        {"id": "r1", "pattern_ms": [0, 500, 1300], "at": int(_t.time() * 1000)})
    st = await wait_state("ready")
    assert st["method"] == "replay_buffer"
    db.rtdb_reference("tournaments/T1/courts/2/av_calibration/played").set({"id": "r1"})
    await wait_state("done")
    res = node()["result"]
    assert res["delay_ms"] == 437.4 and res["current_offset_ms"] == 2000 and res["proposed_offset_ms"] == 2437
    assert type(res["delay_ms"]) is float                      # no numpy in Firebase
    assert analyzed["pattern"] == [0, 500, 1300] and not Path(analyzed["path"]).exists()   # temp file removed
    info = await ctx["station_providers"]["av_calibration"]()      # its part of the court station
    assert info["obs"] is True and info["inputs"] == {"Microphone": 2000, "Scoreboard audio": 2000}

    db.rtdb_reference("tournaments/T1/courts/2/av_calibration/apply").set({"id": "r1", "offset_ms": 2437})
    await wait_state("applied")
    assert obs.offsets == {"Microphone": 2437, "Scoreboard audio": 2437}
    assert json.loads(pl.STATE_FILE.read_text())["offset_ms"] == 2437

    obs.offsets = {"Microphone": 0, "Scoreboard audio": 0}       # a new OBS (restored collection)
    obs.client = object()
    await asyncio.sleep(3.5)
    assert obs.offsets == {"Microphone": 2437, "Scoreboard audio": 2437}, obs.offsets
    await p.stop()
    assert "av_calibration" not in ctx["station_providers"]


def test_protocol():
    import asyncio
    tmp = Path(tempfile.mkdtemp())
    real = an.analyze_file
    try:
        asyncio.run(_protocol_flow(tmp))
    finally:
        an.analyze_file = real
        shutil.rmtree(tmp, ignore_errors=True)


def test_phone_app_plays_the_same_pattern():
    """TrueVAR PE sends its pattern with every request, but a different default
    there would still mean 'no match' in the analysis: keep them equal."""
    import re
    dart = ROOT.parent / "truevar_touch" / "lib" / "features" / "av_calibration" / "av_calibration_repository.dart"
    if not dart.exists():
        return
    src = dart.read_text()
    pulses = [int(x) for x in re.search(r"pulsesMs = \[([^\]]+)\]", src).group(1).split(",")]
    consts = {k: int(v) for k, v in re.findall(r"static const (flashMs|toneHz|toneMs) = (\d+);", src)}
    assert pulses == an.PATTERN_MS, (pulses, an.PATTERN_MS)
    assert consts == {"flashMs": an.FLASH_MS, "toneHz": an.TONE_HZ, "toneMs": an.TONE_MS}, consts


async def _station_flow():
    import asyncio
    from types import SimpleNamespace
    from plugins.core.operator_link import plugin as ol
    from plugins.core.operator_link.settings import OperatorLinkSettings
    from plugins.core.gstreamer_core.settings import CameraSettings

    ol.CHECK_S = 0.05
    link_settings = OperatorLinkSettings()
    cams = CameraSettings(camera_ips=["192.168.177.11", "rtsp://10.0.0.5:8554/test"])
    db = FakeDB()
    writes = []
    real_ref = db.rtdb_reference

    def counting_ref(path):
        ref = real_ref(path)
        real_set = ref.set
        ref.set = lambda v: (writes.append(path), real_set(v))
        return ref
    db.rtdb_reference = counting_ref

    async def provider():
        return {"obs": True}
    ctx = {"db": db, "tournament": SimpleNamespace(id="T1"), "court_id": 3,
           "settings_manager": SimpleNamespace(get_settings=lambda n: link_settings if n == "Operator App Link" else cams),
           "station_providers": {"x": provider}}

    class Log:
        def __getattr__(self, n):
            return lambda *a, **k: None
    p = ol.OperatorLinkPlugin(ctx, Log())
    await p.start()
    await asyncio.sleep(0.1)
    station = lambda: db.store["tournaments"]["T1"]["courts"]["3"]["station"]
    st = station()
    assert st["online"] is True and st["obs"] is True, st
    assert st["cameras"] == [
        {"id": "camera1", "label": "Camera 1", "ip": "192.168.177.11", "rtsp": "rtsp://admin:TaekwondoVAR@192.168.177.11:554"},
        {"id": "camera2", "label": "Camera 2", "ip": "10.0.0.5", "rtsp": "rtsp://10.0.0.5:8554/test"}], st["cameras"]

    await asyncio.sleep(0.4)                     # ~8 local checks, nothing changed
    assert len(writes) == 1, writes              # → written once, not on every check

    link_settings.preview_url_template = "rtsp://admin:pw@{ip}:554/Streaming/Channels/102"   # sub-stream
    await asyncio.sleep(0.2)
    assert len(writes) == 2, writes              # a change → written once more
    assert station()["cameras"][0]["rtsp"] == "rtsp://admin:pw@192.168.177.11:554/Streaming/Channels/102"
    assert station()["cameras"][1]["rtsp"] == "rtsp://10.0.0.5:8554/test"      # a full URL stays as it is
    await p.stop()
    assert station()["online"] is False


def test_court_station():
    import asyncio
    asyncio.run(_station_flow())


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"FAIL  {name}: {exc!r}")
    sys.exit(1 if failed else 0)

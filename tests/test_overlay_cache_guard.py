"""Overlay cache guard (core/infrastructure/overlay_cache_guard.py): OBS browser
sources with a local page are reloaded without cache on every OBS connection
and after overlay files change; other sources are left alone.

    python tests/test_overlay_cache_guard.py      (or pytest)
"""
import asyncio
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.infrastructure.overlay_cache_guard import OverlayCacheGuard, is_local_url  # noqa: E402


class Log:
    def __getattr__(self, name):
        return lambda *a, **k: None


class FakeOBS:
    SOURCES = {
        "Browser": {"url": "http://127.0.0.1:8000/overlay/kyorugi.html"},
        "Highlights Overlay": {"url": "http://localhost:8000/overlay/highlights.html"},
        "Chat": {"url": "https://example.com/chat"},
        "Local file page": {"is_local_file": True, "local_file": "/x/page.html"},
    }

    def __init__(self):
        self.connected = False
        self.client = None
        self.pressed: list[str] = []

    def connect(self):
        self.connected, self.client = True, object()

    def try_call(self, name, **k):
        if name == "GetInputList":
            return {"inputs": [{"inputName": n} for n in self.SOURCES]}
        if name == "GetInputSettings":
            return {"inputSettings": self.SOURCES[k["inputName"]]}
        if name == "PressInputPropertiesButton":
            assert k["propertyName"] == "refreshnocache"
            self.pressed.append(k["inputName"])
            return {}
        return None


def test_is_local_url():
    assert is_local_url("http://127.0.0.1:8000/overlay/kyorugi.html")
    assert is_local_url("http://localhost:8000/x")
    assert not is_local_url("https://www.youtube.com/live_chat")
    assert not is_local_url("")


async def _guard_flow(tmp: Path):
    (tmp / "a.js").write_text("1")
    obs = FakeOBS()
    g = OverlayCacheGuard(obs, tmp, Log(), poll_s=0.02, settle_s=0.05, after_connect_s=0.01)
    g.start()
    await asyncio.sleep(0.1)
    assert obs.pressed == [], "nothing before OBS is connected"

    obs.connect()
    await asyncio.sleep(0.15)
    assert sorted(obs.pressed) == ["Browser", "Highlights Overlay"], obs.pressed
    obs.pressed.clear()

    await asyncio.sleep(0.15)
    assert obs.pressed == [], "no change → no reload"

    time.sleep(0.01)
    (tmp / "a.js").write_text("22")             # an overlay file changes
    (tmp / "b.css").write_text("x")
    await asyncio.sleep(0.3)
    assert sorted(obs.pressed) == ["Browser", "Highlights Overlay"], obs.pressed
    obs.pressed.clear()

    obs.connect()                                # OBS restarted: new connection
    await asyncio.sleep(0.15)
    assert sorted(obs.pressed) == ["Browser", "Highlights Overlay"], obs.pressed
    await g.stop()


def test_guard():
    tmp = Path(tempfile.mkdtemp())
    try:
        asyncio.run(_guard_flow(tmp))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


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

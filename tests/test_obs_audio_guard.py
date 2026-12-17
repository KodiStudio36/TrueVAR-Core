"""OBS audio guard (core/infrastructure/obs_audio_guard.py): an OBS audio input
whose device is connected but not captured (device not ready when OBS opened
it, replugged) is reconnected by switching its device and back.

    python tests/test_obs_audio_guard.py      (or pytest)
"""
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.infrastructure import obs_audio_guard as g  # noqa: E402
from core.infrastructure.obs_audio_guard import OBSAudioGuard, PulseSnapshot, diagnose  # noqa: E402
from core.log_hub import log_hub  # noqa: E402

MIC = "alsa_input.usb-KTMicro_KT_USB_Audio-00.mono-fallback"
BOARD = "alsa_input.pci-0000_05_00.6.analog-stereo"


class Log:
    def __getattr__(self, name):
        return lambda *a, **k: None


def snap(streams, sources=(MIC, BOARD)):
    return PulseSnapshot({i: n for i, n in enumerate(sources)}, BOARD,
                         [{"name": n, "source": s} for n, s in streams])


def test_diagnose():
    inputs = [{"name": "Microphone", "device_id": MIC}, {"name": "Desk", "device_id": "default"},
              {"name": "Gone", "device_id": "alsa_input.usb-Nope-00.analog-stereo"}]
    d = diagnose(inputs, snap([("Microphone", MIC), ("Desk", BOARD)]))
    assert {k: v["state"] for k, v in d.items()} == {"Microphone": "ok", "Desk": "ok", "Gone": "missing"}
    d = diagnose(inputs[:1], snap([]))
    assert d["Microphone"]["state"] == "not_capturing"
    d = diagnose(inputs[:1], snap([("Microphone", BOARD)]))            # rescued to the default source
    assert d["Microphone"] == {"state": "wrong_device", "device": MIC, "actual": BOARD}
    d = diagnose(inputs[:1], snap([("Mikrofon (renamed stream)", MIC)]))   # stream name unknown: device counts
    assert d["Microphone"]["state"] == "ok"


class FakeOBS:
    """OBS whose pulse input only reopens its device when device_id CHANGES."""

    def __init__(self, inputs: dict[str, str]):
        self.inputs = dict(inputs)                    # name -> device_id
        self.capturing: dict[str, str] = {}           # name -> device actually captured
        self.device_present = {MIC: True, BOARD: True}
        self.sets: list[tuple] = []
        self.connected, self.client = True, object()

    def try_call(self, req, **d):
        if req == "GetInputList":
            if d.get("inputKind") != "pulse_input_capture":
                return {"inputs": []}
            return {"inputs": [{"inputName": n} for n in self.inputs]}
        if req == "GetInputSettings":
            return {"inputSettings": {"device_id": self.inputs[d["inputName"]]}}
        return None

    def call(self, req, **d):
        assert req == "SetInputSettings" and d["overlay"] is True
        name, dev = d["inputName"], d["inputSettings"]["device_id"]
        self.sets.append((name, dev))
        if dev != self.inputs[name]:                   # OBS: restart only on a change
            self.inputs[name] = dev
            target = BOARD if dev == "default" else dev
            if self.device_present.get(target):
                self.capturing[name] = target
            else:
                self.capturing.pop(name, None)
        return {}

    def snapshot(self):
        return snap([(n, s) for n, s in self.capturing.items()],
                    sources=[s for s, here in self.device_present.items() if here])


async def _guard_flow():
    obs = FakeOBS({"Microphone": MIC})
    guard = OBSAudioGuard(obs, Log(), snapshot=obs.snapshot, switch_pause_s=0, settle_s=0)
    if True:
        seq = log_hub.last_seq
        d = await guard.check_and_fix()                # mic present, never captured (the reported bug)
        assert d["Microphone"]["state"] == "ok", d
        assert obs.sets == [("Microphone", "default"), ("Microphone", MIC)], obs.sets
        msgs = [e["msg"] for e in log_hub.since(seq)]
        assert any("reconnecting (attempt 1)" in m for m in msgs) and any("reconnected" in m for m in msgs), msgs

        obs.sets.clear()
        await guard.check_and_fix()                    # healthy: nothing touched
        assert obs.sets == []

        obs.device_present[MIC] = False               # unplugged: nothing to do, reported once
        obs.capturing.pop("Microphone")
        seq = log_hub.last_seq
        assert (await guard.check_and_fix())["Microphone"]["state"] == "missing"
        await guard.check_and_fix()
        assert obs.sets == [] and sum("NOT connected" in e["msg"] for e in log_hub.since(seq)) == 1

        obs.device_present[MIC] = True                # replugged: OBS doesn't reopen it by itself
        assert (await guard.check_and_fix())["Microphone"]["state"] == "ok"
        assert obs.sets[-1] == ("Microphone", MIC)

        # a device OBS can't open even after a switch: retried with backoff, not every pass
        obs.sets.clear()
        obs.capturing.pop("Microphone")
        obs.call = lambda req, **d: obs.sets.append((d["inputName"], d["inputSettings"]["device_id"]))
        for _ in range(4):
            await guard.check_and_fix()
        assert len(obs.sets) == 2, obs.sets            # 1st attempt now, 2nd only after 20 s


def test_guard_reconnects():
    asyncio.run(_guard_flow())


def test_toggle_target_for_default_device():
    s = snap([])
    assert g.toggle_target(MIC, s) == "default"
    assert g.toggle_target("default", s) == BOARD     # through the real name, then back to "default"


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

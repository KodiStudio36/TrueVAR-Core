"""System check (core/system_check): runner, OBS probe against a fake
obs-websocket v5 server (auth, requests, audio meters), RTSP digest login
against a fake camera, OBS log scanning, audio device matching.

    python tests/test_system_check.py      (or pytest)
"""
import asyncio
import base64
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.system_check import framework as fw  # noqa: E402
from core.system_check.checks.audio import similar_device  # noqa: E402
from core.system_check.checks.network import parse_sdp, rtsp_describe  # noqa: E402
from core.system_check.checks.obs import scan_obs_log  # noqa: E402
from core.system_check.obs_probe import OBSProbe, OBSProbeError  # noqa: E402


# ---------------------------------------------------------------------- runner

def test_runner_isolates_crashes_and_timeouts():
    fw.registered_checks()                    # real checks first (registration is idempotent)
    ids = {"t.ok", "t.crash", "t.slow", "t.multi"}
    try:
        @fw.check("t.ok", "System", "fine")
        async def _ok(ctx):
            return fw.ok("all good")

        @fw.check("t.crash", "OBS", "crashes")
        async def _crash(ctx):
            raise RuntimeError("boom")

        @fw.check("t.slow", "Audio", "slow", timeout=0.05)
        async def _slow(ctx):
            await asyncio.sleep(1)

        @fw.check("t.multi", "TrueVAR core", "several")
        async def _multi(ctx):
            return [fw.info("note"), fw.fail("broken", fix="do this")]

        report = asyncio.run(fw.run_system_check(fw.CheckContext(), only=ids))
    finally:
        for i in ids:
            fw._CHECKS.pop(i, None)

    assert report["overall"] == "fail"
    assert report["counts"]["fail"] == 1 and report["counts"]["warn"] == 2, report["counts"]
    titles = [r["title"] for r in report["results"]]
    assert titles[0] == "broken"                      # TrueVAR core first, fail before info
    assert any("crashed" in t for t in titles) and any("did not finish" in t for t in titles)
    text = fw.format_text(report)
    assert "FIX: do this" in text and "[FAIL] broken" in text


# ---------------------------------------------------------------------- fake OBS

class FakeOBS:
    PASSWORD = "secret"

    def __init__(self):
        self.requests = []

    async def handler(self, ws):
        salt, challenge = "s4lt", "ch4ll"
        await ws.send(json.dumps({"op": 0, "d": {"obsWebSocketVersion": "5.5.0", "rpcVersion": 1,
                                                 "authentication": {"salt": salt, "challenge": challenge}}}))
        ident = json.loads(await ws.recv())["d"]
        secret = base64.b64encode(hashlib.sha256((self.PASSWORD + salt).encode()).digest())
        good = base64.b64encode(hashlib.sha256(secret + challenge.encode()).digest()).decode()
        if ident.get("authentication") != good:
            await ws.close(4009, "Authentication failed.")
            return
        assert ident["eventSubscriptions"] & (1 << 16)
        await ws.send(json.dumps({"op": 2, "d": {"negotiatedRpcVersion": 1}}))

        async def meters():
            for level in (0.001, 0.5, 0.2):
                await asyncio.sleep(0.05)
                await ws.send(json.dumps({"op": 5, "d": {"eventType": "InputVolumeMeters", "eventData": {"inputs": [
                    {"inputName": "Microphone", "inputLevelsMul": [[level, level, level], [0, 0, 0]]},
                    {"inputName": "Muted", "inputLevelsMul": [[0, 0, 0.3]]}]}}}))
        task = asyncio.create_task(meters())
        try:
            async for raw in ws:
                d = json.loads(raw)["d"]
                self.requests.append(d["requestType"])
                if d["requestType"] == "GetVersion":
                    resp = {"requestStatus": {"result": True, "code": 100}, "responseData": {"obsVersion": "33.0.1"}}
                else:
                    resp = {"requestStatus": {"result": False, "code": 600, "comment": "No source"}}
                await ws.send(json.dumps({"op": 7, "d": {"requestType": d["requestType"],
                                                         "requestId": d["requestId"], **resp}}))
        except Exception:
            pass
        finally:
            task.cancel()


async def _probe_flow():
    from websockets.asyncio.server import serve
    fake = FakeOBS()
    async with serve(fake.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]

        bad = OBSProbe("127.0.0.1", port, "wrong", timeout=2)
        try:
            await bad.connect()
            raise AssertionError("wrong password accepted")
        except OBSProbeError as exc:
            assert exc.kind == "auth", exc.kind

        p = await OBSProbe("127.0.0.1", port, FakeOBS.PASSWORD, timeout=2).connect()
        assert (await p.call("GetVersion"))["obsVersion"] == "33.0.1"
        assert await p.try_call("GetInputMute", inputName="x") is None
        m = await p.sample_meters(0.4)
        assert abs(m["Microphone"]["input_peak"] - 0.5) < 1e-9, m
        assert m["Microphone"]["channels"][1] == 0
        assert m["Muted"]["peak"] == 0 and m["Muted"]["input_peak"] == 0.3     # muted: signal before the fader
        await p.close()

    try:
        await OBSProbe("127.0.0.1", port, "", timeout=1).connect()
        raise AssertionError("connected to a closed port")
    except OBSProbeError as exc:
        assert exc.kind in ("refused", "timeout"), exc.kind


def test_obs_probe():
    asyncio.run(_probe_flow())


# ---------------------------------------------------------------------- fake camera

SDP = "v=0\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=framerate:25\r\nm=audio 0 RTP/AVP 0\r\n"


async def _rtsp_flow():
    user, pw, realm, nonce = "admin", "TaekwondoVAR", "IP Camera", "abc123"

    async def handle(reader, writer):
        req = (await reader.readuntil(b"\r\n\r\n")).decode()
        cseq = re.search(r"CSeq: (\d+)", req).group(1)
        auth = re.search(r"Authorization: Digest (.+)", req)
        if not auth:
            writer.write(f"RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\n"
                         f'WWW-Authenticate: Digest realm="{realm}", nonce="{nonce}"\r\n\r\n'.encode())
        else:
            p = dict(re.findall(r'(\w+)="?([^",]*)"?', auth.group(1)))
            ha1 = hashlib.md5(f"{user}:{realm}:{pw}".encode()).hexdigest()
            ha2 = hashlib.md5(f"DESCRIBE:{p['uri']}".encode()).hexdigest()
            if p["response"] == hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest():
                writer.write(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nServer: FakeCam\r\n"
                             f"Content-Length: {len(SDP)}\r\n\r\n{SDP}".encode())
            else:
                writer.write(f"RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\n"
                             f'WWW-Authenticate: Digest realm="{realm}", nonce="{nonce}"\r\n\r\n'.encode())
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        r = await rtsp_describe(f"rtsp://{user}:{pw}@127.0.0.1:{port}")
        assert r["code"] == 200 and r["auth"] == "digest" and r["server"] == "FakeCam", r
        sdp = parse_sdp(r["sdp"])
        assert sdp == {"video": True, "codec": "H264", "fps": 25.0, "audio": True}, sdp
        r = await rtsp_describe(f"rtsp://{user}:nope@127.0.0.1:{port}")
        assert r["code"] == 401


def test_rtsp_digest_and_sdp():
    asyncio.run(_rtsp_flow())


# ---------------------------------------------------------------------- OBS log, audio matching

LOG = """\
13:39:41.258: Browser Hardware Acceleration: true
13:39:41.516: Failed to initialize module 'aja.so'
13:39:42.704: pulse-input: An error occurred while getting the source info!
13:39:42.854: pulse-input: An error occurred while getting the source info!
13:39:42.879: MP: Failed to open media: '/x/data/highlights/reels/reel_1.mp4'
13:39:42.880: MP: Failed to open media: '/media/intro.mp4'
13:40:00.000: [obs-gstreamer] Main Camera: Failed to read from shmsrc
13:45:00.000: Output 'adv_stream': Number of skipped frames due to encoding lag: 5 (0.1%)
13:45:01.000: Number of lagged frames due to rendering lag/stalls: 900 (4.5%)
13:46:58.418: [obs-gstreamer] Main Camera: Failed to read from shmsrc
13:46:58.500: something weird failed here
13:47:00.000: ==== Shutting down ==================================================
"""


def test_scan_obs_log():
    found = {f["title"]: f for f in scan_obs_log(LOG, session_ended=True)}
    audio = next(f for t, f in found.items() if t.startswith("An OBS audio source could not open its device"))
    assert audio["count"] == 2 and audio["severity"] == "fail"
    assert "Media file could not be opened: /media/intro.mp4" in found          # highlights reel ignored
    assert not any("reel_1" in t for t in found)
    cam = [f for t, f in found.items() if "lost the camera feed" in t]
    assert len(cam) == 1 and cam[0]["count"] == 1, cam                          # the one at shutdown dropped
    assert "Rendering lag: 4.5 % frames lagged" in found
    assert not any("Encoder lag" in t for t in found)                           # 0.1 % is fine
    other = [f for f in found.values() if f["severity"] == "info"]
    assert other and "something weird" in other[0]["last"]
    running = scan_obs_log(LOG, session_ended=False)
    assert sum(f["count"] for f in running if "lost the camera feed" in f["title"]) == 2


def test_similar_audio_device():
    here = ["alsa_input.pci-0000_05_00.6.analog-stereo",
            "alsa_input.usb-KTMicro_KT_USB_Audio_2025-01-01-0000-0000-0000--00.mono-fallback",
            "alsa_input.usb-MACROSILICON_USB_Video-03.analog-stereo"]
    assert similar_device("alsa_input.usb-KTMicro_KT_USB_Audio_2024-05-20-0000-0000-0000--00.mono-fallback",
                          here) == [here[1]]
    assert similar_device("alsa_input.usb-MACROSILICON_USB_Video-02.analog-stereo", here) == [here[2]]
    assert similar_device("alsa_input.usb-Behringer_UMC202HD-00.analog-stereo", here[:1]) == []   # never the on-board card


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


async def _rtsp_per_connection_nonce_flow():
    """Camera like the 'BC Streaming Media' units: a fresh nonce per TCP connection,
    connection kept open, login only valid on the connection that got the nonce.
    The old check answered on a new connection and reported a WRONG PASSWORD."""
    user, pw, realm = "admin", "TaekwondoVAR", "BC Streaming Media"
    counter = iter(range(10**6))

    async def handle(reader, writer):
        nonce = f"n{next(counter)}"
        try:
            while True:
                req = (await reader.readuntil(b"\r\n\r\n")).decode()
                cseq = re.search(r"CSeq: (\d+)", req).group(1)
                auth = re.search(r"Authorization: Digest (.+)", req)
                ok = False
                if auth:
                    p = dict(re.findall(r'(\w+)="?([^",]*)"?', auth.group(1)))
                    ha1 = hashlib.md5(f"{user}:{realm}:{pw}".encode()).hexdigest()
                    ha2 = hashlib.md5(f"DESCRIBE:{p['uri']}".encode()).hexdigest()
                    ok = p["response"] == hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
                if ok:
                    writer.write(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nContent-Length: {len(SDP)}\r\n\r\n{SDP}".encode())
                else:
                    writer.write(f"RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\n"
                                 f'WWW-Authenticate: Digest realm="{realm}", nonce="{nonce}"\r\n\r\n'.encode())
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        r = await rtsp_describe(f"rtsp://{user}:{pw}@127.0.0.1:{port}")
        assert r["code"] == 200 and r["auth"] == "digest", r
        r = await rtsp_describe(f"rtsp://{user}:nope@127.0.0.1:{port}")
        assert r["code"] == 401


def test_rtsp_digest_nonce_per_connection():
    asyncio.run(_rtsp_per_connection_nonce_flow())


def test_scan_obs_log_feed_reconnected():
    """obs-gstreamer rebuilds its pipeline ~3 s after a drop: that is a reconnect (info),
    only a drop with no restart after it is a lost camera (fail)."""
    back = ("12:03:23.903: [obs-gstreamer] Main Camera: Failed to read from shmsrc\n"
            "12:03:23.903: [obs-gstreamer] Main Camera: Internal data stream error.\n"
            "12:03:26.579: [obs-gstreamer] Main Camera: Pipeline construction is invalid, please add queues.\n")
    r = scan_obs_log(back)
    assert len(r) == 1 and r[0]["severity"] == "info" and "reconnected by itself" in r[0]["title"], r
    gone = back + "12:10:00.000: [obs-gstreamer] Main Camera: Failed to read from shmsrc\n"
    assert any(f["severity"] == "fail" and "lost the camera feed" in f["title"] for f in scan_obs_log(gone))

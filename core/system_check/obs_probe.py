"""Minimal async obs-websocket v5 client for the system check.

Separate from core.adapters.obs_adapter on purpose: it is short-lived, never
disturbs the automation's connection (OBS accepts several clients), and it
subscribes to InputVolumeMeters (which obs-websocket-py does not), so the
check can measure whether audio really arrives.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import math
import uuid
from typing import Callable, Optional

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

EVENT_INPUT_VOLUME_METERS = 1 << 16
AUTH_FAILED_CLOSE_CODE = 4009
_METER_MAX = 8.0          # +18 dBFS: above this a meter value is a glitch, not audio


class OBSProbeError(Exception):
    """kind: refused | auth | timeout | protocol"""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


class OBSRequestError(Exception):
    def __init__(self, request: str, code: int, comment: str):
        super().__init__(f"{request} failed ({code}): {comment}")
        self.code = code
        self.comment = comment


class OBSProbe:
    def __init__(self, host: str, port: int, password: str, timeout: float = 5.0):
        self.host, self.port, self.password, self.timeout = host, int(port), password or "", timeout
        self.ws = None
        self.hello: dict = {}
        self._pending: dict[str, asyncio.Future] = {}
        self._meter_listeners: list[Callable[[list], None]] = []
        self._reader: Optional[asyncio.Task] = None

    async def connect(self) -> "OBSProbe":
        try:
            self.ws = await asyncio.wait_for(
                connect(f"ws://{self.host}:{self.port}", max_size=None, open_timeout=self.timeout,
                        subprotocols=["obswebsocket.json"], ping_interval=None),
                self.timeout + 1)
        except asyncio.TimeoutError:
            raise OBSProbeError("timeout", f"no answer from ws://{self.host}:{self.port} within {self.timeout:.0f} s")
        except OSError as exc:
            raise OBSProbeError("refused", f"nothing listens on {self.host}:{self.port} ({exc.strerror or exc})")
        except Exception as exc:
            raise OBSProbeError("protocol", f"WebSocket handshake failed: {exc}")
        try:
            hello = json.loads(await asyncio.wait_for(self.ws.recv(), self.timeout))
            if hello.get("op") != 0:
                raise OBSProbeError("protocol", f"unexpected first message {hello.get('op')}")
            self.hello = hello["d"]
            ident = {"rpcVersion": 1, "eventSubscriptions": EVENT_INPUT_VOLUME_METERS}
            auth = self.hello.get("authentication")
            if auth:
                secret = base64.b64encode(hashlib.sha256((self.password + auth["salt"]).encode()).digest())
                ident["authentication"] = base64.b64encode(
                    hashlib.sha256(secret + auth["challenge"].encode()).digest()).decode()
            await self.ws.send(json.dumps({"op": 1, "d": ident}))
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), self.timeout))
            if msg.get("op") != 2:
                raise OBSProbeError("protocol", f"unexpected identify answer {msg.get('op')}")
        except ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd else None
            await self.close()
            if code == AUTH_FAILED_CLOSE_CODE:
                raise OBSProbeError("auth", "OBS rejected the WebSocket password")
            raise OBSProbeError("protocol", f"OBS closed the connection (code {code})")
        except asyncio.TimeoutError:
            await self.close()
            raise OBSProbeError("timeout", "OBS WebSocket did not complete the handshake")
        self._reader = asyncio.create_task(self._read_loop())
        return self

    @property
    def authenticated(self) -> bool:
        return bool(self.hello.get("authentication"))

    async def _read_loop(self):
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                op, d = msg.get("op"), msg.get("d", {})
                if op == 7:
                    fut = self._pending.pop(d.get("requestId"), None)
                    if fut and not fut.done():
                        fut.set_result(d)
                elif op == 5 and d.get("eventType") == "InputVolumeMeters":
                    for cb in list(self._meter_listeners):
                        cb(d.get("eventData", {}).get("inputs", []))
        except (ConnectionClosed, asyncio.CancelledError):
            pass
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(OBSProbeError("protocol", "OBS connection closed"))
            self._pending.clear()

    async def call(self, request_type: str, **data) -> dict:
        if self.ws is None:
            raise OBSProbeError("protocol", "not connected")
        rid = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self.ws.send(json.dumps({"op": 6, "d": {"requestType": request_type, "requestId": rid,
                                                        "requestData": data}}))
        resp = await asyncio.wait_for(fut, self.timeout)
        st = resp.get("requestStatus", {})
        if not st.get("result"):
            raise OBSRequestError(request_type, st.get("code", 0), st.get("comment", ""))
        return resp.get("responseData") or {}

    async def try_call(self, request_type: str, **data) -> Optional[dict]:
        try:
            return await self.call(request_type, **data)
        except Exception:
            return None

    async def sample_meters(self, seconds: float) -> dict[str, dict]:
        """Loudest level of every audio input over `seconds`:
        {name: {"input_peak": mul (before volume/mute), "peak": mul (after),
                "channels": [input_peak per channel], "samples": n}}"""
        agg: dict[str, dict] = {}

        def on_meters(inputs: list):
            for i in inputs:
                levels = i.get("inputLevelsMul") or []
                a = agg.setdefault(i.get("inputName"), {"input_peak": 0.0, "peak": 0.0,
                                                        "channels": [0.0] * len(levels), "samples": 0})
                a["samples"] += 1
                if len(a["channels"]) < len(levels):
                    a["channels"] += [0.0] * (len(levels) - len(a["channels"]))
                for ch, lv in enumerate(levels):
                    # OBS sometimes sends garbage right after an audio device restarts
                    # (e.g. 3e32 = "+650 dB"): not a level, so it must not read as clipping.
                    if len(lv) >= 3 and all(math.isfinite(x) and 0.0 <= x <= _METER_MAX for x in lv[:3]):
                        a["peak"] = max(a["peak"], lv[1])
                        a["input_peak"] = max(a["input_peak"], lv[2])
                        a["channels"][ch] = max(a["channels"][ch], lv[2])

        self._meter_listeners.append(on_meters)
        try:
            await asyncio.sleep(seconds)
        finally:
            self._meter_listeners.remove(on_meters)
        return agg

    async def screenshot_stats(self, source: str, width: int = 96, height: int = 54) -> Optional[dict]:
        """Brightness / contrast / transparency of a source's current frame
        (None if OBS can't render it). `pixels` is kept for frame comparison."""
        try:
            d = await self.call("GetSourceScreenshot", sourceName=source, imageFormat="png",
                                imageWidth=width, imageHeight=height)
        except Exception:
            return None
        try:
            from PIL import Image, ImageStat
            raw = base64.b64decode(d["imageData"].split(",", 1)[1])
            img = Image.open(io.BytesIO(raw)).convert("RGBA")
            alpha = ImageStat.Stat(img.getchannel("A")).mean[0]
            gray = img.convert("L")
            st = ImageStat.Stat(gray)
            return {"mean": st.mean[0], "std": st.stddev[0], "alpha": alpha, "pixels": list(gray.getdata())}
        except Exception:
            return None

    async def close(self):
        if self._reader:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):
                pass
            self._reader = None
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None

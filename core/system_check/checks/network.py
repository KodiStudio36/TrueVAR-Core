"""Network & cameras: cables (link, speed, errors, flapping), the camera
subnet, every IP camera (ping, ARP, RTSP login + stream description),
internet / Firebase / YouTube ingest, scoreboard UDP data."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import socket
import time
from pathlib import Path
from urllib.parse import urlparse

from core.system_check.framework import check, fail, info, ok, skip, warn
from core.system_check.util import read, run

CAT = "Network & cameras"
SYS_NET = Path("/sys/class/net")


# ---------------------------------------------------------------------- helpers

def _wired_interfaces() -> list[dict]:
    from core.adapters.system_network_adapter import SystemNetworkAdapter
    return SystemNetworkAdapter.ethernet_interfaces()


def _stat(iface: str, name: str) -> int:
    v = read(SYS_NET / iface / "statistics" / name)
    try:
        return int(v) if v is not None else 0
    except ValueError:
        return 0


def local_ipv4() -> list[tuple[str, ipaddress.IPv4Interface]]:
    """(interface, address/prefix) for every IPv4 address of this machine (no loopback)."""
    import json
    import subprocess
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr", "show"], capture_output=True, text=True, timeout=2).stdout
        data = json.loads(out or "[]")
    except Exception:
        return []
    res = []
    for iface in data:
        for a in iface.get("addr_info", []):
            if a.get("family") == "inet" and not a["local"].startswith("127."):
                res.append((iface["ifname"], ipaddress.IPv4Interface(f"{a['local']}/{a['prefixlen']}")))
    return res


async def ping(host: str, count: int = 3) -> dict:
    rc, out, _ = await run(["ping", "-c", str(count), "-i", "0.2", "-W", "1", host], timeout=count + 3)
    loss = re.search(r"([\d.]+)% packet loss", out)
    rtt = re.search(r"= [\d.]+/([\d.]+)/([\d.]+)", out)
    return {"ok": rc == 0, "loss": float(loss.group(1)) if loss else 100.0,
            "avg_ms": float(rtt.group(1)) if rtt else None, "max_ms": float(rtt.group(2)) if rtt else None}


async def arp_state(host: str) -> str | None:
    rc, out, _ = await run(["ip", "neigh", "show", host], timeout=2)
    parts = out.split()
    return parts[-1] if rc == 0 and parts else None


async def tcp_open(host: str, port: int, timeout: float = 2.0) -> bool | str:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        w.close()
        return True
    except asyncio.TimeoutError:
        return "timeout"
    except ConnectionRefusedError:
        return "refused"
    except OSError as exc:
        return exc.strerror or str(exc)


def _md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


def _auth_params(header: str) -> dict:
    return {k.lower(): v for k, v in re.findall(r'(\w+)="?([^",]*)"?', header)}


async def _rtsp_exchange(reader, writer, lines: list[str], timeout) -> tuple[int, str, dict, str]:
    """One request/response on an open connection."""
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
    await writer.drain()
    status_line = (await asyncio.wait_for(reader.readline(), timeout)).decode(errors="replace").strip()
    if not status_line:
        raise ConnectionResetError("camera closed the connection")
    headers: dict[str, list[str]] = {}
    while True:
        line = (await asyncio.wait_for(reader.readline(), timeout)).decode(errors="replace").strip()
        if not line:
            break
        k, _, v = line.partition(":")
        headers.setdefault(k.strip().lower(), []).append(v.strip())
    body = ""
    n = int((headers.get("content-length") or ["0"])[0] or 0)
    if n:
        body = (await asyncio.wait_for(reader.readexactly(n), timeout)).decode(errors="replace")
    parts = status_line.split(" ", 2)
    code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    return code, status_line, headers, body


async def _rtsp_request(host, port, lines: list[str], timeout) -> tuple[int, str, dict, str]:
    """One request on a fresh connection."""
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    try:
        return await _rtsp_exchange(reader, writer, lines, timeout)
    finally:
        writer.close()


async def rtsp_describe(url: str, timeout: float = 3.0) -> dict:
    """DESCRIBE with (digest or basic) login, like GStreamer's rtspsrc does:
    the login is sent on the SAME connection as the challenge. Many cameras
    (e.g. "BC Streaming Media" servers) tie the digest nonce to the connection,
    so answering it on a new one gets 401 although the password is right.
    Returns {"code", "status", "server", "sdp", "auth"}."""
    u = urlparse(url)
    host, port = u.hostname, u.port or 554
    uri = f"rtsp://{host}:{port}{u.path or ''}"
    base = [f"DESCRIBE {uri} RTSP/1.0", "Accept: application/sdp", "User-Agent: TrueVAR-SystemCheck"]
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    try:
        return await _rtsp_describe_on(reader, writer, host, port, u, uri, base, timeout)
    finally:
        writer.close()


async def _rtsp_describe_on(reader, writer, host, port, u, uri, base, timeout) -> dict:
    code, status, headers, body = await _rtsp_exchange(reader, writer, base + ["CSeq: 1"], timeout)
    used = None
    if code == 401 and u.username is not None:
        challenges = headers.get("www-authenticate", [])
        digest = next((c for c in challenges if c.lower().startswith("digest")), None)
        user, pw = u.username, u.password or ""
        if digest:
            p = _auth_params(digest)
            ha1, ha2 = _md5(f"{user}:{p.get('realm', '')}:{pw}"), _md5(f"DESCRIBE:{uri}")
            if "auth" in p.get("qop", ""):
                cnonce, nc = "0a4f113b", "00000001"
                resp = _md5(f"{ha1}:{p['nonce']}:{nc}:{cnonce}:auth:{ha2}")
                auth = (f'Digest username="{user}", realm="{p.get("realm", "")}", nonce="{p.get("nonce", "")}", '
                        f'uri="{uri}", response="{resp}", qop=auth, nc={nc}, cnonce="{cnonce}"')
            else:
                resp = _md5(f"{ha1}:{p.get('nonce', '')}:{ha2}")
                auth = (f'Digest username="{user}", realm="{p.get("realm", "")}", nonce="{p.get("nonce", "")}", '
                        f'uri="{uri}", response="{resp}"')
            used = "digest"
        else:
            import base64
            auth = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
            used = "basic"
        login = base + ["CSeq: 2", f"Authorization: {auth}"]
        try:
            code, status, headers, body = await _rtsp_exchange(reader, writer, login, timeout)
        except (ConnectionError, asyncio.IncompleteReadError):
            # camera hangs up after the 401: answer on a new connection instead
            code, status, headers, body = await _rtsp_request(host, port, login, timeout)
    return {"code": code, "status": status, "server": (headers.get("server") or [""])[0], "sdp": body, "auth": used}


def parse_sdp(sdp: str) -> dict:
    out = {"video": False, "codec": None, "fps": None, "audio": False}
    media = None
    for line in sdp.splitlines():
        line = line.strip()
        if line.startswith("m="):
            media = line[2:].split()[0]
            out[media] = True if media in ("video", "audio") else out.get(media)
        elif media == "video" and line.startswith("a=rtpmap:") and not out["codec"]:
            m = re.match(r"a=rtpmap:\d+ ([\w-]+)/", line)
            out["codec"] = m.group(1) if m else None
        elif media == "video" and line.startswith("a=framerate:"):
            try:
                out["fps"] = float(line.split(":", 1)[1])
            except ValueError:
                pass
    return out


# ---------------------------------------------------------------------- checks

@check("net.interfaces", CAT, "Network cables (wired interfaces)")
async def interfaces(ctx):
    ifaces = _wired_interfaces()
    if not ifaces:
        return fail("No wired network interface found",
                    "The cameras and the scoreboard PC are connected by Ethernet.",
                    "Plug in the USB-Ethernet adapter / check the network card.")
    before = {i["interface"]: {k: _stat(i["interface"], k) for k in ("rx_errors", "rx_crc_errors", "rx_packets")}
              for i in ifaces}
    await asyncio.sleep(2.0)
    out = []
    for i in ifaces:
        n = i["interface"]
        ips = ", ".join(i["ipv4"]) or "no IPv4"
        if not i["link_up"]:
            out.append(fail(f"{n}: NO CABLE / no link", f"Addresses: {ips}",
                            "Plug the Ethernet cable in (both ends), check the switch / PoE injector has power "
                            "and its port LED is lit."))
            continue
        speed = read(SYS_NET / n / "speed")
        duplex = read(SYS_NET / n / "duplex")
        flaps = int(read(SYS_NET / n / "carrier_changes") or 0)
        crc = _stat(n, "rx_crc_errors")
        d_err = _stat(n, "rx_errors") - before[n]["rx_errors"]
        d_crc = _stat(n, "rx_crc_errors") - before[n]["rx_crc_errors"]
        d_pkts = _stat(n, "rx_packets") - before[n]["rx_packets"]
        detail = f"{speed or '?'} Mb/s {duplex or ''}, {ips}, {d_pkts / 2:.0f} packets/s in"
        if d_err or d_crc:
            out.append(fail(f"{n}: receive errors RIGHT NOW ({d_err} errors, {d_crc} CRC in 2 s)", detail,
                            "Damaged cable or connector: replace the cable / try another switch port."))
        elif speed and speed.isdigit() and int(speed) <= 10:
            out.append(fail(f"{n}: link only {speed} Mb/s", detail,
                            "Broken cable pair or bad connector — replace the cable."))
        elif duplex == "half":
            out.append(warn(f"{n}: half duplex", detail, "Bad cable or misconfigured switch port."))
        elif flaps > 8:
            out.append(warn(f"{n}: link went down/up {flaps // 2} times since boot", detail + f", {crc} CRC errors total",
                            "Loose connector or failing cable / switch: reseat both ends."))
        elif crc > 100:
            out.append(warn(f"{n}: {crc} CRC errors since boot (none right now)", detail,
                            "The cable was bad at some point — reseat or replace it if it repeats."))
        else:
            out.append(ok(f"{n}: link up", detail))
    return out


@check("net.camera_subnet", CAT, "Camera network address")
async def camera_subnet(ctx):
    cam = ctx.settings("gstreamer")
    if cam is None:
        return skip("Camera settings unavailable")
    try:
        want = ipaddress.IPv4Interface(cam.network_ip)
    except ValueError:
        return fail(f"GStreamer setting network_ip '{cam.network_ip}' is not an IP/prefix")
    addrs = local_ipv4()
    in_net = [(n, a) for n, a in addrs if a.network == want.network]
    if not in_net:
        have = ", ".join(f"{n} {a}" for n, a in addrs) or "none"
        return fail(f"This PC has no address in the camera network {want.network}",
                    f"Expected {want} on the camera interface. Current addresses: {have}",
                    "The camera Ethernet cable is unplugged, or the NetworkManager connection for the cameras "
                    f"is not active: nmcli connection up <camera-connection> (address {want}).")
    exact = [n for n, a in in_net if a.ip == want.ip]
    if not exact:
        # At a venue with its own router the configured address is the router itself
        # (default gateway), so this PC can't have it: being on the network is all that counts.
        _, routes, _ = await run(["ip", "-4", "route", "show", "default", "dev", in_net[0][0]], timeout=3)
        gw = re.search(r"default via (\S+)", routes)
        if gw and gw.group(1) == str(want.ip):
            return ok(f"Camera network {want.network} on {in_net[0][0]} ({in_net[0][1].ip})",
                      f"{want.ip} (the network_ip setting) is this network's router, so the PC got "
                      f"{in_net[0][1].ip} from it. The TkStrike must send the scoreboard to {in_net[0][1].ip}.")
        return warn(f"Camera network present but this PC is {in_net[0][1]}, settings say {want}",
                    "Cameras may still work; the TkStrike/cameras could be configured to the expected address.")
    return ok(f"Camera network {want} on {exact[0]}")


@check("net.cameras", CAT, "IP cameras", timeout=25)
async def cameras(ctx):
    cam = ctx.settings("gstreamer")
    if cam is None:
        return skip("Camera settings unavailable")
    if not cam.camera_ips:
        return warn("No IP cameras configured", "GStreamer Core Plugin → camera_ips is empty.")
    from plugins.core.gstreamer_core.settings import camera_rtsp_url

    try:
        cam_net = ipaddress.IPv4Interface(cam.network_ip).network
        no_net = not any(a.network == cam_net for _, a in local_ipv4())
    except ValueError:
        no_net = False

    async def one(idx: int, entry: str):
        url = camera_rtsp_url(entry)
        host = urlparse(url).hostname
        label = f"Camera {idx} ({host})"
        p = await ping(host)
        port = await tcp_open(host, urlparse(url).port or 554)
        if port is not True:
            if not p["ok"]:
                state = await arp_state(host)
                why = ("nothing answers on the network at all" if state in (None, "FAILED", "INCOMPLETE")
                       else f"ARP {state}")
                if no_net and ipaddress.IPv4Address(host) in cam_net:
                    return fail(f"{label}: NOT REACHABLE — this PC is not on the camera network",
                                f"ping: {p['loss']:.0f}% loss. Cause: see 'Camera network address' / 'Network cables'.",
                                "Fix the camera network first (cable into the camera switch, connection active).")
                return fail(f"{label}: NOT REACHABLE — {why}",
                            f"ping: {p['loss']:.0f}% loss; RTSP port: {port}",
                            "Camera unplugged or without power (PoE switch / injector), wrong IP on the camera, "
                            "or its cable goes to another switch.")
            return fail(f"{label}: answers ping but RTSP port is {port}",
                        f"ping {p['avg_ms']} ms",
                        "The camera is still booting (wait 1 min), or a different device has this IP.")
        try:
            r = await rtsp_describe(url)
        except Exception as exc:
            return fail(f"{label}: RTSP request failed ({type(exc).__name__}: {exc})",
                        "", "Reboot the camera (unplug its PoE cable for 10 s).")
        lat = f"ping {p['avg_ms']} ms (max {p['max_ms']})" if p["avg_ms"] is not None else "ping blocked"
        if r["code"] == 401:
            return fail(f"{label}: WRONG CAMERA PASSWORD (RTSP 401)", f"{lat}; server {r['server']}",
                        "The camera's admin password is not the TrueVAR one: set it in the camera web UI "
                        f"(http://{host}) or factory-reset the camera.")
        if r["code"] == 404:
            return fail(f"{label}: stream path not found (RTSP 404)", lat,
                        "Wrong stream path for this camera model.")
        if r["code"] != 200:
            return fail(f"{label}: camera answered '{r['status']}'", lat, "Reboot the camera.")
        sdp = parse_sdp(r["sdp"])
        fps_txt = f" @ {sdp['fps']:g} fps" if sdp["fps"] else ""
        detail = (f"{lat}, {p['loss']:.0f}% loss; stream {sdp['codec'] or '?'}{fps_txt}"
                  f"{', with audio' if sdp['audio'] else ''}; {r['server'] or 'unknown server'}")
        if not sdp["video"]:
            return fail(f"{label}: RTSP stream has no video track", detail, "Check the camera's stream settings.")
        if sdp["codec"] and sdp["codec"].upper() != "H264":
            return fail(f"{label}: camera sends {sdp['codec']}, the pipeline needs H264", detail,
                        "Camera web UI → Video → encoding: H.264 (not H.265 / MJPEG).")
        if sdp["fps"] and abs(sdp["fps"] - 30) > 0.5:
            return warn(f"{label}: camera runs at {sdp['fps']:g} fps (pipeline expects 30)", detail,
                        "Camera web UI → Video → frame rate 30 (else juddery replay / stream).")
        if p["loss"] > 0 or (p["max_ms"] or 0) > 20:
            return warn(f"{label}: reachable but unstable network ({p['loss']:.0f}% loss, max {p['max_ms']} ms)",
                        detail, "Bad cable or overloaded switch on the camera line.")
        return ok(f"{label}: online, login OK", detail)

    if cam.debug:
        pre = [fail("GStreamer DEBUG mode is ON — the stream shows TEST PATTERNS, not the cameras",
                    "GStreamer Core Plugin → debug = true (videotestsrc instead of real cameras).",
                    "Turn 'debug' off in GStreamer Core Plugin settings (the pipeline rebuilds).")]
    else:
        pre = []
    return pre + list(await asyncio.gather(*(one(i, e) for i, e in enumerate(cam.camera_ips, start=1))))


async def _resolve(host: str, timeout: float = 3.0):
    loop = asyncio.get_running_loop()
    return await asyncio.wait_for(loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM), timeout)


@check("net.internet", CAT, "Internet, Firebase, YouTube")
async def internet(ctx):
    out = []
    dns_ok = True
    t0 = time.monotonic()
    raw = await tcp_open("1.1.1.1", 53) is True or await tcp_open("8.8.8.8", 53) is True
    try:
        await _resolve("firestore.googleapis.com")
    except Exception as exc:
        dns_ok = False
        dns_err = str(exc) or type(exc).__name__
    offline = ctx.booted and ctx.core_context.get("tournament") is None
    level = info if offline else fail
    if not raw and not dns_ok:
        return level("NO INTERNET", "No route to 1.1.1.1 / 8.8.8.8 and DNS does not resolve.",
                     "Plug in the internet cable / connect Wi-Fi; the livestream, Firebase sync and "
                     "the tournament data need it.")
    if not dns_ok:
        return level("Internet reachable but DNS does not work", dns_err,
                      "Set a DNS server: nmcli connection modify <conn> ipv4.dns 1.1.1.1 && nmcli connection up <conn>")
    fb = await tcp_open("firestore.googleapis.com", 443, 3)
    out.append(ok(f"Internet OK ({(time.monotonic() - t0) * 1000:.0f} ms)") if fb is True
               else level(f"Firebase (firestore.googleapis.com:443) not reachable: {fb}",
                          "", "A firewall / captive portal blocks HTTPS — log in to the venue Wi-Fi portal."))
    stream = ctx.uses("LivestreamCorePlugin")
    if stream is not False:
        yt = await tcp_open("a.rtmp.youtube.com", 1935, 3)
        if yt is True:
            out.append(ok("YouTube ingest (a.rtmp.youtube.com:1935) reachable"))
        else:
            out.append((fail if stream else warn)(
                f"YouTube ingest a.rtmp.youtube.com:1935 not reachable: {yt}",
                "OBS can't start the stream.",
                "The venue network blocks port 1935 (RTMP): use another uplink (phone hotspot / 4G router)."))
    return out


LISTENERS = ("TkStrikeListenerUniversalPlugin", "TkStrikeListenerGen3Plugin", "TkStrikeListenerGen2Plugin")


def _last_udp_packet():
    from core.log_hub import log_hub
    for e in reversed(log_hub.since(0, limit=5000)):
        if e["source"] == "udp" and e["level"] != "error" and e["msg"].startswith("["):
            return e
    return None


@check("net.scoreboard_udp", CAT, "Scoreboard data (TkStrike UDP)")
async def scoreboard_udp(ctx):
    plugin = next((ctx.plugin(c) for c in LISTENERS if ctx.plugin(c)), None)
    s = ctx.settings("listener")
    port = s.bind_port if s else 9998
    my_ips = ", ".join(str(a.ip) for _, a in local_ipv4()) or "none"
    if plugin is None:
        if ctx.booted:
            return skip("No scoreboard listener in this setup")
        rc, out, _ = await run(["ss", "-lunpH", f"sport = :{port}"], timeout=2)
        if out.strip():
            return warn(f"UDP port {port} is already taken by another program",
                        out.strip()[:300], "Close that program, or the TkStrike listener can't start.")
        return info(f"Scoreboard listener not running (core not booted); UDP {port} is free")
    listener = getattr(plugin, "listener", None)
    if listener is None or getattr(listener, "transport", None) is None:
        return fail(f"Scoreboard listener is NOT listening on UDP {port}",
                    "The port could not be bound (another program uses it?) — see the UDP log lines.",
                    "Restart the listener plugin from the dashboard.")
    last = _last_udp_packet()
    targets = f"This PC's addresses (TkStrike must send to one of them, port {port}): {my_ips}"
    if last is None:
        return warn("NO scoreboard data received yet", targets,
                    "Normal before the TkStrike PC is on. Otherwise: is the TkStrike PC on the same network "
                    "(cable!), and is its UDP output target set to this PC's IP and port?")
    age = time.time() - last["ts"]
    sender = last["msg"][1:last["msg"].find("]")]
    if age > 600:
        return warn(f"Last scoreboard packet {age / 60:.0f} min ago (from {sender})", targets,
                    "Normal between sessions; during a fight the TkStrike sends constantly → check its cable / app.")
    return ok(f"Scoreboard data arriving from {sender} (last packet {age:.0f} s ago)", targets)

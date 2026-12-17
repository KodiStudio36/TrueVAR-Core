"""Small helpers shared by the checks (commands, files, OBS config on disk)."""
from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
from pathlib import Path
from typing import Optional

OBS_DIR = Path.home() / ".config" / "obs-studio"


async def run(cmd: list[str], timeout: float = 5.0, env: dict | None = None) -> tuple[int, str, str]:
    """(returncode, stdout, stderr). 127 = command not installed, -1 = timed out."""
    if shutil.which(cmd[0]) is None:
        return 127, "", f"{cmd[0]} is not installed"
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, **(env or {})})
    except OSError as exc:
        return 127, "", str(exc)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return -1, "", f"timed out after {timeout:.0f} s"
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


def read(path) -> Optional[str]:
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return None


def gb(n_bytes: float) -> str:
    return f"{n_bytes / 1e9:.1f} GB"


def db(mul: float) -> float:
    return 20 * math.log10(mul) if mul and mul > 0 else float("-inf")


def fmt_db(v: float) -> str:
    return "-inf dB" if v == float("-inf") else f"{v:.1f} dB"


def pids_of(comm: str) -> list[int]:
    out = []
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                if Path(f"/proc/{entry}/comm").read_text().strip() == comm:
                    out.append(int(entry))
            except OSError:
                pass
    return out


def process_age_s(pid: int) -> Optional[float]:
    try:
        ticks = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
        uptime = float(Path("/proc/uptime").read_text().split()[0])
        return uptime - ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


# ---------------------------------------------------------------------- OBS config on disk

def parse_ini(path: Path) -> dict[str, dict[str, str]]:
    data: dict[str, dict[str, str]] = {}
    section = None
    text = read(path)
    if text is None:
        return data
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1]
            data.setdefault(section, {})
        elif section and "=" in s:
            k, v = s.split("=", 1)
            data[section][k.strip()] = v.strip()
    return data


def obs_user_ini() -> dict:
    """OBS 31+: user.ini, older: global.ini (both merged, user.ini wins)."""
    merged: dict[str, dict] = {}
    for name in ("global.ini", "user.ini"):
        for sec, kv in parse_ini(OBS_DIR / name).items():
            merged.setdefault(sec, {}).update(kv)
    return merged


def obs_profile_dir(profile_dir_name: str | None = None) -> Optional[Path]:
    if profile_dir_name is None:
        profile_dir_name = obs_user_ini().get("Basic", {}).get("ProfileDir")
    if not profile_dir_name:
        return None
    p = OBS_DIR / "basic" / "profiles" / profile_dir_name
    return p if p.exists() else None


def obs_collection_file(collection_name: str | None = None) -> Optional[Path]:
    """Scene collection JSON by its display name (default: the one OBS starts with)."""
    scenes = OBS_DIR / "basic" / "scenes"
    if collection_name is None:
        f = obs_user_ini().get("Basic", {}).get("SceneCollectionFile")
        return scenes / f if f and (scenes / f).exists() else None
    for f in sorted(scenes.glob("*.json")):
        try:
            if json.loads(f.read_text(errors="replace")).get("name") == collection_name:
                return f
        except (OSError, ValueError):
            continue
    return None


def load_json(path: Path) -> Optional[dict]:
    try:
        return json.loads(Path(path).read_text(errors="replace"))
    except (OSError, ValueError):
        return None


def obs_latest_log() -> Optional[Path]:
    logs = OBS_DIR / "logs"
    try:
        files = [f for f in logs.iterdir() if f.is_file() and f.suffix == ".txt"]
    except OSError:
        return None
    return max(files, key=lambda f: f.stat().st_mtime) if files else None


def nvidia_present() -> bool:
    return Path("/proc/driver/nvidia/version").exists() or Path("/dev/nvidia0").exists()

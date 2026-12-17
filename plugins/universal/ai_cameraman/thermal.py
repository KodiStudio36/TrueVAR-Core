"""CPU package temperature + a tiny hysteresis governor for the detection rate."""
from __future__ import annotations

import os
import time
from collections import deque
from pathlib import Path
from typing import Optional


def find_package_temp() -> Optional[Path]:
    """Path of the CPU package temperature (millidegrees C), or None.
    Intel: coretemp "Package id 0".  AMD: k10temp / zenpower "Tctl" (or "Tdie")."""
    hwmon = Path("/sys/class/hwmon")
    preferred = {"coretemp": ("Package",), "k10temp": ("Tctl", "Tdie"), "zenpower": ("Tdie", "Tctl")}
    for hw in sorted(hwmon.glob("hwmon*")):
        try:
            name = (hw / "name").read_text().strip()
            if name not in preferred:
                continue
            for want in preferred[name]:
                for label in sorted(hw.glob("temp*_label")):
                    if label.read_text().strip().startswith(want):
                        return label.with_name(label.name.replace("_label", "_input"))
            if (hw / "temp1_input").exists():
                return hw / "temp1_input"
        except OSError:
            continue
    for tz in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
        try:
            if (tz / "type").read_text().strip() in ("x86_pkg_temp", "k10temp"):
                return tz / "temp"
        except OSError:
            continue
    return None


def efficiency_cores() -> Optional[set[int]]:
    """E-cores on Intel hybrid CPUs (cpu_atom PMU), intersected with what we may use."""
    p = Path("/sys/devices/cpu_atom/cpus")
    try:
        cores = parse_cpu_list(p.read_text())
    except OSError:
        return None
    cores &= os.sched_getaffinity(0)
    return cores or None


def parse_cpu_list(text: str) -> set[int]:
    out: set[int] = set()
    for part in text.strip().split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    return out


class ThermalGovernor:
    """scale = 1.0 / 0.5 / 0.25 of the configured detection rate.

    Steps down when package temp >= hot, back up when <= cool, at most one
    step per `settle` seconds so it doesn't oscillate.

    Decides on the MEAN of the last `window` seconds: a laptop package sensor
    jumps 60 <-> 92 C from one second to the next (turbo bursts), and acting on
    single readings flapped the rate ~5x a minute, blinding the tracker while
    barely changing the heat (the detector is ~2 niced E-cores).
    """

    STEPS = (1.0, 0.5, 0.25)

    def __init__(self, hot_c: float, cool_c: float, period: float = 1.0, settle: float = 10.0,
                 window: float = 20.0):
        self.hot, self.cool = hot_c, cool_c
        self.period, self.settle = period, settle
        self._readings: deque = deque(maxlen=max(1, int(round(window / period))))
        self.path = find_package_temp()
        self.level = 0
        self.temp_c: Optional[float] = None
        self._next_read = 0.0
        self._last_change = 0.0

    @property
    def scale(self) -> float:
        return self.STEPS[self.level]

    def poll(self) -> bool:
        """Cheap; call often. Returns True when the scale changed."""
        now = time.monotonic()
        if self.path is None or now < self._next_read:
            return False
        self._next_read = now + self.period
        try:
            self._readings.append(int(self.path.read_text()) / 1000.0)
        except (OSError, ValueError):
            return False
        self.temp_c = sum(self._readings) / len(self._readings)
        if len(self._readings) < self._readings.maxlen and self.temp_c < 98.0:
            return False                                       # still filling the window
        if now - self._last_change < self.settle:
            return False
        if self.temp_c >= self.hot and self.level < len(self.STEPS) - 1:
            self.level += 1
        elif self.temp_c <= self.cool and self.level > 0:
            self.level -= 1
        else:
            return False
        self._last_change = now
        return True
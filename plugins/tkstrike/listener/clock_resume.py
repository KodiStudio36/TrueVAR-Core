"""Fight-clock resume detection for the Gen2 / Gen3 listeners.

Their packets only carry the clock value (the Universal listener has explicit
start/stop flags and emits PAUSE / RESUME itself). Here a resume is: the
clock ticks down again after it stood still for more than PAUSE_S.
"Stood still" compares wall time with clock time since the last tick, so a
lost UDP packet (clock jumps 2 s in 2 s) is not mistaken for a pause.
"""
import re
import time
from typing import Callable, Optional


def clock_seconds(value: str) -> Optional[float]:
    """'1:59' -> 119, '59' -> 59, '9.8' -> 9.8; None when unreadable."""
    value = (value or "").strip()
    m = re.fullmatch(r"(\d+):(\d{1,2}(?:\.\d+)?)", value)
    try:
        if m:
            return int(m.group(1)) * 60 + float(m.group(2))
        return float(value)
    except ValueError:
        return None


class ClockResumeDetector:
    PAUSE_S = 2.0        # clock stood still at least this long = it was paused
    MAX_TICK_S = 1.05    # one packet-to-packet step of a running clock

    def __init__(self, now: Callable[[], float] = time.monotonic):
        self._now = now
        self.reset()

    def reset(self) -> None:
        """New round: its first ticks are a round start, not a resume."""
        self._prev: Optional[float] = None                    # last clock value
        self._last_tick: Optional[tuple[float, float]] = None  # (value, time)

    def feed(self, value: str) -> bool:
        """Fight-clock value from a clk packet. True = clock resumed."""
        secs = clock_seconds(value)
        if secs is None:
            return False
        prev, self._prev = self._prev, secs
        if prev is None or not 0 < prev - secs <= self.MAX_TICK_S:
            return False                                     # not ticking down
        now = self._now()
        last, self._last_tick = self._last_tick, (secs, now)
        if last is None:
            return False
        stood_still = (now - last[1]) - (last[0] - secs)     # wall time minus clock time
        return stood_still > self.PAUSE_S

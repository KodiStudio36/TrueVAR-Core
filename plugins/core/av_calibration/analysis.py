"""Finds the calibration pattern (phone screen flash + beep, same instant) in
an OBS recording and measures how much later the picture shows it than the
sound: the audio sync offset to add.

The pattern is irregular on purpose (PATTERN_MS): shifted against itself it
matches only at one place, so even a delay longer than the gap between two
pulses can't be mistaken for the neighbouring pulse.

    audio  bandpass around TONE_HZ → envelope (1 ms) → pattern correlation
           → each beep's onset (50 % of its rise) → median
    video  32x18 grey thumbnails → the cells where the phone is (they follow
           the pattern) → each flash's onset (50 % crossing, interpolated
           between frames) → median
    delay  video start − audio start  (> 0: the picture is late)

Pure numpy + ffmpeg/ffprobe (subprocess); no GStreamer / OBS needed.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass, field
from typing import Optional

import numpy as np

# The phone app plays exactly this (TrueVAR PE: calibration page) — the app
# sends its pattern with every request, these are only the defaults.
# Irregular: shifted against itself at most 2 pulses line up, so there is
# one clear match. The 8 pulses fall at 8 different eighths of a frame (at
# 30 and at 25 fps): the camera samples every sub-frame phase, so averaging
# the flashes measures the delay finer than one frame.
PATTERN_MS = [0, 712, 1583, 2437, 3058, 3808, 4454, 5429]
FLASH_MS = 133          # 4 frames at 30 fps
TONE_HZ = 3000
TONE_MS = 50

AUDIO_RATE = 16000
GRID_W, GRID_H = 32, 18


class AnalysisError(RuntimeError):
    pass


@dataclass
class TrackResult:
    found: bool
    start_s: Optional[float] = None          # pattern start in the file timeline
    pulses: int = 0                          # pulses whose onset agrees with the median
    total: int = 0
    spread_ms: Optional[float] = None        # max |onset − median| of the agreeing pulses
    contrast: float = 0.0                    # how clearly the pattern stands out (>= 3 good)
    onsets_ms: list = field(default_factory=list)   # per pulse, relative to the median (None = missed)
    problem: str = ""


@dataclass
class Measurement:
    delay_ms: Optional[float]                # + : picture later than sound → delay the audio more
    quality: str                             # good | fair | failed
    audio: TrackResult
    video: TrackResult
    message: str

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------- decoding

def _probe(path: str) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
                         capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise AnalysisError(f"ffprobe can't read {path}: {out.stderr.strip()[:300]}")
    return json.loads(out.stdout)


def _start(stream: dict) -> float:
    try:
        return float(stream.get("start_time") or 0.0)
    except ValueError:
        return 0.0


def _rate(stream: dict) -> float:
    for key in ("avg_frame_rate", "r_frame_rate"):
        num, _, den = (stream.get(key) or "0/1").partition("/")
        try:
            if float(den or 1) and float(num) / float(den or 1) > 1:
                return float(num) / float(den or 1)
        except ValueError:
            continue
    return 30.0


def decode_audio(path: str, tone_hz: float = TONE_HZ) -> np.ndarray:
    """Mono, band-passed around the beep, AUDIO_RATE Hz."""
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-map", "0:a:0", "-ac", "1", "-ar", str(AUDIO_RATE),
           "-af", f"highpass=f={tone_hz * 0.75:.0f},lowpass=f={tone_hz * 1.3:.0f}", "-f", "f32le", "-"]
    out = subprocess.run(cmd, capture_output=True, timeout=120)
    if out.returncode != 0:
        raise AnalysisError(f"no audio track to analyze: {out.stderr.decode(errors='replace').strip()[:300]}")
    return np.frombuffer(out.stdout, dtype=np.float32)


def decode_video(path: str) -> np.ndarray:
    """(frames, GRID_H, GRID_W) grey thumbnails, one per frame (no duplication)."""
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-map", "0:v:0", "-fps_mode", "passthrough",
           "-vf", f"scale={GRID_W}:{GRID_H}:flags=area,format=gray", "-f", "rawvideo", "-"]
    out = subprocess.run(cmd, capture_output=True, timeout=300)
    if out.returncode != 0:
        raise AnalysisError(f"no video track to analyze: {out.stderr.decode(errors='replace').strip()[:300]}")
    n = len(out.stdout) // (GRID_W * GRID_H)
    return np.frombuffer(out.stdout[: n * GRID_W * GRID_H], dtype=np.uint8).reshape(n, GRID_H, GRID_W)


# ---------------------------------------------------------------------- pattern search

def _window_sums(x: np.ndarray, width: int) -> np.ndarray:
    """sum of x[i : i + width] for every i (along axis 0)."""
    c = np.concatenate([np.zeros((1,) + x.shape[1:]), np.cumsum(x, axis=0)])
    return c[width:] - c[:-width]


def _pattern_score(x: np.ndarray, starts: list[int], width: int) -> np.ndarray:
    """score[lag] = sum over pulses of the mean of x over that pulse (lag in samples)."""
    w = _window_sums(x, width) / width
    n = len(w) - starts[-1]
    if n <= 0:
        return np.zeros((0,) + x.shape[1:])
    return sum(w[s:s + n] for s in starts)


def _contrast(score: np.ndarray, best: int, exclude: int) -> float:
    """How far the best match stands above every other (non-overlapping) shift, in std units."""
    others = np.concatenate([score[: max(best - exclude, 0)], score[best + exclude:]])
    if len(others) < 5:
        return 0.0
    sd = float(np.std(others)) or 1e-9
    return float((score[best] - np.median(others)) / sd)


def _agree(onsets: list[Optional[float]], tolerance_ms: float, use_mean: bool = False) -> tuple[float, int, float]:
    """(consensus, pulses within tolerance of the median, their max deviation).
    use_mean: average the agreeing pulses (video: frame-quantized estimates
    at different sub-frame phases average out, a median would not)."""
    vals = np.array([o for o in onsets if o is not None])
    if not len(vals):
        return float("nan"), 0, float("nan")
    med = float(np.median(vals))
    good = vals[np.abs(vals - med) <= tolerance_ms]
    if len(good):
        med = float(np.mean(good)) if use_mean else float(np.median(good))
    return med, len(good), float(np.max(np.abs(good - med))) if len(good) else float("nan")


def find_audio(signal: np.ndarray, rate: int, pattern_ms: list[int], tone_ms: int = TONE_MS,
               start_s: float = 0.0) -> TrackResult:
    total = len(pattern_ms)
    hop = rate // 1000                                     # 1 ms bins
    n = len(signal) // hop
    if n < pattern_ms[-1] + tone_ms + 10:
        return TrackResult(False, total=total, problem="the recording is shorter than the pattern")
    env = np.abs(signal[: n * hop]).reshape(n, hop).max(axis=1).astype(np.float64)
    env /= (np.percentile(env, 99.5) or 1e-9)
    score = _pattern_score(env, pattern_ms, tone_ms)
    best = int(np.argmax(score))
    contrast = _contrast(score, best, 150)
    floor = float(np.median(env))
    onsets: list[Optional[float]] = []
    for p in pattern_ms:
        lo, hi = best + p - 80, best + p + tone_ms + 80
        seg = env[max(lo, 0):hi]
        if not len(seg):
            onsets.append(None)
            continue
        peak = float(seg.max())
        if peak < floor * 4 + 0.05:
            onsets.append(None)
            continue
        idx = int(np.argmax(seg >= floor + 0.5 * (peak - floor)))
        onsets.append(float(max(lo, 0) + idx - p))             # this beep's estimate of the pattern start (ms)
    med, good, spread = _agree(onsets, 12.0)
    found = good >= max(4, total // 2) and contrast >= 3
    problem = "" if found else (
        "no beeps heard — phone volume up, phone close to the microphone, is the microphone on the stream?"
        if contrast < 3 or good <= 2 else
        f"only {good} of {total} beeps clear — too much noise, hold the phone closer to the mic")
    return TrackResult(found, start_s + (med if med == med else best) / 1000.0, good, total,
                       None if spread != spread else round(spread, 1), round(contrast, 1),
                       [None if o is None else round(o - med, 1) for o in onsets], problem)


def find_video(frames: np.ndarray, fps: float, pattern_ms: list[int], flash_ms: int = FLASH_MS,
               start_s: float = 0.0) -> TrackResult:
    total = len(pattern_ms)
    n = len(frames)
    dt = 1000.0 / fps
    starts = [int(round(p / dt)) for p in pattern_ms]
    width = max(1, int(round(flash_ms / dt)) - 1)          # frames fully lit by a flash
    if n < starts[-1] + width + 4:
        return TrackResult(False, total=total, problem="the recording is shorter than the pattern")
    x = frames.reshape(n, -1).astype(np.float64)
    x -= np.median(x, axis=0)                              # per-cell baseline
    score = _pattern_score(x, starts, width)               # (lags, cells)
    if not len(score):
        return TrackResult(False, total=total, problem="the recording is shorter than the pattern")
    best_cell_lag = np.unravel_index(int(np.argmax(score)), score.shape)
    lag = int(best_cell_lag[0])
    at_lag = score[lag]
    cells = at_lag >= 0.5 * at_lag.max()                   # where the phone is
    s = x[:, cells].mean(axis=1)
    s_score = _pattern_score(s, starts, width)
    lag = int(np.argmax(s_score))
    contrast = _contrast(s_score, lag, max(3, width * 2))
    lit = np.mean([s[lag + st: lag + st + width].mean() for st in starts])
    dark = float(np.median(s))
    onsets: list[Optional[float]] = []
    if lit - dark < 6:                                     # grey levels: phone not visible / too dim
        contrast = min(contrast, 0.0)
    else:
        for st, p in zip(starts, pattern_ms):
            f = lag + st
            lo, hi = max(f - 4, 1), min(f + 3, n)
            a = (s[lo - 1:hi] - dark) / (lit - dark)        # 0 = dark, 1 = lit
            idx = next((i for i in range(1, len(a)) if a[i] >= 0.5 > a[i - 1]), None)
            if idx is None:
                onsets.append(None)
                continue
            frac = (0.5 - a[idx - 1]) / (a[idx] - a[idx - 1])
            # The 50 % crossing interpolated between the last dark and the
            # first lit frame is, on average, the moment the flash began.
            # Pulses fall at different points within a frame, so the median
            # of their estimates is finer than one frame.
            onsets.append((lo - 1 + idx - 1 + frac) * dt - p)
    med, good, spread = _agree(onsets, dt / 2 + 6, use_mean=True)
    found = good >= max(4, total // 2) and contrast >= 3
    problem = "" if found else (
        "no flashes seen — is the phone screen in the main camera's picture, brightness up, and the "
        "main camera on air (Main Scene)?" if contrast < 3 or lit - dark < 6 or good <= 2
        else f"only {good} of {total} flashes clear — hold the phone still, facing the camera")
    return TrackResult(found, start_s + (med if med == med else lag * dt) / 1000.0,
                       good, total, None if spread != spread else round(spread, 1), round(contrast, 1),
                       [None if o is None else round(o - med, 1) for o in onsets], problem)


# ---------------------------------------------------------------------- entry point

def measure(audio: TrackResult, video: TrackResult) -> Measurement:
    if not audio.found or not video.found:
        msg = "; ".join(p for p in (video.problem, audio.problem) if p)
        return Measurement(None, "failed", audio, video, msg or "pattern not found")
    delay = (video.start_s - audio.start_s) * 1000.0
    good = min(audio.pulses, video.pulses) >= audio.total - 2 and (video.spread_ms or 0) <= 25
    return Measurement(round(delay, 1), "good" if good else "fair", audio, video,
                       f"picture is {abs(delay):.0f} ms {'later' if delay >= 0 else 'earlier'} than the sound")


def analyze_file(path: str, pattern_ms: list[int] | None = None, flash_ms: int = FLASH_MS,
                 tone_hz: float = TONE_HZ, tone_ms: int = TONE_MS) -> Measurement:
    pattern_ms = sorted(int(p) for p in (pattern_ms or PATTERN_MS))
    pattern_ms = [p - pattern_ms[0] for p in pattern_ms]
    info = _probe(path)
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None or a is None:
        raise AnalysisError("the recording needs a video AND an audio track")
    audio = find_audio(decode_audio(path, tone_hz), AUDIO_RATE, pattern_ms, tone_ms, _start(a))
    video = find_video(decode_video(path), _rate(v), pattern_ms, flash_ms, _start(v))
    return measure(audio, video)

"""ffmpeg work for the highlights: cut a clip out of a replay-buffer file, make
its slow-motion version, join clips into one reel. Everything runs niced, so it
never competes with the stream, the AI cameraman or IVR."""
from __future__ import annotations

import asyncio
from pathlib import Path

# Every clip is encoded the same way, so reels can be joined without re-encoding.
_ENCODE = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
           "-g", "30", "-r", "30", "-movflags", "+faststart"]


async def run(*cmd: str, nice: int = 10) -> None:
    p = await asyncio.create_subprocess_exec(
        "nice", "-n", str(nice), *cmd,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await p.communicate()
    except asyncio.CancelledError:
        if p.returncode is None:
            p.kill()
        raise
    if p.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {err.decode(errors='replace')[-400:]}")


async def duration(path: str | Path) -> float:
    p = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await p.communicate()
    try:
        return float(out.decode().strip())
    except ValueError:
        return 0.0


async def cut_tail(src: str, dst: str, seconds: float, keep: float | None = None) -> None:
    """From `seconds` before the end of a replay-buffer file, `keep` seconds
    (default: to the end), re-encoded (exact cut, same format for every clip).
    Audio is dropped: the arena sound stays live."""
    dur = ["-t", f"{keep:.2f}"] if keep is not None and keep < seconds - 0.05 else []
    await run("ffmpeg", "-v", "error", "-y", "-sseof", f"-{seconds:.2f}", "-i", src, *dur,
              "-an", "-vf", "fps=30,format=yuv420p", *_ENCODE, dst)


async def keep_parts(src: str, dst: str, parts: list[tuple[float, float]]) -> float:
    """Only these (start, end) parts of `src`, joined; returns the new length."""
    labels = "".join(f"[p{i}]" for i in range(len(parts)))
    graph = (f"[0:v]split={len(parts)}" + "".join(f"[s{i}]" for i in range(len(parts))) + ";"
             + ";".join(f"[s{i}]trim={a:.3f}:{b:.3f},setpts=PTS-STARTPTS[p{i}]" for i, (a, b) in enumerate(parts))
             + f";{labels}concat=n={len(parts)}:v=1:a=0,format=yuv420p[v]")
    await run("ffmpeg", "-v", "error", "-y", "-i", src, "-filter_complex", graph, "-map", "[v]",
              "-an", *_ENCODE, dst)
    return round(sum(b - a for a, b in parts), 3)


def slow_plan(marks: list[float], clip_len: float, *, lead_in=0.8, before=1.5, after=0.5,
              tail=0.5) -> tuple[float, float, float, float]:
    """(a, b, e, d) inside the real-speed clip: a..b real speed, b..e slow
    (the scoring systems are late: the kick lands ~0.3–1 s before its
    score, so the slow part starts well before the mark and ends soon
    after it), e..d real speed."""
    b = max(0.0, marks[0] - before)
    a = max(0.0, b - lead_in)
    e = min(clip_len - 0.05, marks[-1] + after)
    d = min(clip_len, e + tail)
    return a, b, max(e, b + 0.1), d


async def make_slow(src: str, dst: str, marks: list[float], clip_len: float, factor: float,
                    quality: str) -> tuple[float, float]:
    """Writes the slow-motion version; returns the slow part (start, end) inside it."""
    a, b, e, d = slow_plan(marks, clip_len)
    fps = round(30 / factor)
    interp = (f"minterpolate=fps={fps}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1,"
              if quality == "smooth" else f"minterpolate=fps={fps}:mi_mode=blend,")
    parts, labels = [], []
    if b - a > 0.05:
        parts.append(f"[x]trim={a:.3f}:{b:.3f},setpts=PTS-STARTPTS[v1]")
        labels.append("[v1]")
    parts.append(f"[y]trim={b:.3f}:{e:.3f},setpts=PTS-STARTPTS,{interp}setpts=PTS/{factor},fps=30[v2]")
    labels.append("[v2]")
    if d - e > 0.05:
        parts.append(f"[z]trim={e:.3f}:{d:.3f},setpts=PTS-STARTPTS[v3]")
        labels.append("[v3]")
    ins = "".join(p[:3] for p in parts)              # [x] / [y] / [z] actually used
    graph = (f"[0:v]split={len(parts)}{ins};" + ";".join(parts) + ";" + "".join(labels)
             + f"concat=n={len(labels)}:v=1:a=0,format=yuv420p[v]")
    await run("ffmpeg", "-v", "error", "-y", "-i", src, "-filter_complex", graph, "-map", "[v]",
              "-an", *_ENCODE, dst, nice=19)
    lead = b - a if b - a > 0.05 else 0.0
    return round(lead, 3), round(lead + (e - b) / factor, 3)


async def join(files: list[str], dst: str, list_file: str) -> None:
    Path(list_file).write_text("".join(f"file '{f}'\n" for f in files))
    await run("ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", list_file,
              "-map", "0:v:0", "-an", "-c", "copy", "-movflags", "+faststart", dst)

"""System check framework: results, check registry, context, runner.

A check is an async function registered with @check(...). It receives a
CheckContext and returns one Result, a list of Results, or None. Every check
runs concurrently with its own timeout; a check that crashes or times out
is reported (as a warning about the check itself) instead of breaking the run.

Checks are READ-ONLY. Changing something is only done by an action
(@action), which the operator starts with a button next to a result.
"""
from __future__ import annotations

import asyncio
import json
import platform
import socket
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

REPO_ROOT = Path(__file__).resolve().parents[2]


class Status(str, Enum):
    FAIL = "fail"   # broken: the stream / replay / scoring WILL be affected
    WARN = "warn"   # probably wrong, or will break under some condition
    INFO = "info"   # worth knowing, nothing to do
    OK = "ok"
    SKIP = "skip"   # not relevant for this setup / could not be tested


SEVERITY = {Status.FAIL: 0, Status.WARN: 1, Status.INFO: 2, Status.OK: 3, Status.SKIP: 4}

# Display order on the dashboard / in the text report.
CATEGORIES = ["TrueVAR core", "Network & cameras", "Video pipeline", "Audio", "OBS", "Devices", "System"]


@dataclass
class Result:
    status: Status
    title: str
    detail: str = ""
    fix: str = ""
    action: Optional[dict] = None       # {"id", "label", "args"} → POST /api/system/check/action
    data: Optional[dict] = None
    check: str = ""
    category: str = ""

    def to_dict(self) -> dict:
        d = {"status": self.status.value, "title": self.title, "detail": self.detail, "fix": self.fix,
             "check": self.check, "category": self.category}
        if self.action:
            d["action"] = self.action
        if self.data:
            d["data"] = self.data
        return d


def ok(title, detail="", **kw) -> Result: return Result(Status.OK, title, detail, **kw)
def info(title, detail="", **kw) -> Result: return Result(Status.INFO, title, detail, **kw)
def warn(title, detail="", fix="", **kw) -> Result: return Result(Status.WARN, title, detail, fix, **kw)
def fail(title, detail="", fix="", **kw) -> Result: return Result(Status.FAIL, title, detail, fix, **kw)
def skip(title, detail="", **kw) -> Result: return Result(Status.SKIP, title, detail, **kw)


def act(action_id: str, label: str, **args) -> dict:
    return {"id": action_id, "label": label, "args": args}


# ---------------------------------------------------------------------- registry

@dataclass
class CheckSpec:
    id: str
    category: str
    title: str
    func: Callable[["CheckContext"], Awaitable[Any]]
    timeout: float


_CHECKS: dict[str, CheckSpec] = {}
_ACTIONS: dict[str, Callable[["CheckContext", dict], Awaitable[str]]] = {}


def check(check_id: str, category: str, title: str, timeout: float = 15.0):
    if category not in CATEGORIES:
        raise ValueError(f"Unknown category {category!r}")

    def deco(func):
        if check_id in _CHECKS:
            raise ValueError(f"Duplicate check id {check_id!r}")
        _CHECKS[check_id] = CheckSpec(check_id, category, title, func, timeout)
        return func
    return deco


def action(action_id: str):
    def deco(func):
        _ACTIONS[action_id] = func
        return func
    return deco


def registered_checks() -> dict[str, CheckSpec]:
    from core.system_check import checks  # noqa: F401  (registers everything)
    return dict(_CHECKS)


def registered_actions() -> dict:
    from core.system_check import checks  # noqa: F401
    return dict(_ACTIONS)


# ---------------------------------------------------------------------- context

# settings key -> (plugin settings name, module, class)
SETTINGS = {
    "gstreamer":  ("GStreamer Core Plugin", "plugins.core.gstreamer_core.settings", "CameraSettings"),
    "ivr":        ("Instant Video Replay", "plugins.core.ivr.settings", "IVRSettings"),
    "livestream": ("Livestream Core Plugin", "plugins.core.livestream.settings", "LivestreamCoreSettings"),
    "tkstrike_ls": ("TkStrike Livestream Extension", "plugins.tkstrike.livestream_extension.settings", "TkStrikeSettings"),
    "poomsae_ls": ("Poomsae Livestream Extension", "plugins.poomsae.livestream_extension.settings", "PoomsaeLivestreamSettings"),
    "highlights": ("Highlights", "plugins.tkstrike.highlights.settings", "HighlightsSettings"),
    "listener":   ("TkStrike Universal Listener", "plugins.tkstrike.listener.universal.settings", "ScoreboardListenerSettings"),
    "shuttle":    ("Shuttle Xpress", "plugins.core.shuttle_xpress.settings", "ShuttleXpressSettings"),
    "ext_screen": ("TkStrike External Screen", "plugins.tkstrike.external_screen.settings", "TkStrikeExternalScreenSettings"),
}


class CheckContext:
    """What a check may look at. Works with a running core (orchestrator + app)
    and without one (command line, before boot): then runtime checks report
    "not booted" and everything else reads the config files directly."""

    def __init__(self, orchestrator=None, app=None, config_dir: Path | None = None):
        self.orchestrator = orchestrator
        self.app = app
        self.config_dir = Path(config_dir or REPO_ROOT / "config" / "plugins")
        self._shared: dict[str, Any] = {}
        self._shared_locks: dict[str, asyncio.Lock] = {}
        self._closers: list[Callable[[], Awaitable[None]]] = []

    # --- runtime state ---------------------------------------------------

    @property
    def booted(self) -> bool:
        return bool(self.orchestrator and self.orchestrator.is_booted)

    @property
    def core_context(self) -> dict:
        return (getattr(self.orchestrator, "_shared_context", None) or {}) if self.orchestrator else {}

    def plugins(self) -> dict:
        return dict(getattr(self.orchestrator, "active_plugins", {}) or {}) if self.orchestrator else {}

    def plugin(self, class_name: str):
        """Attached plugin instance by class name, or None."""
        for p in self.plugins().values():
            if type(p).__name__ == class_name:
                return p
        return None

    def expected_stack(self) -> Optional[set[str]]:
        """Class names this tournament's stack should run (None: not booted)."""
        if not self.booted:
            return None
        cc = self.core_context
        t = cc.get("tournament")
        if t is None:
            return {"GStreamerCorePlugin", "IVRPlugin"}
        try:
            return {c.__name__ for c in self.orchestrator.stack_builder(t)}
        except Exception:
            return {type(p).__name__ for p in self.plugins().values()}

    def uses(self, class_name: str) -> Optional[bool]:
        """True/False when booted (attached or part of the stack), None when not booted."""
        stack = self.expected_stack()
        if stack is None:
            return None
        return class_name in stack or self.plugin(class_name) is not None

    def livestream_extension(self):
        """Attached sport livestream extension (has obs_collection_name), or None."""
        for p in self.plugins().values():
            if hasattr(type(p), "obs_collection_name"):
                return p
        return None

    # --- settings ----------------------------------------------------------

    def settings(self, key: str):
        """Settings model of a plugin: the live value when the plugin is
        registered, else read (never written) from config/plugins/*.json,
        else the defaults. None if the schema cannot be imported."""
        name, module, cls_name = SETTINGS[key]
        sm = getattr(self.orchestrator, "settings_manager", None) if self.orchestrator else None
        if sm is not None:
            live = sm.get_settings(name)
            if live is not None:
                return live
        try:
            import importlib
            cls = getattr(importlib.import_module(module), cls_name)
        except Exception:
            return None
        path = self.config_dir / f"{name}.json"
        try:
            data = json.loads(path.read_text()) if path.exists() else {}
            return cls(**data)
        except Exception:
            return cls()

    # --- shared, lazily created resources (OBS connection, device lists...) --

    async def shared(self, key: str, factory: Callable[[], Awaitable[Any]]):
        lock = self._shared_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key not in self._shared:
                try:
                    self._shared[key] = await factory()
                except Exception as exc:          # cached too: every user sees the same error
                    self._shared[key] = exc
        value = self._shared[key]
        return value

    def on_close(self, closer: Callable[[], Awaitable[None]]):
        self._closers.append(closer)

    async def close(self):
        for c in self._closers:
            try:
                await c()
            except Exception:
                pass
        self._closers.clear()


# ---------------------------------------------------------------------- runner

def _normalize(value) -> list[Result]:
    if value is None:
        return []
    if isinstance(value, Result):
        return [value]
    return [r for r in value if isinstance(r, Result)]


async def run_system_check(ctx: CheckContext, only: Optional[set[str]] = None) -> dict:
    specs = [s for s in registered_checks().values() if not only or s.id in only]
    started = time.time()

    async def one(spec: CheckSpec):
        t0 = time.monotonic()
        try:
            results = _normalize(await asyncio.wait_for(spec.func(ctx), spec.timeout))
        except asyncio.TimeoutError:
            results = [warn(f"{spec.title}: the check did not finish in {spec.timeout:.0f} s",
                            "Something it talks to (OBS, a camera, a command) is hanging.")]
        except Exception as exc:
            results = [warn(f"{spec.title}: the check itself crashed",
                            f"{type(exc).__name__}: {exc}",
                            data={"traceback": traceback.format_exc(limit=6)})]
        if not results:
            results = [ok(spec.title)]
        for r in results:
            r.check, r.category = spec.id, spec.category
        return spec, results, time.monotonic() - t0

    try:
        done = await asyncio.gather(*(one(s) for s in specs))
    finally:
        await ctx.close()

    results: list[Result] = [r for _, rs, _ in done for r in rs]
    results.sort(key=lambda r: (CATEGORIES.index(r.category), SEVERITY[r.status]))
    counts = {s.value: sum(1 for r in results if r.status == s) for s in Status}
    worst = min((SEVERITY[r.status] for r in results), default=SEVERITY[Status.OK])
    overall = next(s for s, v in SEVERITY.items() if v == worst)
    if overall in (Status.INFO, Status.SKIP):
        overall = Status.OK

    return {
        "started_at": datetime.fromtimestamp(started).isoformat(timespec="seconds"),
        "duration_s": round(time.time() - started, 1),
        "host": socket.gethostname(),
        "platform": platform.platform(),
        "booted": ctx.booted,
        "overall": overall.value,
        "counts": counts,
        "categories": CATEGORIES,
        "results": [r.to_dict() for r in results],
        "timings": {spec.id: round(dt, 2) for spec, _, dt in done},
    }


async def run_action(ctx: CheckContext, action_id: str, args: dict) -> str:
    fn = registered_actions().get(action_id)
    if fn is None:
        raise ValueError(f"Unknown action {action_id!r}")
    try:
        return await fn(ctx, args or {})
    finally:
        await ctx.close()


# ---------------------------------------------------------------------- text

_MARK = {"fail": "[FAIL]", "warn": "[WARN]", "info": "[info]", "ok": "[ OK ]", "skip": "[skip]"}
_COLOR = {"fail": "\033[1;31m", "warn": "\033[1;33m", "info": "\033[36m", "ok": "\033[32m", "skip": "\033[90m"}


def format_text(report: dict, color: bool = False, verbose: bool = True) -> str:
    c = report["counts"]
    out = [f"TrueVAR system check — {report['host']} — {report['started_at']} ({report['duration_s']} s)",
           f"Result: {report['overall'].upper()}   {c.get('fail', 0)} failed, {c.get('warn', 0)} warnings, "
           f"{c.get('ok', 0)} OK, {c.get('info', 0)} info, {c.get('skip', 0)} skipped"
           + ("" if report.get("booted") else "   (core not booted: runtime checks limited)"), ""]
    for cat in report["categories"]:
        rows = [r for r in report["results"] if r["category"] == cat]
        if not verbose:
            rows = [r for r in rows if r["status"] in ("fail", "warn")]
        if not rows:
            continue
        out.append(f"== {cat} ==")
        for r in rows:
            mark = _MARK[r["status"]]
            if color:
                mark = f"{_COLOR[r['status']]}{mark}\033[0m"
            out.append(f"  {mark} {r['title']}")
            for line in (r.get("detail") or "").splitlines():
                out.append(f"         {line}")
            if r.get("fix") and r["status"] in ("fail", "warn"):
                for i, line in enumerate(r["fix"].splitlines()):
                    out.append(f"         {'FIX: ' if i == 0 else '     '}{line}")
        out.append("")
    return "\n".join(out)

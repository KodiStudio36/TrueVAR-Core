"""System check API (dashboard "System Check" button).

    POST /api/system/check          run every check now (a run in progress is joined) → report
    GET  /api/system/check/last     the latest report (manual or automatic), without running
    POST /api/system/check/action   {"id", "args"}: one of the fix buttons next to a finding

auto_check_loop() runs the check by itself AUTO_DELAY_S after every boot
(OBS, cameras and the IVR need that long to come up) and writes the
problems into the live log (source "check").
"""
import asyncio
import time
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from core.log_hub import log_hub
from core.system_check import CheckContext, run_action, run_system_check, save_report

AUTO_DELAY_S = 45

router = APIRouter(prefix="/api/system/check", tags=["System Check"])

_lock = asyncio.Lock()
_running: Optional[asyncio.Task] = None
_last: Optional[dict] = None


class ActionRequest(BaseModel):
    id: str
    args: dict = {}


async def _run(app, trigger: str) -> dict:
    global _last
    async with _lock:
        log_hub.push("check", f"System check started ({trigger})")
        report = await run_system_check(CheckContext(app.state.orchestrator, app))
        report["trigger"] = trigger
        try:
            report["saved_to"] = str(await asyncio.to_thread(save_report, report))
        except Exception as exc:
            log_hub.push("check", f"Could not save the report: {exc}", level="warning")
        _last = report
        c = report["counts"]
        log_hub.push("check", f"System check: {report['overall'].upper()} — {c['fail']} failed, {c['warn']} warnings "
                              f"({report['duration_s']} s)",
                     level={"fail": "error", "warn": "warning"}.get(report["overall"], "info"))
        for r in report["results"]:
            if r["status"] in ("fail", "warn"):
                log_hub.push("check", f"[{r['category']}] {r['title']}",
                             level="error" if r["status"] == "fail" else "warning")
        return report


async def run_check(app, trigger: str) -> dict:
    """Starts a run, or joins the one already running."""
    global _running
    if _running is None or _running.done():
        _running = asyncio.create_task(_run(app, trigger))
    return await asyncio.shield(_running)


@router.post("")
async def run_now(request: Request):
    return await run_check(request.app, "dashboard")


@router.get("/last")
async def last():
    return {"running": bool(_running and not _running.done()), "report": _last}


@router.post("/action")
async def run_fix(request: Request, body: ActionRequest):
    log_hub.push("check", f"Fix requested: {body.id} {body.args or ''}")
    try:
        msg = await run_action(CheckContext(request.app.state.orchestrator, request.app), body.id, body.args)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        log_hub.push("check", f"Fix {body.id} failed: {exc}", level="error")
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")
    log_hub.push("check", msg)
    return {"message": msg}


async def auto_check_loop(app, delay_s: float = AUTO_DELAY_S):
    """Checks every new boot (tournament, offline, re-boot) once, delay_s after it."""
    orchestrator = app.state.orchestrator
    checked_boot = None
    while True:
        try:
            await asyncio.sleep(5)
            boot = orchestrator._shared_context if orchestrator.is_booted else None
            if boot is None or boot is checked_boot:
                continue
            booted_at = time.monotonic()
            while time.monotonic() - booted_at < delay_s:
                await asyncio.sleep(5)
                if (orchestrator._shared_context if orchestrator.is_booted else None) is not boot:
                    break
            else:
                checked_boot = boot
                await run_check(app, "automatic, after boot")
        except asyncio.CancelledError:
            raise
        except Exception as exc:          # never let the loop die
            log_hub.push("check", f"Automatic system check failed: {exc}", level="error")
            await asyncio.sleep(30)

"""TrueVAR core: boot state, plugins, recent errors in the live log."""
import time
from collections import Counter

from core.system_check.framework import act, check, fail, info, ok, skip, warn

CAT = "TrueVAR core"


@check("core.boot", CAT, "Core boot state")
async def boot_state(ctx):
    if ctx.orchestrator is None:
        return info("Run from the command line — the core is not inspected",
                    "Plugin, pipeline, IVR and scoreboard runtime checks need the running core: "
                    "use the dashboard's System Check button for those.")
    if not ctx.booted:
        return warn("Core is not booted (no tournament / offline mode started)",
                    "Runtime checks (pipeline frames, IVR, scoreboard data, overlays) can't run yet.",
                    "Pick the tournament and court (or offline mode), then run the check again.")
    t = ctx.core_context.get("tournament")
    if t is None:
        return info("Booted in OFFLINE mode", "Only GStreamer + IVR are started; no livestream, no scoreboard.")
    st = t.settings if isinstance(getattr(t, "settings", None), dict) else {}
    return ok(f"Booted: {getattr(t, 'title', t.id)} — court {ctx.core_context.get('court_id')}",
              f"Sport {t.sport} / {t.discipline}, provider {st.get('provider')}, mode {st.get('mode')}, "
              f"stream {'ON' if st.get('isStream') else 'OFF'}")


@check("core.plugins", CAT, "Plugins")
async def plugins(ctx):
    if not ctx.booted:
        return skip("Plugins: core not booted")
    out = []
    orch = ctx.orchestrator
    for f in orch.failed_plugins.values():
        out.append(fail(f"Plugin {f['class_name']} FAILED to start",
                        f["error"], "Open the Live System Logs for the full error; fix the cause, then attach it again "
                                    "from 'Attach Plugin'."))
    for name, p in orch.active_plugins.items():
        st = p.get_status()
        if st.state.value == "error":
            out.append(fail(f"Plugin '{name}' is in ERROR", st.message or "",
                            "Restart the plugin; if it keeps failing, read its log lines.",
                            action=act("plugin.restart", "Restart plugin", name=name)))
        elif st.state.value == "waiting":
            out.append(warn(f"Plugin '{name}' is still waiting", st.message or "",
                            "It waits for a device or connection — see the other findings."))
        elif st.state.value in ("stopped", "idle"):
            out.append(warn(f"Plugin '{name}' is {st.state.value}", st.message or ""))

    stack = ctx.expected_stack() or set()
    active = {type(p).__name__ for p in orch.active_plugins.values()}
    for missing in sorted(stack - active - set(orch.failed_plugins)):
        out.append(warn(f"{missing} belongs to this tournament's setup but is not attached",
                        "It was detached from the dashboard (or never loaded).",
                        "Attach it under 'Attach Plugin' if this court needs it."))

    from plugins.plugin_registry import PluginRegistry
    for cls, why in PluginRegistry.unavailable().items():
        level = fail if cls in stack else info
        out.append(level(f"Plugin {cls} can't be loaded on this machine", why,
                         "A Python package or system library is missing (see the error)."))

    if not out:
        out.append(ok(f"All {len(orch.active_plugins)} plugins running",
                      ", ".join(sorted(orch.active_plugins))))
    return out


@check("core.log_errors", CAT, "Errors in the live log")
async def recent_errors(ctx):
    if ctx.orchestrator is None:
        return skip("Live log: only inside the running core")
    from core.log_hub import log_hub
    window_s = 15 * 60
    now = time.time()
    entries = [e for e in log_hub.since(0, limit=5000)
               if e["level"] == "error" and now - e["ts"] <= window_s and e["source"] != "check"]
    if not entries:
        return ok("No errors in the live log in the last 15 minutes")
    by_src = Counter(e["source"] for e in entries)
    msgs = Counter(e["msg"][:160] for e in entries)
    top = "\n".join(f"{n}× {m}" for m, n in msgs.most_common(6))
    return warn(f"{len(entries)} error(s) in the live log in the last 15 min "
                f"({', '.join(f'{s}: {n}' for s, n in by_src.most_common())})",
                top, "Filter the Live System Logs by the source shown to see the context.")

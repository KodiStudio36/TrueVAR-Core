"""TrueVAR system check: finds what is wrong with this unit, precisely.

    Dashboard:  "System Check" button (also runs by itself ~45 s after every boot)
    Terminal:   python -m core.system_check            (works before boot, too)

Checks live in core/system_check/checks/<area>.py, registered with @check.
Every report is saved to logs/system_check/ (JSON + text) so units can be
compared afterwards.
"""
import json
from datetime import datetime
from pathlib import Path

from core.system_check.framework import (REPO_ROOT, CheckContext, Status, format_text, run_action,
                                         run_system_check)

REPORT_DIR = REPO_ROOT / "logs" / "system_check"
KEEP_REPORTS = 50


def save_report(report: dict) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = REPORT_DIR / f"check-{stamp}.json"
    path.write_text(json.dumps(report, indent=1, default=str))
    path.with_suffix(".txt").write_text(format_text(report))
    old = sorted(REPORT_DIR.glob("check-*.json"))[:-KEEP_REPORTS]
    for f in old:
        f.unlink(missing_ok=True)
        f.with_suffix(".txt").unlink(missing_ok=True)
    return path


__all__ = ["CheckContext", "Status", "format_text", "run_action", "run_system_check", "save_report"]

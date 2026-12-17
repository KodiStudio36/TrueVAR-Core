"""python -m core.system_check [--only id,id] [--problems] [--json]

Runs every check that doesn't need the running core (network, cameras,
capture card, audio devices + levels, OBS if it is running, displays, USB,
disk, ...). For pipeline / IVR / overlay runtime checks use the dashboard
button: the core then inspects itself. Exit code: 0 OK, 1 warnings, 2 failures.
"""
import argparse
import asyncio
import json
import os
import sys

from core.system_check import CheckContext, format_text, run_system_check, save_report
from core.system_check.framework import registered_checks


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m core.system_check", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="comma-separated check ids (see --list)")
    ap.add_argument("--problems", action="store_true", help="show only failures and warnings")
    ap.add_argument("--json", action="store_true", help="print the JSON report")
    ap.add_argument("--list", action="store_true", help="list the checks")
    ap.add_argument("--no-save", action="store_true", help="don't write logs/system_check/")
    a = ap.parse_args()
    if a.list:
        for spec in registered_checks().values():
            print(f"{spec.id:22} {spec.category:18} {spec.title}")
        return 0
    only = set(a.only.split(",")) if a.only else None
    report = asyncio.run(run_system_check(CheckContext(), only))
    if not a.no_save:
        report["saved_to"] = str(save_report(report))
    if a.json:
        print(json.dumps(report, indent=1, default=str))
    else:
        print(format_text(report, color=sys.stdout.isatty() and not os.environ.get("NO_COLOR"),
                          verbose=not a.problems))
        if report.get("saved_to"):
            print(f"Saved: {report['saved_to']}")
    return {"ok": 0, "warn": 1}.get(report["overall"], 2)


if __name__ == "__main__":
    sys.exit(main())

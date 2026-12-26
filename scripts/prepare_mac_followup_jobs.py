#!/usr/bin/env python3
"""Prepare the local project binding and two launchd jobs for MAC follow-up."""

import argparse
from datetime import datetime
import os
import plistlib
import shutil
import subprocess
import sys

from run_daily_documentation_audit import ROOT, load, save
from run_mac_delivery_acceptance import STATE as ACCEPTANCE, UI_CHECKS
from run_mac_user_research import LOCAL, STATE as RESEARCH


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project_id")
    parser.add_argument("--discover-from", help="ISO datetime of first maintenance to include")
    parser.add_argument("--full-ui-operation", help="maintenance requiring all four Feishu checks")
    args = parser.parse_args()
    now = datetime.now(LOCAL)
    cutoff = datetime.fromisoformat(args.discover_from) if args.discover_from else now
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=LOCAL)
    codex = shutil.which("codex")
    node = shutil.which("node")
    if not codex or not node:
        parser.error("codex and node must be available in PATH")
    paths = list(dict.fromkeys([os.path.dirname(codex), os.path.dirname(node),
                                "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
    specs = (
        (RESEARCH, "user-research", "run_mac_user_research.py",
         {"pilot_start": now.date().isoformat()}, {"StartCalendarInterval": {"Hour": 9, "Minute": 35}}),
        (ACCEPTANCE, "delivery-acceptance", "run_mac_delivery_acceptance.py",
         {"discover_from": cutoff.isoformat(), "required_ui": {
             args.full_ui_operation: list(UI_CHECKS)} if args.full_ui_operation else {}},
         {"StartInterval": 300}),
    )
    os.umask(0o077)
    for directory, suffix, script, config, schedule in specs:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        binding = directory / "project.json"
        existing = load(binding)
        if existing and existing["project_id"] != args.project_id:
            parser.error(f"{suffix} is already bound to a different project")
        if not existing:
            save(binding, {"project_id": args.project_id, **config})
        label = f"com.mac-system.{suffix}"
        job = {
            "Label": label, "ProgramArguments": [sys.executable, str(ROOT / "scripts" / script)],
            "WorkingDirectory": str(directory), "RunAtLoad": True, **schedule,
            "EnvironmentVariables": {"PATH": os.pathsep.join(paths)},
            "StandardOutPath": str(directory / "launchd.log"),
            "StandardErrorPath": str(directory / "launchd.log"),
        }
        path = directory / f"{label}.plist"
        if not path.exists():
            with path.open("xb") as stream:
                plistlib.dump(job, stream)
        subprocess.run(["/usr/bin/plutil", "-lint", str(path)], check=True)


if __name__ == "__main__":
    main()

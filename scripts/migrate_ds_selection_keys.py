"""One-off migration: split legacy combined DS model keys into channel/size keys.

Legacy ``lead_model_{claude_code,dsh}`` values like "volcengine-flash" become
``lead_channel_{provider}`` + ``lead_size_{provider}``. Rows without a legacy
key are left untouched. Unknown or invalid legacy values are dropped (they
already behaved as the host default). Read-side fallback in
``ds_models.read_ds_selection`` keeps old rows working until this runs.

Usage: ``python scripts/migrate_ds_selection_keys.py [--apply]`` (dry-run default).
"""

from __future__ import annotations

import argparse
import json
import sys

from sqlmodel import Session, select

from mac_system.agents.ds_models import (
    DS_PROVIDERS, channel_context_key, migrate_legacy_ds_selection, model_context_key,
    read_ds_selection,
)
from mac_system.database import _engine
from mac_system.models import Project


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry-run)")
    args = parser.parse_args()

    migrated, unchanged = [], 0
    with Session(_engine) as session:
        projects = session.exec(select(Project)).all()
        for project in projects:
            context = dict(project.context or {})
            next_context = context
            changed = False
            for provider in sorted(DS_PROVIDERS):
                if model_context_key(provider) not in next_context:
                    continue
                next_context = migrate_legacy_ds_selection(next_context, provider)
                changed = True
            if not changed:
                unchanged += 1
                continue
            migrated.append({
                "project_id": project.id,
                "name": project.name,
                "before": {k: context.get(k) for k in (
                    model_context_key(p) for p in sorted(DS_PROVIDERS))},
                "after": {k: next_context[k] for k in (
                    *[channel_context_key(p) for p in sorted(DS_PROVIDERS)],
                    *[f"lead_size_{p}" for p in sorted(DS_PROVIDERS)]) if k in next_context},
                "effective": {p: read_ds_selection(next_context, p) for p in sorted(DS_PROVIDERS)},
            })
            if args.apply:
                project.context = next_context
                session.add(project)
        if args.apply and migrated:
            session.commit()
    print(json.dumps({"applied": args.apply, "migrated": migrated, "unchanged": unchanged},
                     ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    sys.exit(main())

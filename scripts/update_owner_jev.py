"""Refresh a single user's offline Owner choice model from read-only SQLite."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import astuple
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

import numpy as np

if __package__:
    from . import owner_choice_jev as jev
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import owner_choice_jev as jev


def now():
    return datetime.now(timezone.utc)


def fingerprint(cards, scope):
    digest = hashlib.sha256(scope.encode())
    for src in (__file__, jev.__file__, jev.scoring.__file__):
        digest.update(hashlib.sha256(Path(src).read_bytes()).digest())
    for card in cards:
        digest.update(json.dumps(astuple(card), ensure_ascii=False).encode())
    return digest.hexdigest()


def chosen(cards):
    return [c for c in cards if c.target]


def build(cards, scope):
    """Audit a temporal split, then refit the two weight vectors through today."""
    if len(cards) < 100:
        raise ValueError("Too few eligible cards")
    start_test = cards[len(cards) * 80 // 100].shown
    # Historical dismissals can be closed in one batch long after display.
    # Advance calibration to the first card after both outcomes were known.
    first_known = {}
    for card in cards:
        if card.shown < start_test and card.known < start_test:
            outcome = bool(card.target)
            first_known[outcome] = min(card.known, first_known.get(outcome, card.known))
    if len(first_known) < 2:
        raise ValueError("Both outcomes must be known before the audit window")
    ready = max(first_known.values())
    start_cal = next((c.shown for c in cards[len(cards) * 65 // 100:]
                      if ready < c.shown < start_test), start_test)
    train = [c for c in cards if c.shown < start_cal and c.known < start_cal]
    cal = [c for c in cards if start_cal <= c.shown < start_test and c.known < start_test]
    test = [c for c in cards if c.shown >= start_test]
    if not cal:
        raise ValueError("Insufficient chronological history")
    model, audit = jev.fit_and_audit(train, cal, test, scope)
    audit["boundaries_utc"] = [start_cal, start_test]
    audit["late_labels_skipped"] = len(cards) - len(train) - len(cal) - len(test)
    model.update(jev.fit_pair(cards))
    return model, audit


def validate(path, scope, cards):
    with np.load(path, allow_pickle=False) as model:
        if str(model["scope"]) != scope or int(model["version"]) != jev.VERSION:
            raise ValueError("Unexpected model scope or format")
        for key in ("respond", "rank"):
            if model[key].shape != (jev.DIM,) or not np.isfinite(model[key]).all():
                raise ValueError("Invalid weight vector")
        pref = jev.preference_examples(cards)
        if int(model["preference_samples"]) != len(pref):
            raise ValueError("Unexpected preference sample count")
        checks = [jev.click_probabilities(cards[-1:], model)[0]]
        if pref:
            checks.append(jev.preference_probabilities(pref[-1:], model)[0])
        for probs in checks:
            if not np.isfinite(probs).all() or not np.isclose(probs.sum(), 1.):
                raise ValueError("Invalid probabilities")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def refresh(db_path, project, scope, root):
    with closing(sqlite3.connect(db_path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        cards, excluded, owner = jev.samples(db, project)
    if owner != scope:
        raise ValueError("Project owner changed")
    key = fingerprint(cards, scope)
    current = root / "current"
    previous = os.readlink(current) if current.is_symlink() else None
    if previous:
        last = json.loads((current / "report.json").read_text())
        if last["fingerprint"] == key:
            digest = validate(current / "model.npz", scope, cards)
            if digest != last["model_sha256"]:
                raise ValueError("Unexpected model digest")
            return dict(status="unchanged", run=previous, samples=len(cards))

    model, audit = build(cards, scope)
    run = "runs/" + now().strftime("%Y%m%dT%H%M%S%fZ")
    dest = root / run
    dest.mkdir(mode=0o700, parents=True)
    path = dest / "model.npz"
    with path.open("xb") as handle:
        np.savez_compressed(handle, **model)
    digest = validate(path, scope, cards)
    selected = len(chosen(cards))
    write_json(dest / "report.json", dict(
        created_utc=now().isoformat(), previous=previous, fingerprint=key, model_sha256=digest,
        version=jev.VERSION, live_execution=False, samples=len(cards), selected=selected,
        preference_samples=model["preference_samples"],
        selected_record_only=sum(bool(c.target) and c.options[c.target - 1][2] == "record_only"
                                 for c in cards),
        none_proxy=len(cards) - selected, options=sum(len(c.options) for c in cards),
        project_count=len({c.project for c in cards}), excluded=excluded,
        latest_known_utc=max(c.known for c in cards), audit_before_refit=audit,
    ))
    link = root / (".new-" + dest.name)
    link.symlink_to(run)
    os.replace(link, current)
    return dict(status="updated", run=run, samples=len(cards))


def update(db_path, project, scope, root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "update.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "already_running"
        status = root / "last-run.json"
        try:
            result = refresh(db_path, project, scope, root)
        except Exception as error:
            write_json(status, dict(status="failed", error=type(error).__name__, utc=now().isoformat()))
            raise
        write_json(status, dict(result, utc=now().isoformat()))
        return result["status"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--scope", required=True, help="Pinned SHA-256 from a prior personal model")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        print(update(args.db, args.project_id, args.scope, args.output))
    except Exception as error:
        sys.exit(f"Owner JEV refresh failed ({type(error).__name__})")


if __name__ == "__main__":
    main()

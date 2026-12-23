"""Personal, offline Owner choice scoring. No MAC writes, model calls or task dispatch."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys

import numpy as np

# Daily releases carry the frozen scorer beside this script. Direct CLI
# invocations from a checkout also work with isolated Python (-I).
if not __package__ and Path(__file__).with_name("owner_jev_model.py").is_file():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import owner_jev_model as scoring
else:
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from mac_system import owner_jev_model as scoring

DIM, VERSION, NONE = scoring.DIM, scoring.VERSION, scoring.NONE
Card, buttons = scoring.Card, scoring.buttons
executable_options = scoring.executable_options
logits, softmax, stage_probs = scoring.logits, scoring.softmax, scoring.stage_probs
preference_probabilities = scoring.preference_probabilities
HIGH = 0.95  # Legacy v2 offline evaluation only.
SCOPE = """
    SELECT p.id, u.open_id, l.human_id
      FROM projects p JOIN project_users u ON u.project_id=p.id AND u.role='owner'
      JOIN user_identity_links l ON l.bot_account_id=p.bot_account_id AND l.open_id=u.open_id
     WHERE p.feishu_chat_type='p2p' AND length(l.human_id)>0
       AND (SELECT count(*) FROM project_users x WHERE x.project_id=p.id)=1
"""


def label_for(row, options, receipts):
    if not options or not (row["card_message_id"] or "").startswith("om_"):
        return None
    if row["status"] == "superseded":
        if (not receipts and not row["user_override"] and row["lifecycle_status"] == "superseded"
                and row["provider_message_id"] == row["card_message_id"]):
            return NONE
        return None
    if row["status"] != "resolved_by_user" or not receipts or not row["overridden_at"]:
        return None
    choice = (row["user_override"] or "").strip()
    if any(actor != row["open_id"] or picked != choice or kind != "selection"
           for actor, picked, kind in receipts):
        return None
    return next((i for i, (name, _, _) in enumerate(options, 1) if name == choice), None)


def with_history(cards):
    """Prequential features: only earlier closed cards in this exact project."""
    by_project = defaultdict(list)
    result = []
    for c in sorted(cards, key=lambda item: item.shown):
        prior = by_project[c.project]
        recent = [old for old in prior if old.known and old.known < c.shown][-12:]
        now = datetime.fromisoformat(c.shown)
        history = (
            (1 + sum(bool(old.target) for old in recent)) / (2 + len(recent)),
            float(bool(recent and recent[-1].target)),
            min(1., sum((now - datetime.fromisoformat(old.shown)).total_seconds() < 3600
                        for old in recent) / 4),
            math.sin(2 * math.pi * now.hour / 24),
            math.cos(2 * math.pi * now.hour / 24),
        )
        result.append(replace(c, history=history))
        prior.append(c)
    return result


def samples(db, project_id):
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    owners = db.execute(SCOPE + " AND p.id=?", (project_id,)).fetchall()
    if len(owners) != 1:
        raise ValueError("An unambiguous, linked private project owner is required")
    human = owners[0]["human_id"]
    rows = db.execute(f"""
        WITH scope AS ({SCOPE} AND l.human_id=?)
        SELECT d.id, d.project_id, d.created_at, d.updated_at, d.overridden_at,
               d.status, d.options, d.decision, d.card_message_id, d.user_override,
               c.lifecycle_status, c.provider_message_id, s.open_id
          FROM project_decisions d JOIN scope s ON s.id=d.project_id
          LEFT JOIN card_projections c ON c.subject_type='project_decision'
            AND c.subject_id=d.id AND c.project_id=d.project_id AND c.card_kind='advice'
         WHERE d.decision_type='advice' AND d.actor='project_owner'
         ORDER BY d.created_at, d.id
    """, (human,)).fetchall()
    # Project binding, human identity and callback evidence must all agree.
    receipts = defaultdict(list)
    for r in db.execute(f"""
        WITH scope AS ({SCOPE} AND l.human_id=?)
        SELECT e.project_id, json_extract(e.meta,'$.decision_id') AS decision_id,
               json_extract(e.meta,'$.responded_by'), json_extract(e.meta,'$.choice'),
               json_extract(e.meta,'$.choice_kind')
          FROM event_logs e
         WHERE e.message='User choice recorded' AND e.project_id IN (SELECT id FROM scope)
           AND json_extract(e.meta,'$.source')='project_owner_decision'
    """, (human,)):
        receipts[(r[0], r[1])].append(tuple(r[2:]))
    cards, counts = [], Counter()
    duplicates = Counter(row["id"] for row in rows)
    for row in rows:
        opts = buttons(json.loads(row["options"]))
        target = label_for(row, opts, receipts[row["project_id"], row["id"]])
        if target is None or duplicates[row["id"]] != 1:
            counts["excluded_" + row["status"]] += 1
            continue
        known = row["overridden_at"] if target else row["updated_at"]
        if not known or known < row["created_at"]:
            counts["invalid_time"] += 1
            continue
        cards.append(Card(row["created_at"], known, opts, target, row["project_id"], row["decision"]))
    return with_history(cards), dict(counts), hashlib.sha256(human.encode()).hexdigest()


def split(cards, start_cal, start_test):
    if len(cards) < 100:
        raise ValueError("Too few eligible cards for a chronological audit")
    if datetime.fromisoformat(start_cal) >= datetime.fromisoformat(start_test):
        raise ValueError("Calibration must precede the test window")
    # Discard training/calibration labels not yet known at their boundary.
    train = [c for c in cards if c.shown < start_cal and c.known < start_cal]
    cal = [c for c in cards if start_cal <= c.shown < start_test and c.known < start_test]
    test = [c for c in cards if c.shown >= start_test]
    if not all({bool(c.target) for c in block} == {False, True} for block in (train, cal, test)):
        raise ValueError("Each time block must have both choices and non-selections")
    return train, cal, test


def preference_examples(cards):
    """Only an actual choice between multiple actions supplies a preference label."""
    result = []
    for c in cards:
        if not c.target or c.options[c.target - 1][2] != "execute":
            continue
        actions = executable_options(c)
        if len(actions) < 2:
            continue
        target = next(i for i, (original, _) in enumerate(actions, 1) if original == c.target)
        result.append(replace(c, options=tuple(o for _, o in actions), target=target))
    return result


def target_indices(cards, stage):
    return np.array([int(bool(c.target)) if stage == "respond" else c.target - 1 for c in cards])


def fit(cards, stage):
    """Fit response and within-card preferences with separate log losses."""
    x = scoring.design(cards, stage, DIM)
    rows, idx, value, group, offsets = x
    targets = offsets + target_indices(cards, stage)
    w = np.zeros(DIM)
    momentum = np.zeros_like(w)
    for _ in range(100):
        error = softmax(logits(x, w), x)
        error[targets] -= 1
        gradient = np.bincount(idx, weights=error[rows] * value, minlength=DIM)
        momentum = 0.85 * momentum + (gradient + 1.5 * w) / len(cards)
        w -= 0.7 * momentum
    return w


def calibrate(cards, weights, stage):
    x = scoring.design(cards, stage, DIM)
    raw = logits(x, weights)
    targets = x[-1] + target_indices(cards, stage)
    outside = np.zeros_like(raw)
    outside[x[-1]] = 1
    # Fit only the temperature and the non-selection intercept. No test examples.
    _, temp, bias = min(
        (-np.log(softmax(raw / temp + bias * outside, x)[targets]).mean(), temp, float(bias))
        for temp in (0.6, 0.8, 1., 1.25, 1.5, 2., 3., 4.)
        for bias in (np.linspace(-2.5, 2.5, 51) if stage == "respond" else [0.])
    )
    return temp, bias


def predict(cards, model):
    if int(model["version"]) != 2:
        raise ValueError("Joint choice probabilities are only defined for v2")
    respond = stage_probs(cards, model["respond"], float(model["response_temp"]),
                          float(model["none_bias"]), "respond")
    rank = stage_probs(cards, model["rank"], float(model["rank_temp"]), 0., "rank")
    return [np.r_[r[0], r[1] * p] for r, p in zip(respond, rank)]


def recommendation(card, probs):
    best = int(np.argmax(probs[1:])) + 1
    overall = int(np.argmax(probs))
    return {
        "conditional_rank_1": best,
        "predicted_option": overall or None,
        "p_none": round(float(probs[0]), 5),
        "option_probabilities": [round(float(p), 5) for p in probs[1:]],
        "high_confidence_execute_candidate": bool(
            overall and card.options[overall-1][2] == "execute" and probs[overall] >= HIGH
        ),
        "live_execution": False,
    }


def fit_pair(cards):
    pref = preference_examples(cards)
    return dict(respond=fit(cards, "respond"),
                rank=fit(pref, "preference") if pref else np.zeros(DIM),
                preference_samples=len(pref))


def click_probabilities(cards, model):
    return stage_probs(cards, model["respond"], float(model["response_temp"]),
                       float(model["none_bias"]), "respond")


def score_card(card, model):
    """Report willingness to click and conditional action preference separately."""
    p_none, p_click = click_probabilities([card], model)[0]
    actions = executable_options(card)
    scores = []
    preferred = None
    if len(actions) < 2:
        status = "no_comparison"
    elif not int(model["preference_samples"]):
        status = "not_trained"
    else:
        reduced = replace(card, options=tuple(o for _, o in actions), target=0)
        probs = preference_probabilities([reduced], model)[0]
        scores = [{"option": idx, "probability": round(float(p), 5)}
                  for (idx, _), p in zip(actions, probs)]
        winner = scoring.unique_winner(probs)
        status = "ranked" if winner is not None else "tie"
        if winner is not None:
            preferred = actions[winner][0]
    return dict(version=VERSION, p_click=round(float(p_click), 5),
                p_no_click=round(float(p_none), 5), preference_status=status,
                preferred_option=preferred, conditional_preferences=scores,
                high_confidence_execute_candidate=False, live_execution=False)


def evaluate(cards, model):
    clicked = np.array([bool(c.target) for c in cards])
    p = np.array([pair[1] for pair in click_probabilities(cards, model)])
    quality = dict(n=len(cards), clicked=int(clicked.sum()), unselected=int((~clicked).sum()),
                   predicted_clicks_at_half=int((p >= 0.5).sum()),
                   click_recall_hits=int(((p >= 0.5) & clicked).sum()),
                   mean_probability=round(float(p.mean()), 4),
                   brier=round(float(np.mean((p - clicked) ** 2)), 4))
    groups = {}
    for count, name in enumerate(("record_only", "single_action", "multiple_actions")):
        mask = np.array([min(len(executable_options(c)), 2) == count for c in cards])
        groups[name] = dict(n=int(mask.sum()), clicked=int(clicked[mask].sum()))
    quality["by_action_count"] = groups
    pref = preference_examples(cards)
    ranking = dict(n=len(pref), first_executable_hits=sum(c.target == 1 for c in pref),
                   hits=None, ties=0)
    if pref and int(model["preference_samples"]):
        scores = preference_probabilities(pref, model)
        top = [np.flatnonzero(np.isclose(s, s.max())) for s in scores]
        ranking["ties"] = sum(len(w) != 1 for w in top)
        ranking["hits"] = sum(int(len(w) == 1 and w[0] + 1 == c.target)
                              for w, c in zip(top, pref))
    return dict(quality=quality, preference=ranking)


def fit_and_audit(train_set, cal, test, scope):
    weights = fit_pair(train_set)
    temp, bias = (calibrate(cal, weights["respond"], "respond")
                  if len({bool(c.target) for c in cal}) == 2 else (1., 0.))
    pref_cal = preference_examples(cal)
    rank_temp = (calibrate(pref_cal, weights["rank"], "preference")[0]
                 if pref_cal and weights["preference_samples"] else 1.)
    model = dict(**weights, response_temp=temp, rank_temp=rank_temp, none_bias=bias,
                 version=VERSION, scope=scope)
    audit = dict(
        split=[len(train_set), len(cal), len(test)],
        selected_by_split=[sum(bool(c.target) for c in b) for b in (train_set, cal, test)],
        preference_by_split=[weights["preference_samples"], len(pref_cal),
                             len(preference_examples(test))],
        test=evaluate(test, model),
    )
    return model, audit


def train(cards, excluded, scope, output, project, cal_from, test_from):
    train_set, cal, test = split(cards, cal_from, test_from)
    model, audit = fit_and_audit(train_set, cal, test, scope)
    report = {
        "version": VERSION, "snapshot_utc": datetime.now(timezone.utc).isoformat(),
        "excluded": excluded, "samples": len(cards), "selected": sum(bool(c.target) for c in cards),
        "none_proxy": sum(not c.target for c in cards),
        "project_count": len({c.project for c in cards}), "options": sum(len(c.options) for c in cards),
        "anchor_project": dict(Counter("selected" if c.target else "none_proxy"
                                       for c in cards if c.project == project)),
        **audit, "boundaries_utc": [cal_from, test_from],
        "late_labels_skipped": len(cards) - len(train_set) - len(cal) - len(test),
        "live_execution": False,
    }
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    with (output / "model.npz").open("xb") as handle:
        np.savez_compressed(handle, **model)
    (output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    return report


def score_pending(db, project, decision_id, cards, scope, model_path):
    """Read a pending card from the same private account. Never submit a callback."""
    row = db.execute("""
        SELECT d.created_at, d.options, d.decision FROM project_decisions d
        JOIN card_projections c ON c.subject_id=d.id AND c.project_id=d.project_id
        WHERE d.project_id=? AND d.id=? AND d.decision_type='advice'
          AND d.actor='project_owner' AND d.status='requires_user'
          AND d.user_override IS NULL AND c.subject_type='project_decision'
          AND c.card_kind='advice' AND c.lifecycle_status='requires_user'
          AND c.provider_message_id=d.card_message_id
    """, (project, decision_id)).fetchone()
    options = buttons(json.loads(row["options"])) if row else ()
    if not options:
        raise ValueError("No eligible pending card")
    pending = Card(row["created_at"], "", options, 0, project, row["decision"])
    earlier = [c for c in cards if c.project == project and c.shown < pending.shown]
    card = with_history([*earlier, pending])[-1]
    with np.load(model_path, allow_pickle=False) as model:
        if int(model["version"]) not in (2, VERSION) or str(model["scope"]) != scope:
            raise ValueError("Model does not match this owner")
        if int(model["version"]) == VERSION:
            return score_card(card, model)
        return recommendation(card, predict([card], model)[0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--project-id", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--score-decision")
    parser.add_argument("--model", type=Path)
    parser.add_argument("--cal-from")
    parser.add_argument("--test-from")
    args = parser.parse_args()
    if args.output and not (args.cal_from and args.test_from):
        parser.error("training needs --cal-from and --test-from")
    if args.score_decision and not args.model:
        parser.error("prediction needs --model")
    os.umask(0o077)
    with closing(sqlite3.connect(args.db.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        cards, excluded, scope = samples(db, args.project_id)
        if args.score_decision:
            print(json.dumps(score_pending(db, args.project_id, args.score_decision,
                                           cards, scope, args.model), indent=2))
            return
    print(json.dumps(train(cards, excluded, scope, args.output, args.project_id,
                           args.cal_from, args.test_from), indent=2))


if __name__ == "__main__":
    main()

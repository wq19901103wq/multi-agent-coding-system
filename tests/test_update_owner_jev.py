from dataclasses import replace
from datetime import datetime, timedelta
import fcntl
import json
import sqlite3

import pytest

np = pytest.importorskip("numpy")
from scripts import update_owner_jev as daily


@pytest.fixture
def cards(monkeypatch):
    monkeypatch.setattr(daily.jev, "DIM", 512)
    times = [(datetime(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(100)]
    options = (("accept", "do", "execute"), ("inspect", "read", "execute"),
               ("later", "save", "record_only"))
    return [daily.jev.Card(t, t, options, i % 2, "private", "private question")
            for i, t in enumerate(times)]


def test_delayed_labels_only_in_final_refit(cards, monkeypatch):
    cards[3] = replace(cards[3], known=cards[70].shown)
    cards[78] = replace(cards[78], known=cards[80].shown)
    sizes = []
    fit = daily.jev.fit

    def record(block, stage):
        sizes.append((stage, len(block)))
        return fit(block, stage)

    monkeypatch.setattr(daily.jev, "fit", record)
    _, audit = daily.build(cards, "owner")
    assert audit["split"] == [64, 14, 20]
    assert audit["late_labels_skipped"] == 2
    assert sizes == [("respond", 64), ("preference", 31), ("respond", 100), ("preference", 50)]


def test_only_comparable_actions_affect_preference_fit_and_calibration(cards, monkeypatch):
    first, second, keep = cards[0].options
    mixed = [replace(c, options=(first, keep, second), target=i % 4)
             if i % 4 != 1 else replace(c, options=(first, keep), target=1)
             for i, c in enumerate(cards)]
    inspected = []
    original = daily.jev.calibrate

    def record(block, w, stage):
        inspected.append((stage, len(block)))
        return original(block, w, stage)

    monkeypatch.setattr(daily.jev, "calibrate", record)
    model, audit = daily.build(mixed, "owner")
    assert inspected == [("respond", 15), ("preference", 4)]
    assert audit["preference_by_split"] == [16, 4, 5]
    assert audit["test"]["quality"]["clicked"] == 15
    assert audit["test"]["preference"]["n"] == 5
    assert model["preference_samples"] == 25
    changed = [replace(c, target=0) if c.target in (1, 2) else c for c in mixed]
    other = daily.jev.fit_pair(changed)
    assert np.array_equal(model["rank"], other["rank"])
    assert not np.array_equal(model["respond"], other["respond"])
    assert daily.jev.score_card(mixed[0], model)["preferred_option"] == 3


def test_batch_closure_moves_calibration_without_borrowing_test_labels(cards):
    delayed = [replace(c, known=cards[70].shown) if not c.target and i < 70 else c
               for i, c in enumerate(cards)]
    _, audit = daily.build(delayed, "owner")
    assert audit["boundaries_utc"] == [cards[71].shown, cards[80].shown]
    assert audit["split"] == [71, 9, 20]
    too_late = [replace(c, known=cards[80].shown) if not c.target and i < 80 else c
                for i, c in enumerate(cards)]
    with pytest.raises(ValueError, match="before the audit window"):
        daily.build(too_late, "owner")


def test_read_only_incremental_publication_and_failures(tmp_path, cards, monkeypatch):
    db = tmp_path / "data.db"
    with sqlite3.connect(db) as source:
        source.execute("CREATE TABLE check_read_only(id)")
    source.close()

    def samples(conn, project):
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO check_read_only VALUES(1)")
        return cards, {}, "owner"

    monkeypatch.setattr(daily.jev, "samples", samples)
    root = tmp_path / "private"
    current = root / "current"

    def run(scope="owner"):
        return daily.update(db, "anchor", scope, root)

    assert run() == "updated"
    first = current.resolve()
    assert run() == "unchanged"
    assert current.resolve() == first
    cards[-1] = replace(cards[-1], target=2)
    assert run() == "updated"
    second = current.resolve()
    assert first != second
    with np.load(first / "model.npz") as old, np.load(second / "model.npz") as new:
        assert not np.array_equal(old["rank"], new["rank"])
    report = (current / "report.json").read_text()
    assert "private question" not in report and not json.loads(report)["live_execution"]
    assert root / json.loads(report)["previous"] == first
    with pytest.raises(ValueError, match="owner changed"):
        run("different")
    assert current.resolve() == second
    cards[-1] = replace(cards[-1], target=0)
    monkeypatch.setattr(daily.jev, "fit", lambda *_: np.full(daily.jev.DIM, np.nan))
    with pytest.raises(ValueError, match="weight vector"):
        run()
    assert current.resolve() == second
    assert json.loads((root / "last-run.json").read_text())["status"] == "failed"


def test_concurrent_job_does_not_start(tmp_path):
    with (tmp_path / "update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert daily.update(None, "anchor", "owner", tmp_path) == "already_running"
    assert not (tmp_path / "current").exists()

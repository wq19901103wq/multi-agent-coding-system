from dataclasses import replace
import json
import sqlite3

import pytest

np = pytest.importorskip("numpy")
from scripts import owner_choice_jev as jev

OPTIONS = (("a", "first", "execute"), ("b", "second", "record_only"))


def test_none_needs_a_delivered_superseded_card():
    row = dict(card_message_id="om_test", provider_message_id="om_test", status="superseded",
               lifecycle_status="superseded", user_override=None, open_id="me")
    assert jev.label_for(row, OPTIONS, []) == jev.NONE
    for change in ({"provider_message_id": None}, {"status": "requires_user"},
                   {"status": "applied"}, {"user_override": "b"}):
        assert jev.label_for({**row, **change}, OPTIONS, []) is None
    picked = {**row, "status": "resolved_by_user", "overridden_at": "2026", "user_override": "b"}
    assert jev.label_for(picked, OPTIONS, [("me", "b", "selection")]) == 2
    assert jev.label_for(picked, OPTIONS, [("else", "b", "selection")]) is None
    assert jev.label_for(picked, OPTIONS, [("me", "a", "selection")]) is None
    assert not jev.buttons([{"label": "a", "action": "execute"}] * 2)


def test_feedback_is_scoped_and_delayed_labels_do_not_leak():
    sample = jev.Card("2026-01-01", "2026-02-01", OPTIONS, 1, "p", "context")
    current = replace(sample, shown="2026-01-02", known="2026-01-03")
    assert jev.with_history([sample, current])[-1].history[0] == 0.5
    current = replace(current, shown="2026-02-02", known="2026-02-03")
    assert jev.with_history([sample, current])[-1].history[0] > 0.5
    assert jev.with_history([replace(sample, project="q"), current])[-1].history[0] == 0.5
    rows = [jev.Card(f"2026-0{i}-02", f"2026-0{i}-03", OPTIONS, j%2, "p", "")
            for i in range(1, 4) for j in range(40)]
    blocks = jev.split([sample, *rows], "2026-02-01", "2026-03-01")
    assert [len(b) for b in blocks] == [40, 40, 40]


def test_high_rank_is_not_execution_confidence():
    card = jev.Card("2026-01-01", "", OPTIONS, 0, "p", "")
    assert not jev.recommendation(card, np.array([.58, .419, .001]))["high_confidence_execute_candidate"]
    assert not jev.recommendation(card, np.array([.01, .01, .98]))["high_confidence_execute_candidate"]
    high = jev.recommendation(card, np.array([.02, .97, .01]))
    assert high["high_confidence_execute_candidate"] and not high["live_execution"]


def test_preference_filters_and_maps_back_to_original_positions(monkeypatch):
    monkeypatch.setattr(jev, "DIM", 1024)
    a, keep = OPTIONS
    b = ("只做样例", "交付样例", "execute")
    c = jev.Card("2026-01-01", "2026-01-02", (a, keep, b), 3, "p", "what next")
    examples = jev.preference_examples([
        replace(c, target=0), replace(c, target=2), replace(c, options=OPTIONS, target=1), c,
    ])
    assert examples == [replace(c, options=(a, b), target=2)]
    model = dict(**jev.fit_pair([c]), version=jev.VERSION, response_temp=1., rank_temp=1., none_bias=0.)
    scored = jev.score_card(c, model)
    assert [row["option"] for row in scored["conditional_preferences"]] == [1, 3]
    assert scored["preferred_option"] == 3
    assert not scored["live_execution"] and not scored["high_confidence_execute_candidate"]
    assert "option_probabilities" not in scored
    flipped = replace(c, options=((b[0] + "（推荐）", *b[1:]), a, keep))
    result = jev.score_card(flipped, model)
    assert result["preferred_option"] == 1
    assert result["conditional_preferences"][0]["probability"] == scored["conditional_preferences"][1]["probability"]
    for opts in (OPTIONS, (keep,), (a,)):
        abstain = jev.score_card(replace(c, options=opts, target=0), model)
        assert abstain["preference_status"] == "no_comparison"
        assert abstain["preferred_option"] is None and not abstain["conditional_preferences"]
    model.update(jev.fit_pair([replace(c, target=0)]))
    assert jev.score_card(c, model)["preference_status"] == "not_trained"
    model["preference_samples"] = 1
    assert jev.score_card(c, model)["preference_status"] == "tie"
    assert jev.score_card(c, model)["preferred_option"] is None
    with pytest.raises(ValueError, match="v2"):
        jev.predict([c], model)


def test_offline_card_scope_and_saved_model(tmp_path):
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE projects(id,feishu_chat_type,bot_account_id);
        CREATE TABLE project_users(project_id,open_id,role);
        CREATE TABLE user_identity_links(bot_account_id,open_id,human_id);
        CREATE TABLE project_decisions(id,project_id,created_at,updated_at,overridden_at,status,
            options,decision,card_message_id,user_override,decision_type,actor);
        CREATE TABLE card_projections(subject_id,project_id,subject_type,card_kind,
            lifecycle_status,provider_message_id);
        CREATE TABLE event_logs(project_id,message,meta);
        INSERT INTO projects VALUES('p','p2p','bot'),('q','p2p','bot'),('g','group','bot');
        INSERT INTO project_users VALUES('p','me','owner'),('q','other','owner'),('g','me','owner');
        INSERT INTO user_identity_links VALUES('bot','me','id1'),('bot','other','id2');
    """)
    raw = json.dumps([dict(label=x, description=d, action=a) for x,d,a in OPTIONS])
    for project in ("p", "q", "g"):
        for status in ("requires_user", "superseded"):
            db.execute("""INSERT INTO project_decisions VALUES(?,?,'2026-01-01','2026-01-02',
                NULL,?,?,'test','om_id',NULL,'advice','project_owner')""", (status, project, status, raw))
            db.execute("""INSERT INTO card_projections VALUES(?,?,'project_decision','advice',?,'om_id')""",
                       (status, project, status))
    db.commit()
    cards, excluded, scope = jev.samples(db, "p")
    assert len(cards) == 1 and cards[0].project == "p" and excluded == {"excluded_requires_user": 1}
    model = tmp_path / "model.npz"
    np.savez(model, scope=scope, version=2, rank=np.zeros(jev.DIM), respond=np.zeros(jev.DIM),
             response_temp=1., rank_temp=1., none_bias=0.)
    result = jev.score_pending(db, "p", "requires_user", cards, scope, model)
    assert result["p_none"] == .5 and result["option_probabilities"] == [.25, .25]
    np.savez(model, scope=scope, version=jev.VERSION, rank=np.zeros(jev.DIM), respond=np.zeros(jev.DIM),
             response_temp=1., rank_temp=1., none_bias=0., preference_samples=0)
    result = jev.score_pending(db, "p", "requires_user", cards, scope, model)
    assert result["p_click"] == .5 and result["preference_status"] == "no_comparison"
    with pytest.raises(ValueError):
        jev.score_pending(db, "p", "requires_user", cards, "other_user", model)
    with pytest.raises(sqlite3.OperationalError):
        db.execute("UPDATE project_decisions SET status='applied'")
    db.close()

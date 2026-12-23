"""Project-specific preference hints have no effect on callback identity or authorization."""
from dataclasses import replace
import hashlib
from types import SimpleNamespace

import numpy as np
import pytest
from sqlmodel import Session, create_engine, select

from mac_system import owner_jev_model as scoring
from mac_system.core import owner_jev
from mac_system.core.project_owner import ProjectOwnerResult
from mac_system.models import ProjectDecision, ProjectUser
from tests.test_root_agent import root_context as root_context


OPTIONS = [
    {"label": "重做预览", "description": "交付修正版", "action": "execute"},
    {"label": "查明反复出错的原因", "description": "给出改进建议", "action": "execute"},
]


def test_read_only_database_uses_same_private_model_directory(tmp_path):
    database = tmp_path / "mac_system.db"
    with Session(create_engine(f"sqlite:///{database}")) as local, Session(
        create_engine(f"sqlite:///file:{database}?mode=ro&uri=true")
    ) as readonly:
        assert owner_jev._model_path(local) == owner_jev._model_path(readonly) == (
            tmp_path / ".mac/owner-jev-daily/current/model.npz"
        )


@pytest.fixture
def ranked(root_context, monkeypatch, tmp_path):
    session, engine = root_context
    project = engine.service.require_project("proj-root")
    project.feishu_chat_id = "private-chat"
    session.add(ProjectUser(project_id=project.id, role="owner", open_id="ou-test"))
    human = engine.service.register_user_identity("ou-test", user_id="test-user")
    session.commit()
    path = tmp_path / "model.npz"
    monkeypatch.setattr(owner_jev, "_model_path", lambda session: path)
    # A learned positive length weight makes the second action the clear winner.
    raw = int.from_bytes(hashlib.blake2s(b"length", digest_size=4).digest(), "little")
    weights = np.zeros(scoring.DIM)
    weights[raw % scoring.DIM] = 40 if raw < 2**31 else -40
    np.savez_compressed(path, scope=hashlib.sha256(human.encode()).hexdigest(),
                        version=3, rank=weights, preference_samples=2, rank_temp=1.)
    return session, engine, project, path


def test_hint_is_strict_unrounded_and_disabled_even_at_one(ranked, monkeypatch):
    session, _, project, _ = ranked
    def score(value):
        monkeypatch.setattr(scoring, "preference_probabilities",
                            lambda *_: [np.array([1 - value, value])])
        return owner_jev.preference_hint(session, project, OPTIONS)

    assert score(1.0) is None
    owner_jev.set_threshold(session, project, 0.9)
    assert score(0.9) is None
    assert score(0.8999999) is None
    assert score(0.9000001) == {"option": 2, "probability": 0.9000001, "threshold": 0.9}
    owner_jev.set_threshold(session, project, 0)
    assert score(0.5) is None
    assert score(float("nan")) is None
    assert score(1.1) is None
    assert owner_jev.preference_hint(session, project, OPTIONS[:1]) is None
    assert owner_jev.preference_hint(session, project, [*OPTIONS, {"action": "record_only"}]) is None
    owner_jev.set_threshold(session, project, 1)
    assert score(1.0) is None


def test_hint_requires_matching_private_model_and_valid_weights(ranked):
    session, _, project, path = ranked
    owner_jev.set_threshold(session, project, 0)
    assert owner_jev.available(session, project)
    project.feishu_chat_type = "group"
    assert not owner_jev.available(session, project)
    project.feishu_chat_type = "p2p"
    session.add(ProjectUser(project_id=project.id, open_id="other"))
    session.flush()
    assert not owner_jev.available(session, project)
    session.rollback()
    with np.load(path, allow_pickle=False) as data:
        model = dict(data)
    for change in (dict(scope="different"), dict(version=2), dict(preference_samples=0),
                   dict(rank_temp=0), dict(rank=np.full(scoring.DIM, np.nan))):
        np.savez_compressed(path, **{**model, **change})
        assert owner_jev.preference_hint(session, project, OPTIONS) is None
    path.write_bytes(b"broken")
    assert owner_jev.preference_hint(session, project, OPTIONS) is None


def test_high_preference_preserves_owner_order_and_explicit_choice(ranked):
    session, engine, project, _ = ranked
    owner_jev.set_threshold(session, project, 0.8)
    result = ProjectOwnerResult(
        outcome="advise", decision="建议重做预览", rationale="预览有误", impact="可选",
        reversible=False, confidence="high", answers={}, context_refs=(),
        user_options=tuple(OPTIONS),
    )

    def stage(turn, answer):
        review = SimpleNamespace(request_item_id=f"report:{turn}", native_turn_id=turn)
        notice = engine._stage_owner_choice(project, review, answer, [], "本轮结果", "已交付")
        session.flush()
        decision = session.exec(select(ProjectDecision).where(ProjectDecision.native_turn_id == turn)).one()
        assert decision.status == "requires_user" and not decision.user_override
        assert decision.execution_status == "not_applicable" and decision.options == OPTIONS
        return decision, notice.payload["card"]

    decision, card = stage("advice", result)
    hint = decision.answer_payload["jev_hint"]
    assert hint["option"] == 2 and 0.8 < hint["probability"] <= 1
    assert "JEV 偏好预测" in str(card) and "第 2 项" in str(card)
    keys = [n["behaviors"][0]["value"]["option_key"]
            for n in card["body"]["elements"] if n["tag"] == "button"]
    assert keys == [item["label"] for item in OPTIONS]
    decision, card = stage("required", replace(result, outcome="require_user"))
    assert "jev_hint" not in decision.answer_payload and "JEV" not in str(card)

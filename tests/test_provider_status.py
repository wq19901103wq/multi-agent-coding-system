from datetime import datetime, timedelta

import pytest
from sqlmodel import SQLModel, create_engine
from sqlmodel import Session as DBSession

from mac_system.config import Settings
from mac_system.core.provider_status import (
    backend_key, clear_backend_marks, record_backend_status, status_lines,
    status_overview, unusable_backend,
)
from mac_system.models import BackendStatus


@pytest.fixture
def session():
    db = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(db)
    with DBSession(db) as session:
        yield session


def test_backend_key_names_provider_and_channel():
    assert backend_key("kimi_code") == "kimi_code"
    assert backend_key("claude_code", "volcengine") == "claude_code:volcengine"
    assert backend_key("codex", None, "gpt-6.1-sol") == "codex:gpt-6.1-sol"
    assert backend_key("claude_code", "volcengine", "ds-v3") == "claude_code:volcengine:ds-v3"


def test_model_scoped_mark_blocks_only_that_model(session):
    record_backend_status(session, "codex", None, "quota_exhausted", "403", model="gpt-6.1-sol")
    assert unusable_backend(session, "codex", None, "gpt-6.1-sol") is not None
    assert unusable_backend(session, "codex", None, "other-model") is None
    # No model info falls back to provider-level marks only, never to
    # another model's scoped mark.
    assert unusable_backend(session, "codex", None) is None


def test_provider_level_mark_falls_back_across_models(session):
    record_backend_status(session, "codex", None, "quota_exhausted", "usage limit")
    assert unusable_backend(session, "codex", None, "gpt-6.1-sol") is not None
    assert unusable_backend(session, "codex", None, "gpt-5.2-x") is not None


def test_success_clears_exact_scoped_mark(session):
    record_backend_status(session, "codex", None, "quota_exhausted", "403", model="gpt-6.1-sol")
    record_backend_status(session, "codex", None, "ok", model="gpt-6.1-sol")
    assert unusable_backend(session, "codex", None, "gpt-6.1-sol") is None


def test_manual_choice_reopens_only_the_selected_backend(session):
    record_backend_status(session, "codex", None, "quota_exhausted", "x", model="m1")
    record_backend_status(session, "codex", None, "quota_exhausted", "y", model="m2")
    record_backend_status(session, "kimi_code", None, "quota_exhausted", "z")
    clear_backend_marks(session, "codex", None, "m1")
    assert unusable_backend(session, "codex", None, "m1") is None
    assert unusable_backend(session, "codex", None, "m2") is not None
    assert unusable_backend(session, "codex", None) is None
    assert unusable_backend(session, "kimi_code", None) is not None


def test_status_lines_show_model_for_scoped_mark(session):
    settings = Settings(_env_file=None, VOLCENGINE_API_KEY="ark", DEEPSEEK_API_KEY="ds",
                        DEEPSEEK_BASE_URL="https://api.deepseek.com")
    record_backend_status(session, "claude_code", "volcengine", "quota_exhausted", model="ds-v3")
    text = "\n".join(status_lines(session, settings))
    assert "- Claude Code（火山 · ds-v3）：额度受限" in text
    assert "- Claude Code（火山）：正常" not in text


def test_quota_mark_expires_and_success_clears(session):
    record_backend_status(session, "kimi_code", None, "quota_exhausted", "403 limit")
    row = unusable_backend(session, "kimi_code", None)
    assert row is not None and "403" in row.detail
    # Same observation refreshes the timestamp without duplicating rows.
    record_backend_status(session, "kimi_code", None, "quota_exhausted", "403 limit")
    assert len(status_overview(session)) == 1
    # A successful turn clears the mark immediately.
    record_backend_status(session, "kimi_code", None, "ok")
    assert unusable_backend(session, "kimi_code", None) is None
    assert status_overview(session)["kimi_code"].status == "ok"


def test_old_quota_mark_stays_blocked_until_ok(session):
    record_backend_status(session, "codex", None, "quota_exhausted", "usage limit")
    row = session.get(BackendStatus, "codex")
    row.updated_at = datetime.utcnow() - timedelta(days=2)
    session.add(row)
    session.commit()
    # A mark never expires on its own: no availability from time passing.
    assert unusable_backend(session, "codex", None) is not None
    # A successful turn clears it immediately.
    record_backend_status(session, "codex", None, "ok")
    assert unusable_backend(session, "codex", None) is None


def test_unknown_status_rejected(session):
    with pytest.raises(ValueError, match="未知后端状态"):
        record_backend_status(session, "kimi_code", None, "sad")


def test_status_lines_report_quota_and_ok(session):
    settings = Settings(_env_file=None, VOLCENGINE_API_KEY="ark", DEEPSEEK_API_KEY="ds",
                        DEEPSEEK_BASE_URL="https://api.deepseek.com")
    record_backend_status(session, "kimi_code", None, "quota_exhausted")
    record_backend_status(session, "claude_code", "volcengine", "quota_exhausted")
    record_backend_status(session, "dsh", "deepseek", "ok")
    text = "\n".join(status_lines(session, settings))
    assert "- Codex：正常" in text
    assert "- Kimi：额度受限" in text
    assert "- Claude Code（官方）：正常" in text
    assert "- Claude Code（火山）：额度受限" in text
    assert "- DSH（官方）：正常" in text
    assert "- DSH（火山）：正常" in text


def test_success_clears_legacy_provider_mark_without_touching_other_model(session):
    record_backend_status(session, "codex", None, "quota_exhausted")
    record_backend_status(session, "codex", None, "quota_exhausted", model="other")
    record_backend_status(session, "codex", None, "ok", model="current")
    assert unusable_backend(session, "codex", None, "current") is None
    assert unusable_backend(session, "codex", None, "other") is not None


def test_delayed_success_cannot_undo_newer_model_or_channel_rejection(session):
    old = datetime.utcnow() - timedelta(minutes=1)
    route = ("claude_code", "volcengine")
    record_backend_status(session, *route, "quota_exhausted", model="pro")
    record_backend_status(session, *route, "quota_exhausted")
    for model in ("pro", "flash"):
        record_backend_status(session, *route, "ok", model=model, observed_at=old)
        assert unusable_backend(session, *route, model)
    rows = status_overview(session)
    assert rows[backend_key(*route, "pro")].status == "quota_exhausted"
    assert rows[backend_key(*route)].status == "quota_exhausted"


def test_delayed_rejection_cannot_undo_manual_choice_or_newer_success(session):
    old = datetime.utcnow() - timedelta(minutes=1)
    clear_backend_marks(session, "codex", None, "manual")
    record_backend_status(session, "codex", None, "ok", model="success")
    for model in ("manual", "success"):
        record_backend_status(session, "codex", None, "quota_exhausted", model=model, observed_at=old)
        assert unusable_backend(session, "codex", None, model) is None


@pytest.mark.parametrize("scope", [None, "volcengine"])
def test_explicit_model_does_not_reopen_siblings_after_broad_rejection(session, scope):
    record_backend_status(session, "claude_code", scope, "quota_exhausted")
    clear_backend_marks(session, "claude_code", "volcengine", "flash")
    assert not unusable_backend(session, "claude_code", "volcengine", "flash")
    assert unusable_backend(session, "claude_code", "volcengine", "pro")
    if scope is None:
        assert unusable_backend(session, "claude_code", "deepseek", "flash")
    record_backend_status(session, "claude_code", scope, "quota_exhausted")
    assert unusable_backend(session, "claude_code", "volcengine", "flash")


@pytest.mark.parametrize("provider,channel", [("dsh", "volcengine"), ("kimi_code", None)])
def test_manual_default_only_reopens_unnamed_route(session, provider, channel):
    record_backend_status(session, provider, channel, "quota_exhausted")
    clear_backend_marks(session, provider, channel, None)
    assert not unusable_backend(session, provider, channel)
    assert unusable_backend(session, provider, channel, "flash")
    assert unusable_backend(session, provider, channel, "pro")
    record_backend_status(session, provider, channel, "quota_exhausted")
    assert unusable_backend(session, provider, channel)

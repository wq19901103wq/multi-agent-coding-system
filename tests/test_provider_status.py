from datetime import datetime, timedelta

import pytest
from sqlmodel import SQLModel, create_engine
from sqlmodel import Session as DBSession

from mac_system.config import Settings
from mac_system.core.provider_status import (
    QUOTA_STATUS_TTL_SECONDS, backend_key, record_backend_status, status_lines,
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


def test_stale_quota_mark_stops_blocking(session):
    record_backend_status(session, "claude_code", "volcengine", "quota_exhausted")
    row = session.get(BackendStatus, "claude_code:volcengine")
    row.updated_at = datetime.utcnow() - timedelta(seconds=QUOTA_STATUS_TTL_SECONDS + 1)
    session.add(row)
    session.commit()
    assert unusable_backend(session, "claude_code", "volcengine") is None


def test_unknown_status_rejected(session):
    with pytest.raises(ValueError, match="未知后端状态"):
        record_backend_status(session, "kimi_code", None, "sad")


def test_status_lines_report_quota_and_ok(session):
    settings = Settings(_env_file=None, VOLCENGINE_API_KEY="ark", DEEPSEEK_API_KEY="ds")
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

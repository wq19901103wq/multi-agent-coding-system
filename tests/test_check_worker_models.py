from types import SimpleNamespace

import pytest

from scripts import check_worker_models as check


@pytest.mark.parametrize("output", ["stdout", "stderr"])
def test_pi_table_on_either_output_stream(monkeypatch, output):
    result = SimpleNamespace(stdout="", stderr="unrelated warning\n")
    setattr(result, output, "provider model context\ndeepseek test-flash 1M\nother test-pro 1M")
    monkeypatch.setattr(check.subprocess, "run", lambda *args, **kwargs: result)
    assert check.pi_catalog("pi", "deepseek") == ["test-flash"]


def test_catalog_failure_cannot_remove_models_or_expose_error_details():
    first = check.compare({}, ["a"], lambda: ["a", "b"], "initial")
    assert first["missing"] == [] and "last_change" not in first

    def failed():
        raise RuntimeError("sensitive provider error")

    for fetch in (failed, lambda: []):
        row = check.compare(first, ["b"], fetch, "unavailable")
        assert row["status"] == "unverified" and row["checked_at"] == "initial"
        assert "sensitive" not in str(row) and "missing" not in row
    row = check.compare(row, ["a"], lambda: ["b", "c"], "recovered")
    assert row["status"] == "ok" and row["missing"] == ["a"]
    assert row["last_change"] == {"at": "recovered", "added": ["c"], "removed": ["a"]}
    same = check.compare(row, ["c"], lambda: ["c", "b", "c"], "current")
    assert same["last_change"] == row["last_change"] and not same["missing"]


def test_catalog_uses_only_the_matching_ark_endpoint(monkeypatch):
    def get(url, **kwargs):
        assert url == check.ARK + "/v1/models" and not kwargs["follow_redirects"]
        rows = [{"id": "deepseek-example", "status": "Published", "api_supported": {"messages": True}},
                {"id": "deepseek-no-messages", "status": "Published"},
                {"id": "deepseek-retired", "status": "Retired", "api_supported": {"messages": True}}]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": rows})

    monkeypatch.setattr(check.httpx, "get", get)
    with pytest.raises(ValueError):
        check.ark_catalog(check.ARK + "-other", "fixture")
    assert check.ark_catalog(check.ARK, "fixture") == ["deepseek-example"]

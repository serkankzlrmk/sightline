"""A04 CLI tests for ``python -m datasources.ingest``.

``datasources.ingest.main`` is called in-process with ``capsys``; the provider
fetch is replaced by a fake ``_fetch_fts_page`` (the same seam the orchestrator
uses) and the clock is frozen so the default run window/scope is deterministic.
No network and no shared DB: every test uses its own temp indicator store.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from datasources import adapters, indicators, ingest, source_runs

YEAR = 2026
SCOPE = f"year={YEAR}"
WINDOW = "2026-12-05"
RUN_KEY = f"fts:{SCOPE}:{WINDOW}"


@pytest.fixture(autouse=True)
def no_flow_points(monkeypatch):
    """These tests cover the plan list; per-plan flow calls are tested in test_fts_flow_ingest.py."""
    monkeypatch.setattr(ingest, "fts_flow_points", lambda *args, **kwargs: ([], [], ""))


@pytest.fixture(autouse=True)
def isolated_indicator_store(tmp_path, monkeypatch):
    db_path = tmp_path / "indicators.db"
    monkeypatch.setenv("INDICATORS_DB_PATH", str(db_path))
    monkeypatch.setenv("SOURCE_RUN_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("SOURCE_RUN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("SOURCE_RUN_LEASE_TTL_SECONDS", "900")
    monkeypatch.delenv("SOURCE_RUN_INSTRUMENTED", raising=False)
    monkeypatch.setattr(ingest, "datetime", _frozen_datetime())
    monkeypatch.setattr(adapters, "datetime", _frozen_datetime())
    indicators.configure(str(db_path))
    yield db_path
    indicators.configure("")
    indicators.reset_schema_cache()


def _frozen_datetime():
    """A datetime shim whose ``now()`` is pinned to the A04 pilot window."""

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 5, 6, 0, tzinfo=tz or UTC)

    return FrozenDateTime


def _plan(**overrides):
    plan = {
        "id": 1001,
        "name": "Sudan HRP 2026",
        "plan_type": "HRP",
        "planVersion": "3",
        "origRequirements": 120.0,
        "revisedRequirements": 100.0,
        "locations": [{"iso3": "SDN"}],
    }
    plan.update(overrides)
    return plan


def _page(plans):
    return {
        "ok": True,
        "data": plans,
        "status_code": 200,
        "error_class": "",
        "retry_after": None,
        "page": 1,
        "limit": 300,
        "plan_count": len(plans),
        "may_be_truncated": False,
    }


def _error(status_code, error_class):
    return {
        "ok": False,
        "error": f"HTTP {status_code}",
        "status_code": status_code,
        "error_class": error_class,
        "retry_after": None,
    }


def _install_fake_fetch(monkeypatch, responses):
    """Patch the provider seam; returns the call counter."""
    calls = {"n": 0}

    def fake_fetch(year, client=None):  # noqa: ARG001 - matches _fetch_fts_page
        index = min(calls["n"], len(responses) - 1)
        calls["n"] += 1
        return responses[index]

    monkeypatch.setattr(ingest, "_fetch_fts_page", fake_fetch)
    return calls


def _run_cli(capsys, argv):
    code = ingest.main(argv)
    return code, capsys.readouterr().out


def _stored():
    conn = indicators.connect()
    try:
        rows = conn.execute(
            "SELECT source, indicator, country_iso3, admin_pcode, round, as_of_date, value FROM indicator_points"
        ).fetchall()
    finally:
        conn.close()
    return {
        (row["source"], row["indicator"], row["country_iso3"], row["admin_pcode"], row["round"], row["as_of_date"]): (
            row["value"]
        )
        for row in rows
    }


def _runs():
    conn = indicators.connect()
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM source_runs ORDER BY rowid").fetchall()]
    finally:
        conn.close()


def test_cli_json_success_prints_run_result_and_exits_zero(monkeypatch, capsys):
    calls = _install_fake_fetch(monkeypatch, [_page([_plan()])])

    code, out = _run_cli(capsys, ["--source", "fts", "--scheduled-for", WINDOW, "--json"])

    assert code == 0
    payload = json.loads(out)
    assert isinstance(payload, dict)
    assert payload["status"] == "ok"
    assert payload["source"] == "fts"
    assert payload["run_key"] == RUN_KEY
    assert payload["attempt"] == 1
    assert payload["points"] == 2
    assert payload["accepted"] == 2
    assert payload["retry_attempts"] == 1
    assert calls["n"] == 1
    assert _stored() == {
        ("fts", "fts_requirements_revised", "SDN", "", "3", WINDOW): 100.0,
        ("fts", "fts_requirements_original", "SDN", "", "3", WINDOW): 120.0,
    }
    runs = _runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "ok"
    assert runs[0]["window"] == WINDOW


def test_cli_failing_fetch_exits_one_and_prints_failed_status(monkeypatch, capsys):
    calls = _install_fake_fetch(monkeypatch, [_error(500, "server")])

    code, out = _run_cli(capsys, ["--source", "fts", "--scheduled-for", WINDOW, "--json"])

    assert code == 1
    payload = json.loads(out)
    assert payload["status"] == "failed"
    assert payload["error_class"] == "server"
    assert payload["retry_attempts"] == 3
    assert payload["points"] == 0
    assert calls["n"] == 3
    assert _stored() == {}
    runs = _runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["error_class"] == "server"
    assert runs[0]["upstream_status"] == "500"

    # The failure is visible through the same CLI status surface.
    status_code, status_out = _run_cli(capsys, ["--source", "fts", "--status", "--json"])
    assert status_code == 0
    summary = json.loads(status_out)["sources"]["fts"]
    assert summary["status_label"] == "failed"
    assert summary["fetch_status"] == "failed"
    assert summary["last_error_class"] == "server"
    assert calls["n"] == 3  # --status did not refetch


def test_cli_status_json_prints_source_summary_and_exits_zero(monkeypatch, capsys):
    calls = _install_fake_fetch(monkeypatch, [_page([_plan()])])
    assert _run_cli(capsys, ["--source", "fts", "--scheduled-for", WINDOW, "--json"])[0] == 0
    assert calls["n"] == 1

    code, out = _run_cli(capsys, ["--source", "fts", "--status", "--json"])

    assert code == 0
    payload = json.loads(out)
    assert {"generated_at", "instrumented_sources", "sources", "run_history"} <= set(payload)
    subject = payload["sources"]["fts"]
    assert subject["status_label"] == "healthy"
    assert subject["fetch_status"] == "ok"
    assert subject["last_success_at"] != ""
    assert subject["last_attempt_at"] != ""
    assert subject["observation"]["latest"] == WINDOW
    assert subject["observation"]["count"] == 2
    assert len(subject["recent_runs"]) == 1
    assert subject["recent_runs"][0]["run_key"] == RUN_KEY
    assert subject["recent_runs"][0]["status"] == "ok"
    assert calls["n"] == 1  # --status does not fetch


def test_cli_blocked_overlap_exits_zero_without_fetching(monkeypatch, capsys):
    source_runs.begin_run("fts", SCOPE, WINDOW, owner="other-worker")
    calls = _install_fake_fetch(monkeypatch, [_page([_plan()])])

    code, out = _run_cli(capsys, ["--source", "fts", "--scheduled-for", WINDOW, "--json"])

    assert code == 0
    payload = json.loads(out)
    assert payload["status"] == "blocked"
    assert payload["error_class"] == "lease_held"
    assert payload["holder"] == "other-worker"
    assert payload["points"] == 0
    assert calls["n"] == 0
    assert _stored() == {}
    runs = _runs()
    assert len(runs) == 2  # lease holder's attempt + the recorded blocked attempt
    assert runs[1]["status"] == "blocked"


def test_cli_replay_does_not_refetch(monkeypatch, capsys):
    calls = _install_fake_fetch(monkeypatch, [_page([_plan()])])
    assert _run_cli(capsys, ["--source", "fts", "--scheduled-for", WINDOW, "--json"])[0] == 0

    code, out = _run_cli(capsys, ["--source", "fts", "--scheduled-for", WINDOW, "--json"])

    assert code == 0
    payload = json.loads(out)
    assert payload["status"] == "ok"
    assert payload.get("replayed") is True
    assert payload["attempt"] == 2
    assert calls["n"] == 1
    assert len(_stored()) == 2

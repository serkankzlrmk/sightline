"""Generic run-ledger runner and the per-source adapters (datasources/adapters.py)."""

from __future__ import annotations

import pytest

from datasources import adapters, indicators, ingest, source_runs
from datasources.indicators import IndicatorPoint

WINDOW = "2026-12-20"


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    db_path = tmp_path / "indicators.db"
    monkeypatch.setenv("INDICATORS_DB_PATH", str(db_path))
    monkeypatch.setenv("SOURCE_RUN_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("SOURCE_RUN_MAX_ATTEMPTS", "3")
    indicators.configure(str(db_path))
    yield db_path
    indicators.configure("")
    indicators.reset_schema_cache()


def _idmc_point(code: str = "SDN", value: float = 1000.0) -> IndicatorPoint:
    return IndicatorPoint(
        source="idmc",
        indicator="idmc_idps_conflict",
        country_iso3=code,
        measure_type="stock",
        value=value,
        unit="individuals",
        source_tier="tier_1_core",
        as_of_date="2025-12-31",
        reference_period_start="2025-01-01",
        reference_period_end="2025-12-31",
    )


def _stored(source: str) -> list[tuple]:
    conn = indicators.connect()
    try:
        return conn.execute(
            "SELECT country_iso3, indicator, value FROM indicator_points WHERE source=? ORDER BY country_iso3",
            (source,),
        ).fetchall()
    finally:
        conn.close()


def test_every_named_adapter_uses_its_registry_key():
    from datasources.registry import get_source

    for name in adapters.ADAPTERS:
        adapter = adapters.get_adapter(name)
        assert get_source(adapter.key) is not None, name
        assert adapter.scope


def test_unknown_adapter_is_rejected():
    with pytest.raises(ValueError):
        adapters.get_adapter("nope")


def test_ok_run_stores_points_and_records_ledger(monkeypatch):
    monkeypatch.setattr(
        ingest, "idmc_displacement_points", lambda client=None: [_idmc_point("SDN"), _idmc_point("SSD")]
    )
    result = adapters.run_named("idmc", scheduled_for=WINDOW)
    assert result["status"] == "ok"
    assert result["accepted"] == 2
    assert [row[0] for row in _stored("idmc")] == ["SDN", "SSD"]
    state = source_runs.source_state("idmc")
    assert state["last_attempt_status"] == "ok"
    assert state["last_success_at"]


def test_empty_fetch_is_a_failure_not_a_quiet_success(monkeypatch):
    monkeypatch.setattr(ingest, "idmc_displacement_points", lambda client=None: [])
    result = adapters.run_named("idmc", scheduled_for=WINDOW)
    assert result["status"] == "failed"
    assert result["error_class"] == "no_data"
    state = source_runs.source_state("idmc")
    assert state["last_attempt_status"] == "failed"
    assert not state["last_success_at"]


def test_retryable_error_is_retried_then_succeeds(monkeypatch):
    calls = {"n": 0}

    def flaky(client=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("read timed out")
        return [_idmc_point()]

    monkeypatch.setattr(ingest, "idmc_displacement_points", flaky)
    result = adapters.run_named("idmc", scheduled_for=WINDOW)
    assert result["status"] == "ok"
    assert result["retry_attempts"] == 2


def test_permanent_error_fails_without_retry(monkeypatch):
    calls = {"n": 0}

    def broken(client=None):
        calls["n"] += 1
        raise source_runs.SourceFetchError("client", "HTTP 403")

    monkeypatch.setattr(ingest, "idmc_displacement_points", broken)
    result = adapters.run_named("idmc", scheduled_for=WINDOW)
    assert result["status"] == "failed"
    assert result["error_class"] == "client"
    assert calls["n"] == 1


def test_same_window_replays_durable_page_without_refetch(monkeypatch):
    calls = {"n": 0}

    def fetch(client=None):
        calls["n"] += 1
        return [_idmc_point()]

    monkeypatch.setattr(ingest, "idmc_displacement_points", fetch)
    adapters.run_named("idmc", scheduled_for=WINDOW)
    replay = adapters.run_named("idmc", scheduled_for=WINDOW)
    assert replay["replayed"] is True
    assert calls["n"] == 1
    forced = adapters.run_named("idmc", scheduled_for=WINDOW, force=True)
    assert forced["status"] == "ok"
    assert calls["n"] == 2


def test_overlapping_run_is_blocked(monkeypatch):
    begin = source_runs.begin_run("idmc", "global", WINDOW, owner="someone-else")
    assert begin["status"] == "running"
    monkeypatch.setattr(ingest, "idmc_displacement_points", lambda client=None: [_idmc_point()])
    result = adapters.run_named("idmc", scheduled_for=WINDOW)
    assert result["status"] == "blocked"
    assert _stored("idmc") == []


def test_hdx_scopes_are_separate(monkeypatch):
    point = IndicatorPoint(
        source="hdx",
        indicator="hdx_idps_total",
        country_iso3="SDN",
        value=10.0,
        unit="individuals",
        as_of_date="2026-11-30",
        reference_period_start="2026-11-30",
        reference_period_end="2026-11-30",
        source_url="https://hapi.humdata.org/",
    )
    monkeypatch.setattr(ingest, "hdx_displacement_points", lambda client=None, countries=None: [point])
    monkeypatch.setattr(ingest, "hdx_funding_points", lambda client=None, countries=None, anchor_date=None: [])
    assert adapters.run_named("hdx", scheduled_for=WINDOW)["status"] == "ok"
    funding = adapters.run_named("hdx_funding", scheduled_for=WINDOW)
    assert funding["status"] == "failed"
    assert source_runs.source_state("hdx", "displacement")["last_attempt_status"] == "ok"
    assert source_runs.source_state("hdx", "funding")["last_attempt_status"] == "failed"


def test_dtm_adapter_uses_injected_tool_and_env_countries(monkeypatch):
    monkeypatch.setenv("DTM_INGEST_COUNTRIES", "SDN,SSD")
    seen: list[str] = []

    def fake_points(call_tool, iso3s, as_of_date):
        seen.extend(iso3s)
        return []

    monkeypatch.setattr(ingest, "dtm_caseload_points", fake_points)
    result = adapters.run_named("dtm", scheduled_for=WINDOW, call_tool=lambda name, args: {})
    assert seen == ["SDN", "SSD"]
    # Countries were asked for, none answered: a failed run with no stored rows.
    assert result["status"] == "failed"
    assert result["error_class"] == "no_data"


DTM_OK = {"total": 10, "round": 1}
DTM_NO_DATA = [{"type": "text", "text": '{"summary": "No DTM data for Sudan under these filters.", "value": null}'}]
DTM_TIMEOUT = "Error: MCP tool get_current_caseload timed out after 120 seconds."


def _dtm_tool(replies: dict, calls: list | None = None):
    def call_tool(_name, args):
        code = args["admin0_pcode"]
        if calls is not None:
            calls.append(code)
        reply = replies[code]
        if isinstance(reply, Exception):
            raise reply
        return reply

    return call_tool


@pytest.mark.parametrize(
    ("reply", "error_class", "attempts"),
    [
        (DTM_TIMEOUT, "timeout", 3),
        ("Error: unhandled errors in a TaskGroup (1 sub-exception)", "server", 3),
        (ConnectionError("connection reset"), "network", 3),
        # The server's own wording when a parameter is renamed: not worth a retry.
        ([{"type": "text", "text": "Invalid arguments for get_current_caseload: admin0_pcode"}], "client", 1),
    ],
)
def test_dtm_call_errors_keep_their_error_class(reply, error_class, attempts):
    calls: list[str] = []
    result = adapters.run_named(
        "dtm", scheduled_for=WINDOW, countries=("SDN",), call_tool=_dtm_tool({"SDN": reply}, calls)
    )
    assert result["status"] == "failed"
    assert result["error_class"] == error_class
    assert "SDN" in result["error_detail"]
    assert len(calls) == attempts


def test_dtm_no_data_answer_stays_no_data_and_is_not_retried():
    calls: list[str] = []
    result = adapters.run_named(
        "dtm", scheduled_for=WINDOW, countries=("SDN",), call_tool=_dtm_tool({"SDN": DTM_NO_DATA}, calls)
    )
    assert (result["status"], result["error_class"]) == ("failed", "no_data")
    assert calls == ["SDN"]


def test_dtm_passing_error_recovers_on_retry():
    replies = iter([DTM_TIMEOUT, DTM_OK])
    result = adapters.run_named(
        "dtm", scheduled_for=WINDOW, countries=("SDN",), call_tool=lambda _name, _args: next(replies)
    )
    assert result["status"] == "ok"
    assert [tuple(row) for row in _stored("iom_dtm")] == [("SDN", "dtm_idp_caseload", 10.0)]


def test_dtm_one_failed_country_keeps_the_others():
    replies = {"SDN": DTM_OK, "YEM": DTM_TIMEOUT, "SSD": DTM_OK}
    result = adapters.run_named("dtm", scheduled_for=WINDOW, countries=tuple(replies), call_tool=_dtm_tool(replies))
    assert (result["status"], result["error_class"]) == ("partial", "country_skipped")
    assert [row[0] for row in _stored("iom_dtm")] == ["SDN", "SSD"]


def test_dtm_mostly_failed_sweep_reports_the_call_error():
    replies = {"SDN": DTM_OK, "YEM": DTM_TIMEOUT, "SSD": DTM_TIMEOUT}
    result = adapters.run_named("dtm", scheduled_for=WINDOW, countries=tuple(replies), call_tool=_dtm_tool(replies))
    assert (result["status"], result["error_class"]) == ("partial", "timeout")
    assert [row[0] for row in _stored("iom_dtm")] == ["SDN"]


def test_dtm_sweep_stops_calling_a_server_that_is_down():
    codes = ("SDN", "YEM", "SSD", "SYR", "UKR")
    calls: list[str] = []
    result = adapters.run_named(
        "dtm",
        scheduled_for=WINDOW,
        countries=codes,
        max_attempts=1,
        call_tool=_dtm_tool(dict.fromkeys(codes, DTM_TIMEOUT), calls),
    )
    assert result["error_class"] == "timeout"
    assert calls == ["SDN", "YEM", "SSD"]


def test_cli_routes_through_the_ledger(monkeypatch, capsys):
    monkeypatch.setattr(ingest, "idmc_displacement_points", lambda client=None: [_idmc_point()])
    rc = ingest.main(["--source", "idmc", "--scheduled-for", WINDOW, "--json"])
    assert rc == 0
    assert '"status": "ok"' in capsys.readouterr().out
    assert source_runs.source_state("idmc")["last_attempt_status"] == "ok"


def test_cli_returns_nonzero_on_failed_run(monkeypatch):
    monkeypatch.setattr(ingest, "unhcr_displacement_points", lambda countries=None, client=None: [])
    assert ingest.main(["--source", "unhcr", "--scheduled-for", WINDOW]) == 1

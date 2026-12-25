"""Per-source scheduler (datasources/scheduler.py): due logic, backoff and run-due."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from datasources import adapters, indicators, ingest, scheduler, source_runs
from datasources.indicators import IndicatorPoint


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    db_path = tmp_path / "indicators.db"
    monkeypatch.setenv("INDICATORS_DB_PATH", str(db_path))
    monkeypatch.setenv("SOURCE_RUN_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("SOURCE_RUN_MAX_ATTEMPTS", "1")
    monkeypatch.setenv("SYNC_LOCK_PATH", str(tmp_path / "sync.lock"))
    monkeypatch.delenv("SYNC_DISABLED", raising=False)
    indicators.configure(str(db_path))
    yield
    indicators.configure("")
    indicators.reset_schema_cache()


def _job(name="idmc"):
    return next(job for job in scheduler.jobs() if job.name == name)


def _point(code="SDN"):
    return IndicatorPoint(
        source="idmc",
        indicator="idmc_idps_conflict",
        country_iso3=code,
        value=5.0,
        unit="individuals",
        as_of_date="2025-12-31",
        reference_period_start="2025-01-01",
        reference_period_end="2025-12-31",
    )


def test_never_run_feed_is_due():
    state = scheduler.job_state(_job())
    assert state["due"] is True
    assert state["reason"] == "never run"


def test_successful_feed_waits_for_its_cadence(monkeypatch):
    monkeypatch.setattr(ingest, "idmc_displacement_points", lambda client=None: [_point()])
    assert adapters.run_named("idmc")["status"] == "ok"
    now = datetime.now(UTC)
    assert scheduler.job_state(_job(), now)["due"] is False
    # Weekly cadence with one hour of slack.
    assert scheduler.job_state(_job(), now + timedelta(days=6, hours=23, minutes=5))["due"] is True


def test_failed_feed_is_retried_with_exponential_backoff(monkeypatch):
    monkeypatch.setattr(ingest, "idmc_displacement_points", lambda client=None: [])
    adapters.run_named("idmc")
    now = datetime.now(UTC)
    first = scheduler.job_state(_job(), now)
    assert first["consecutive_failures"] == 1
    assert first["due"] is False
    assert scheduler.job_state(_job(), now + timedelta(minutes=61))["due"] is True
    adapters.run_named("idmc", force=True)
    second = scheduler.job_state(_job(), datetime.now(UTC) + timedelta(minutes=61))
    assert second["consecutive_failures"] == 2
    assert second["due"] is False  # second retry waits two hours
    assert scheduler.job_state(_job(), datetime.now(UTC) + timedelta(minutes=121))["due"] is True


def test_backoff_is_capped_at_the_cadence(monkeypatch):
    monkeypatch.setenv("SYNC_CADENCE_HOURS_IDMC", "2")
    monkeypatch.setattr(ingest, "idmc_displacement_points", lambda client=None: [])
    for _ in range(6):
        adapters.run_named("idmc", force=True)
    state = scheduler.job_state(_job(), datetime.now(UTC) + timedelta(hours=2, minutes=1))
    assert state["consecutive_failures"] == 6
    assert state["due"] is True


def test_cadence_override_and_disable(monkeypatch):
    monkeypatch.setenv("SYNC_CADENCE_HOURS_HDX", "72")
    monkeypatch.setenv("SYNC_DISABLED", "dtm,ipc")
    names = {job.name: job for job in scheduler.jobs()}
    assert names["hdx"].cadence_h == 72
    assert "dtm" not in names and "ipc" not in names


def test_run_due_runs_only_due_feeds_and_reports_failures(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        scheduler,
        "jobs",
        lambda: [
            scheduler.Job("idmc", "idmc", "global", 168, lambda: calls.append("idmc") or {"status": "ok"}),
            scheduler.Job(
                "unhcr", "unhcr_population", "global", 168, lambda: calls.append("unhcr") or {"status": "failed"}
            ),
        ],
    )
    summary = scheduler.run_due()
    assert calls == ["idmc", "unhcr"]
    assert summary["status"] == "failed"
    assert summary["failed"] == ["unhcr"]


def test_run_due_dry_run_and_only(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        scheduler,
        "jobs",
        lambda: [
            scheduler.Job("idmc", "idmc", "global", 168, lambda: calls.append("idmc") or {"status": "ok"}),
            scheduler.Job("ipc", "ipc_hapi", "global", 168, lambda: calls.append("ipc") or {"status": "ok"}),
        ],
    )
    dry = scheduler.run_due(dry_run=True)
    assert [item["name"] for item in dry["ran"]] == ["idmc", "ipc"]
    assert calls == []
    scheduler.run_due(only={"ipc"})
    assert calls == ["ipc"]


def test_a_crashing_job_does_not_stop_the_others(monkeypatch):
    calls: list[str] = []

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(
        scheduler,
        "jobs",
        lambda: [
            scheduler.Job("idmc", "idmc", "global", 168, boom),
            scheduler.Job("ipc", "ipc_hapi", "global", 168, lambda: calls.append("ipc") or {"status": "ok"}),
        ],
    )
    summary = scheduler.run_due()
    assert calls == ["ipc"]
    assert summary["failed"] == ["idmc"]


def test_max_runtime_skips_remaining_jobs(monkeypatch):
    ticks = iter([0.0, 0.0, 0.0, 100.0, 100.0, 100.0])
    monkeypatch.setattr(
        scheduler,
        "jobs",
        lambda: [
            scheduler.Job("idmc", "idmc", "global", 168, lambda: {"status": "ok"}),
            scheduler.Job("ipc", "ipc_hapi", "global", 168, lambda: {"status": "ok"}),
        ],
    )
    summary = scheduler.run_due(max_runtime_s=50, clock=lambda: next(ticks))
    assert [item["name"] for item in summary["ran"]] == ["idmc"]
    assert summary["skipped"] == ["ipc"]


def test_second_scheduler_is_busy_without_wait(monkeypatch):
    with scheduler._process_lock(scheduler.lock_path(), wait=False) as held:
        assert held
        assert scheduler.run_due()["status"] == "busy"


def test_partial_run_with_rows_counts_as_success(monkeypatch):
    begin = source_runs.begin_run("idmc", "global", "2026-12-20")
    source_runs.record_page([_point()], run_key=begin["run_key"], attempt=begin["attempt"])
    source_runs.finish_run(begin["run_key"], begin["attempt"], "partial", error_class="country_skipped")
    state = scheduler.job_state(_job())
    assert state["last_attempt_status"] == "partial_ok"
    assert state["due"] is False


def test_partial_rerun_of_unchanged_rows_counts_as_success(monkeypatch):
    for window in ("2026-12-13", "2026-12-20"):
        begin = source_runs.begin_run("idmc", "global", window)
        source_runs.record_page([_point()], run_key=begin["run_key"], attempt=begin["attempt"])
        source_runs.finish_run(begin["run_key"], begin["attempt"], "partial", error_class="validation")
    # The second run stored nothing new: its only row was a duplicate.
    assert source_runs.history(source="idmc", limit=1)[0]["accepted"] == 0
    state = scheduler.job_state(_job())
    assert state["last_attempt_status"] == "partial_ok"
    assert state["consecutive_failures"] == 0


def test_default_country_lists_skip_sources_without_data(monkeypatch):
    from datasources import adapters

    monkeypatch.delenv("DTM_INGEST_COUNTRIES", raising=False)
    assert not {"MMR", "PSE"} & set(adapters.DEFAULT_DTM_COUNTRIES.split(","))
    assert "SOM" not in scheduler.DEFAULT_WFP_COUNTRIES.split(",")


def test_status_cli(capsys):
    assert scheduler.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "fts" in out and "wfp_prices" in out


def _jobs_at(now):
    return {job.name: job for job in scheduler.jobs(now=now)}


def test_previous_year_fts_job_is_scheduled_only_from_january_to_march():
    january = datetime(2026, 1, 15, tzinfo=UTC)
    march = datetime(2026, 3, 31, 23, 0, tzinfo=UTC)
    june = datetime(2026, 6, 15, tzinfo=UTC)

    jan_jobs = _jobs_at(january)
    assert jan_jobs["fts_previous_year"].source == "fts"
    assert jan_jobs["fts_previous_year"].scope == "year=2025"
    assert jan_jobs["fts"].scope == "year=2026"
    assert "fts_previous_year" in _jobs_at(march)
    assert "fts_previous_year" not in _jobs_at(june)


def test_previous_year_job_reruns_the_closing_year_with_force(monkeypatch):
    calls = []
    monkeypatch.setattr(ingest, "run_fts_source", lambda **kwargs: calls.append(kwargs) or {"status": "ok"})
    _jobs_at(datetime(2026, 1, 15, tzinfo=UTC))["fts_previous_year"].run()
    assert calls == [{"year": 2025, "force": True}]


def test_previous_year_scope_keeps_its_own_failure_state(monkeypatch):
    def down(year, client=None):  # noqa: ARG001 - matches _fetch_fts_page
        return {"ok": False, "error": "down", "status_code": "503", "error_class": "server", "retry_after": None}

    monkeypatch.setattr(ingest, "_fetch_fts_page", down)
    adapters.run_named("fts", year=2025)

    now = datetime(2026, 1, 15, tzinfo=UTC)
    jobs_now = _jobs_at(now)
    previous = scheduler.job_state(jobs_now["fts_previous_year"], now)
    current = scheduler.job_state(jobs_now["fts"], now)
    assert previous["consecutive_failures"] == 1
    assert current["consecutive_failures"] == 0
    assert current["due"] is True

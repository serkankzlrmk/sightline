"""Per-source scheduler (datasources/scheduler.py): due logic, backoff and run-due."""

from __future__ import annotations

import sqlite3
import sys
import time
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


def _failed_run(days_ago: float, monkeypatch, *, source="idmc"):
    moment = datetime.now(UTC) - timedelta(days=days_ago)
    monkeypatch.setattr(source_runs, "utcnow", lambda: moment)
    begin = source_runs.begin_run(source, "global", moment.date().isoformat())
    return begin


def test_overdue_cadence_does_not_cancel_the_retry_backoff(monkeypatch):
    begin = _failed_run(9, monkeypatch)
    source_runs.finish_run(begin["run_key"], begin["attempt"], "ok")
    begin = _failed_run(0, monkeypatch)
    source_runs.finish_run(begin["run_key"], begin["attempt"], "failed", error_class="no_data")
    now = datetime.now(UTC)
    assert scheduler.job_state(_job(), now + timedelta(minutes=15))["due"] is False
    assert scheduler.job_state(_job(), now + timedelta(minutes=61))["due"] is True


def test_weekly_feed_is_retried_at_least_daily(monkeypatch):
    monkeypatch.setattr(ingest, "idmc_displacement_points", lambda client=None: [])
    for _ in range(9):
        adapters.run_named("idmc", force=True)
    now = datetime.now(UTC)
    assert scheduler.job_state(_job(), now + timedelta(hours=23))["due"] is False
    assert scheduler.job_state(_job(), now + timedelta(hours=24, minutes=1))["due"] is True


def test_failing_feed_runs_after_the_others(monkeypatch):
    monkeypatch.setenv("SYNC_DISABLED", "fts_previous_year")
    begin = _failed_run(3, monkeypatch)
    source_runs.finish_run(begin["run_key"], begin["attempt"], "failed", error_class="no_data")
    names = [job.name for job, _state in scheduler.due_jobs()]
    assert names[-1] == "idmc"
    assert "fts" in names


def test_a_long_failure_streak_does_not_stop_the_other_feeds(monkeypatch):
    """36 or more consecutive failures used to overflow the backoff and crash the scheduler."""
    monkeypatch.setattr(ingest, "idmc_displacement_points", lambda client=None: [])
    for _ in range(45):
        adapters.run_named("idmc", force=True)
    later = datetime.now(UTC) + timedelta(hours=25)
    due = {job.name: state for job, state in scheduler.due_jobs(later)}
    assert due["idmc"]["consecutive_failures"] == 45
    assert {"fts", "gdelt", "wfp_prices"} <= set(due)
    assert len(scheduler.status(later)) == len(scheduler.jobs())


def test_an_unreadable_feed_state_does_not_stop_the_other_feeds(monkeypatch):
    original = scheduler._last_run

    def broken(source, scope):
        if source == "iom_dtm":
            raise sqlite3.OperationalError("database is locked")
        return original(source, scope)

    monkeypatch.setattr(scheduler, "_last_run", broken)
    names = [job.name for job, _state in scheduler.due_jobs()]
    assert "fts" in names and "dtm" not in names
    row = next(item for item in scheduler.status() if item["name"] == "dtm")
    assert row["reason"] == "state unreadable: OperationalError"


# ── child processes ────────────────────────────────────────────────────────

IDMC = scheduler.Job("idmc", "idmc", "global", 168, lambda: {"status": "ok"})
OPEN_RUN = "from datasources import source_runs as s; s.begin_run('idmc', 'global', '2026-12-30'); "


def _child(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_child_result_is_returned():
    code = "import json, sys; json.dump({'status': 'ok', 'accepted': 3}, open(sys.argv[2], 'w'))"
    assert scheduler.run_isolated(IDMC, command=_child(code)) == {"status": "ok", "accepted": 3}


@pytest.mark.parametrize(
    ("ending", "timeout_s", "error_class"),
    [
        ("import time; time.sleep(60)", 8, "job_timeout"),
        ("import os, signal; os.kill(os.getpid(), signal.SIGKILL)", 30, "process_exit"),
    ],
)
def test_hung_or_killed_child_is_recorded_and_backs_off(ending, timeout_s, error_class):
    started = time.monotonic()
    result = scheduler.run_isolated(IDMC, timeout_s=timeout_s, command=_child(OPEN_RUN + ending))
    assert result == {"status": "interrupted", "error_class": error_class}
    assert time.monotonic() - started < 30
    run = source_runs.history(source="idmc", limit=1)[0]
    assert (run["status"], run["error_class"]) == ("interrupted", error_class)
    state = scheduler.job_state(IDMC)
    assert state["consecutive_failures"] == 1
    assert state["due"] is False


def test_command_line_runs_each_feed_in_a_child_process(monkeypatch, capsys):
    seen: list[str] = []
    monkeypatch.setattr(scheduler, "jobs", lambda: [IDMC])
    monkeypatch.setattr(scheduler, "run_isolated", lambda job: seen.append(job.name) or {"status": "ok"})
    assert scheduler.main(["run-due"]) == 0
    assert seen == ["idmc"]


def test_run_job_rejects_an_unknown_feed():
    assert scheduler.main(["run-job", "nope"]) == 2


def test_run_job_child_reports_through_the_result_file(tmp_path):
    """The real child entry point, with a fake feed."""
    code = (
        "from datasources import scheduler as s; import sys; "
        "s.jobs = lambda: [s.Job('idmc', 'idmc', 'global', 168, lambda: {'status': 'ok', 'accepted': 1})]; "
        "s.main(['run-job', 'idmc', *sys.argv[1:]])"
    )
    assert scheduler.run_isolated(IDMC, command=_child(code)) == {"status": "ok", "accepted": 1}

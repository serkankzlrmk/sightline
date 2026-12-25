"""A04 run-ledger primitives: schema/migration, run keys, leases, atomic pages.

These tests are independent of the FTS orchestration tests: they exercise the
additive ``indicators.db`` ledger (``datasources/indicators.py``) and the
operational API (``datasources/source_runs.py``) directly.  Every test gets its
own temporary indicator store, so nothing here touches the working tree or the
network.
"""

from __future__ import annotations

import json

import pytest

from datasources import indicators, source_runs

YEAR = 2026
SCOPE = f"year={YEAR}"
WINDOW = "2026-12-05"
RUN_KEY = f"fts:{SCOPE}:{WINDOW}"


@pytest.fixture(autouse=True)
def isolated_indicator_store(tmp_path, monkeypatch):
    """Bind the store to a fresh temp DB and reset module-level schema caches."""
    db_path = tmp_path / "indicators.db"
    monkeypatch.setenv("INDICATORS_DB_PATH", str(db_path))
    monkeypatch.setenv("SOURCE_RUN_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("SOURCE_RUN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("SOURCE_RUN_LEASE_TTL_SECONDS", "900")
    monkeypatch.delenv("SOURCE_RUN_INSTRUMENTED", raising=False)
    indicators.configure(str(db_path))
    yield db_path
    indicators.configure("")
    indicators.reset_schema_cache()


def _point(**overrides):
    """A valid tier-1 FTS point (business key: source/indicator/place/round/as_of)."""
    values = dict(
        source="fts",
        indicator="fts_requirements_revised",
        country_iso3="SDN",
        value=100.0,
        unit="USD",
        measure_type="flow",
        source_tier="tier_1_core",
        as_of_date=WINDOW,
        round="3",
    )
    values.update(overrides)
    return indicators.IndicatorPoint(**values)


def _ledger_rows(sql, params=()):
    conn = indicators.connect()
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _run_row(run_key: str, attempt: int):
    rows = _ledger_rows("SELECT * FROM source_runs WHERE run_key=? AND attempt=?", (run_key, attempt))
    return rows[0] if rows else None


def _expire_leases() -> None:
    """Simulate a worker that died holding a lease (both lease copies obsolete)."""
    conn = indicators.connect()
    try:
        with conn:
            conn.execute("UPDATE source_leases SET expires_at='2000-01-01T00:00:00+00:00'")
            conn.execute("UPDATE source_runs SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE status='running'")
    finally:
        conn.close()


# ── Schema / migration (A03 additive contract) ─────────────────────────────


def test_fresh_store_has_versioned_ledger_schema():
    conn = indicators.connect()
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        migrations = [dict(row) for row in conn.execute("SELECT version, name FROM schema_migrations ORDER BY version")]
        assert migrations == [
            {"version": 1, "name": "source_run_ledger"},
            {"version": 2, "name": "indicator_provenance"},
        ]
        objects = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
        }
    finally:
        conn.close()
    assert {"schema_migrations", "source_runs", "source_run_pages", "source_leases", "source_cursors"} <= objects
    assert "v_source_ingest_state" in objects


def test_schema_migration_is_idempotent_on_reopen():
    indicators.connect().close()
    for _ in range(2):
        indicators.reset_schema_cache()
        conn = indicators.connect()
        try:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
            assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 2
            assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 2
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
        finally:
            conn.close()
        assert {"source_runs", "source_run_pages", "source_leases", "source_cursors", "schema_migrations"} <= tables


def test_old_style_store_points_and_pre_ledger_readers_still_work():
    """An A04-unaware writer/reader pair must keep working on the migrated store."""
    assert indicators.store_points([_point()]) == {"stored": 1, "skipped": 0}

    conn = indicators.connect()
    try:
        raw = [dict(row) for row in conn.execute("SELECT * FROM indicator_points").fetchall()]
        latest = [dict(row) for row in conn.execute("SELECT * FROM v_latest_indicator").fetchall()]
        freshness = [dict(row) for row in conn.execute("SELECT * FROM v_indicator_freshness").fetchall()]
        overview = dict(conn.execute("SELECT * FROM v_country_indicator_overview WHERE country_iso3='SDN'").fetchone())
        ledger_count = conn.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0]
    finally:
        conn.close()

    assert len(raw) == 1
    assert raw[0]["indicator"] == "fts_requirements_revised"
    assert raw[0]["value"] == 100.0
    assert len(latest) == 1
    assert {(row["source"], row["indicator"]) for row in freshness} == {("fts", "fts_requirements_revised")}
    assert overview["funding_requirements_usd"] == 100.0
    assert ledger_count == 0


def test_opening_a_pre_ledger_database_migrates_additively(tmp_path):
    """New code must read an N-1 ``indicators.db`` (user_version=0, no ledger)."""
    import sqlite3

    legacy_path = tmp_path / "legacy_indicators.db"
    conn = sqlite3.connect(legacy_path)
    conn.executescript(
        """
        CREATE TABLE indicator_points (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            source        TEXT    NOT NULL,
            indicator     TEXT    NOT NULL,
            country_iso3  TEXT    NOT NULL,
            admin_pcode   TEXT    NOT NULL DEFAULT '',
            measure_type  TEXT    NOT NULL,
            source_tier   TEXT    NOT NULL,
            as_of_date    TEXT    NOT NULL,
            round         TEXT    NOT NULL DEFAULT '',
            unit          TEXT    NOT NULL DEFAULT '',
            value         REAL,
            value_text    TEXT    NOT NULL DEFAULT '',
            meta          TEXT    NOT NULL DEFAULT '{}',
            ingested_at   TEXT    NOT NULL,
            UNIQUE (source, indicator, country_iso3, admin_pcode, round, as_of_date)
        );
        CREATE INDEX idx_ind_source ON indicator_points(source);
        INSERT INTO indicator_points
            (source, indicator, country_iso3, admin_pcode, measure_type, source_tier,
             as_of_date, round, unit, value, value_text, meta, ingested_at)
        VALUES
            ('legacy_src', 'legacy_indicator', 'SDN', '', 'stock', 'tier_1_core',
             '2025-01-01', '', 'individuals', 42.0, '', '{}', '2025-01-02T00:00:00+00:00');
        """
    )
    conn.commit()
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='source_runs'").fetchone() is None
    conn.close()

    indicators.configure(str(legacy_path))
    conn = indicators.connect()
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 2
        preserved = dict(conn.execute("SELECT * FROM indicator_points").fetchone())
        assert preserved["source"] == "legacy_src"
        assert preserved["value"] == 42.0
        # Old reads work and the new ledger is present but empty (no fabricated runs).
        assert conn.execute("SELECT COUNT(*) FROM v_latest_indicator").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM v_source_ingest_state").fetchone()[0] == 0
    finally:
        conn.close()

    # The old-style writer still works after the additive migration.
    assert indicators.store_points([_point()]) == {"stored": 1, "skipped": 0}
    stored = _ledger_rows("SELECT source, indicator, value FROM indicator_points ORDER BY source")
    assert {(row["source"], row["indicator"]) for row in stored} == {
        ("legacy_src", "legacy_indicator"),
        ("fts", "fts_requirements_revised"),
    }


# ── Run identity / leases ──────────────────────────────────────────────────


def test_run_key_is_deterministic_provider_scope_window():
    assert source_runs.run_key("fts", SCOPE, WINDOW) == RUN_KEY
    assert source_runs.run_key("fts", SCOPE, WINDOW) == source_runs.run_key("fts", SCOPE, WINDOW)
    assert source_runs.run_key("fts", SCOPE, "2026-12-06") != RUN_KEY
    assert source_runs.run_key("hdx", SCOPE, WINDOW) != RUN_KEY


def test_begin_run_records_running_attempt_and_lease():
    begin = source_runs.begin_run("fts", SCOPE, WINDOW, owner="worker-a")

    assert begin["status"] == "running"
    assert begin["attempt"] == 1
    assert begin["run_key"] == RUN_KEY
    assert begin["owner"] == "worker-a"
    run = _run_row(RUN_KEY, 1)
    assert run is not None
    assert run["status"] == "running"
    assert run["scope"] == SCOPE
    assert run["window"] == WINDOW
    assert run["started_at"] != ""
    leases = _ledger_rows("SELECT * FROM source_leases WHERE source='fts' AND scope=?", (SCOPE,))
    assert len(leases) == 1
    assert leases[0]["owner"] == "worker-a"
    assert leases[0]["expires_at"] == begin["lease_expires_at"]


def test_begin_run_blocks_while_another_owner_holds_a_live_lease():
    first = source_runs.begin_run("fts", SCOPE, WINDOW, owner="worker-a")
    blocked = source_runs.begin_run("fts", SCOPE, WINDOW, owner="worker-b")

    assert blocked["status"] == "blocked"
    assert blocked["holder"] == "worker-a"
    assert blocked["lease_run_key"] == first["run_key"]
    assert blocked["run_key"] == RUN_KEY
    # The blocked attempt is recorded (visible overlap history) but the live lease
    # is not stolen and no data is written by the blocked runner.
    runs = _ledger_rows("SELECT * FROM source_runs ORDER BY attempt")
    assert len(runs) == 2
    assert runs[1]["attempt"] == blocked["attempt"] == 2
    assert runs[1]["status"] == "blocked"
    assert runs[1]["error_class"] == "lease_held"
    leases = _ledger_rows("SELECT * FROM source_leases WHERE source='fts'")
    assert leases[0]["owner"] == "worker-a"


def test_expired_lease_is_reclaimed_and_marks_previous_attempt_interrupted():
    first = source_runs.begin_run("fts", SCOPE, WINDOW, owner="worker-a")
    assert first["attempt"] == 1
    _expire_leases()

    second = source_runs.begin_run("fts", SCOPE, WINDOW, owner="worker-b")

    assert second["status"] == "running"
    assert second["attempt"] == 2
    stale = _run_row(RUN_KEY, 1)
    assert stale["status"] == "interrupted"
    assert stale["error_class"] == "lease_expired"
    assert stale["finished_at"] != ""
    leases = _ledger_rows("SELECT * FROM source_leases WHERE source='fts'")
    assert leases[0]["owner"] == "worker-b"
    assert leases[0]["expires_at"] == second["lease_expires_at"]


def test_renew_lease_extends_expiry_only_for_the_holder():
    begin = source_runs.begin_run("fts", SCOPE, WINDOW, owner="worker-a", ttl_seconds=60)

    renewed = source_runs.renew_lease("fts", SCOPE, owner="worker-a", ttl_seconds=3600)

    assert renewed > begin["lease_expires_at"]
    leases = _ledger_rows("SELECT * FROM source_leases WHERE source='fts' AND scope=?", (SCOPE,))
    assert leases[0]["owner"] == "worker-a"
    assert leases[0]["expires_at"] == renewed
    run = _run_row(RUN_KEY, 1)
    assert run["lease_expires_at"] == renewed

    # A different owner cannot extend (or steal) an existing lease.
    source_runs.renew_lease("fts", SCOPE, owner="worker-b", ttl_seconds=10)
    still_held = _ledger_rows("SELECT * FROM source_leases WHERE source='fts' AND scope=?", (SCOPE,))
    assert still_held[0]["owner"] == "worker-a"
    assert still_held[0]["expires_at"] == renewed


# ── Atomic page commit ─────────────────────────────────────────────────────


def test_record_page_commits_rows_page_counters_and_cursor_together():
    begin = source_runs.begin_run("fts", SCOPE, WINDOW, owner="worker-a")
    cursor_after = json.dumps({"year": YEAR, "page": 1, "plan_count": 2}, sort_keys=True)
    counts = source_runs.record_page(
        [
            _point(value=100.0),
            _point(indicator="fts_requirements_original", value=120.0),
        ],
        run_key=begin["run_key"],
        attempt=begin["attempt"],
        page_index=0,
        cursor_before="",
        cursor_after=cursor_after,
        upstream_status="200",
        rows_seen=2,
    )

    assert counts["accepted"] == 2
    assert counts["stored"] == 2
    assert counts["duplicates"] == 0
    assert counts["rejected"] == 0
    assert counts["collisions"] == 0

    run = _run_row(begin["run_key"], begin["attempt"])
    assert run["pages"] == 1
    assert run["accepted"] == 2
    assert run["cursor_after"] == cursor_after
    pages = _ledger_rows("SELECT * FROM source_run_pages WHERE run_key=?", (begin["run_key"],))
    assert len(pages) == 1
    assert pages[0]["status"] == "ok"
    assert pages[0]["rows_seen"] == 2
    assert pages[0]["cursor_after"] == cursor_after
    cursor = _ledger_rows("SELECT * FROM source_cursors WHERE source='fts' AND scope=?", (SCOPE,))
    assert len(cursor) == 1
    assert cursor[0]["cursor"] == cursor_after
    assert cursor[0]["run_key"] == begin["run_key"]
    assert cursor[0]["observation_max"] == WINDOW

    finished = source_runs.finish_run(begin["run_key"], begin["attempt"], "ok", pages=1)
    assert finished["status"] == "ok"
    assert finished["accepted"] == 2
    state = source_runs.source_state("fts", SCOPE)
    assert state["last_attempt_status"] == "ok"
    assert state["last_success_at"] != ""
    assert state["cursor"] == cursor_after
    # A finished run releases its lease.
    assert state["lease"] == {}


def test_record_page_rejects_invalid_business_key_and_still_writes_good_rows():
    begin = source_runs.begin_run("fts", SCOPE, WINDOW, owner="worker-a")
    counts = source_runs.record_page(
        [
            _point(value=100.0),
            _point(value=999.0, as_of_date="not-a-date"),
            _point(country_iso3="YEM", value=5.0),
        ],
        run_key=begin["run_key"],
        attempt=begin["attempt"],
        cursor_after="cursor-1",
    )

    assert counts["rejected"] == 1
    assert counts["accepted"] == 2
    assert counts["stored"] == 2
    assert any("as_of_date" in detail for detail in counts["rejected_details"])
    page = _ledger_rows("SELECT * FROM source_run_pages WHERE run_key=?", (begin["run_key"],))[0]
    assert page["rejected"] == 1
    assert page["accepted"] == 2
    values = {(row["country_iso3"], row["value"]) for row in _ledger_rows("SELECT * FROM indicator_points")}
    assert values == {("SDN", 100.0), ("YEM", 5.0)}


def test_record_page_rolls_back_rows_page_and_cursor_when_upsert_raises(monkeypatch):
    begin = source_runs.begin_run("fts", SCOPE, WINDOW, owner="worker-a")
    real_upsert = indicators.store_points_with_ledger

    def crash_after_partial_write(conn, points, now=None):
        real_upsert(conn, points[:1], now)  # a partial write inside the caller transaction
        raise RuntimeError("simulated crash inside page persistence")

    monkeypatch.setattr(indicators, "store_points_with_ledger", crash_after_partial_write)
    with pytest.raises(RuntimeError, match="simulated crash"):
        source_runs.record_page(
            [_point(), _point(indicator="fts_requirements_original", value=120.0)],
            run_key=begin["run_key"],
            attempt=begin["attempt"],
            cursor_after="cursor-1",
        )

    # Nothing from the failed page may be durable: no rows, no page, no cursor.
    assert _ledger_rows("SELECT * FROM indicator_points") == []
    assert _ledger_rows("SELECT * FROM source_run_pages") == []
    assert _ledger_rows("SELECT * FROM source_cursors") == []
    run = _run_row(begin["run_key"], begin["attempt"])
    assert run["status"] == "running"
    assert run["pages"] == 0
    assert run["cursor_after"] == ""


def test_record_page_cannot_be_recorded_twice_for_the_same_attempt():
    begin = source_runs.begin_run("fts", SCOPE, WINDOW, owner="worker-a")
    source_runs.record_page([_point()], run_key=begin["run_key"], attempt=begin["attempt"], cursor_after="c1")

    with pytest.raises(ValueError):
        source_runs.record_page([_point()], run_key=begin["run_key"], attempt=begin["attempt"], cursor_after="c2")

    assert len(_ledger_rows("SELECT * FROM source_run_pages")) == 1
    run = _run_row(begin["run_key"], begin["attempt"])
    assert run["pages"] == 1
    assert run["cursor_after"] == "c1"


# ── Retry classification / bounded retries ─────────────────────────────────


def test_retryable_failures_are_retried_with_bounded_backoff():
    responses = iter(
        [
            {"ok": False, "status_code": 429, "error_class": "rate_limit", "retry_after": 0.25},
            {"ok": False, "status_code": 503, "error_class": "server"},
            {"ok": True, "data": []},
        ]
    )
    sleeps: list[float] = []
    result, attempts_used = source_runs.call_with_retries(lambda: next(responses), attempts=3, sleep=sleeps.append)

    assert result["ok"] is True
    assert attempts_used == 3
    # Retry-After wins over backoff; the second wait stays bounded.
    assert sleeps[0] == pytest.approx(0.25)
    assert 0.0 <= sleeps[1] <= 1.0


def test_bounded_retries_stop_and_raise_classified_error():
    sleeps: list[float] = []

    def always_rate_limited():
        return {"ok": False, "status_code": 429, "error_class": "rate_limit", "retry_after": 0.0}

    with pytest.raises(source_runs.SourceFetchError) as excinfo:
        source_runs.call_with_retries(always_rate_limited, attempts=3, sleep=sleeps.append)
    error = excinfo.value
    assert error.error_class == "rate_limit"
    assert error.retryable is True
    assert error.attempts == 3
    assert len(sleeps) == 2


def test_permanent_client_error_is_not_retried():
    calls: list[int] = []

    def forbidden():
        calls.append(1)
        return {"ok": False, "status_code": 403, "error_class": "client", "error": "Forbidden"}

    with pytest.raises(source_runs.SourceFetchError) as excinfo:
        source_runs.call_with_retries(forbidden, attempts=3, sleep=lambda _s: None)
    assert excinfo.value.error_class == "client"
    assert excinfo.value.retryable is False
    assert len(calls) == 1


def test_classify_result_maps_status_codes_and_classifies_exceptions():
    assert source_runs.classify_result({"ok": True}) is None
    assert source_runs.classify_result({"ok": False, "status_code": 429}).error_class == "rate_limit"
    assert source_runs.classify_result({"ok": False, "status_code": 404}).error_class == "client"
    assert source_runs.classify_result({"ok": False, "status_code": 503}).error_class == "server"
    assert source_runs.classify_result({"ok": False}).error_class == "unknown"
    retry_after = source_runs.classify_result({"ok": False, "status_code": "429", "retry_after": "2"})
    assert retry_after.error_class == "rate_limit"
    assert retry_after.retry_after == 2.0

    assert source_runs.classify_exception(TimeoutError("slow")).error_class == "timeout"
    assert source_runs.classify_exception(ConnectionError("down")).error_class == "network"
    assert source_runs.classify_exception(ValueError("bad json")).error_class == "parse"
    assert source_runs.classify_exception(RuntimeError("unexpected")).error_class == "unknown"


# ── Last attempt vs last success vs observation ────────────────────────────


def test_finish_run_separates_last_attempt_from_last_success():
    # A good run advances the durable cursor and last_success.
    success = source_runs.begin_run("fts", SCOPE, WINDOW, owner="worker-a")
    source_runs.record_page(
        [_point(value=100.0)],
        run_key=success["run_key"],
        attempt=success["attempt"],
        cursor_after='{"year": 2026, "page": 1}',
    )
    source_runs.finish_run(success["run_key"], success["attempt"], "ok", pages=1)
    good = source_runs.source_state("fts", SCOPE)
    assert good["last_success_at"] != ""
    assert good["last_attempt_status"] == "ok"
    assert good["observation_max"] == WINDOW

    # A later failed attempt must record itself without destroying either the
    # last success or the durable cursor/observation.
    failed = source_runs.begin_run("fts", SCOPE, "2026-12-06", owner="worker-a")
    source_runs.finish_run(
        failed["run_key"],
        failed["attempt"],
        "failed",
        error_class="rate_limit",
        error_detail="HTTP 429",
        upstream_status="429",
    )
    bad = source_runs.source_state("fts", SCOPE)

    assert bad["last_attempt_status"] == "failed"
    assert bad["last_error_class"] == "rate_limit"
    assert bad["last_attempt_at"] != ""
    assert bad["last_success_at"] == good["last_success_at"]
    assert bad["last_success_run"]["status"] == "ok"
    assert bad["cursor"] == good["cursor"] == '{"year": 2026, "page": 1}'
    assert bad["observation_max"] == WINDOW
    assert len(_ledger_rows("SELECT * FROM source_runs")) == 2

    summary = source_runs.summary(sources=["fts"])["sources"]["fts"]
    assert summary["status_label"] == "failed"
    assert summary["fetch_status"] == "failed"
    assert summary["last_error_class"] == "rate_limit"
    assert summary["observation"]["latest"] == WINDOW


def test_summary_reports_a_source_with_no_run_history_as_missing():
    assert source_runs.source_state("fts") is None
    summary = source_runs.summary(sources=["fts"])["sources"]["fts"]
    assert summary["status_label"] == "missing"
    assert summary["fetch_status"] == "missing"
    assert summary["last_attempt_at"] == ""
    assert summary["last_success_at"] == ""
    assert summary["cursor"] == ""
    assert summary["observation"] == {"latest": "", "age_days": None, "count": 0}
    assert summary["recent_runs"] == []


# ── FTS health scope: one ledger scope per plan year ───────────────────────


def _scoped_run(scope, status, error_class=""):
    run = source_runs.begin_run("fts", scope, WINDOW, owner="worker-a")
    source_runs.finish_run(run["run_key"], run["attempt"], status, error_class=error_class, error_detail=error_class)


def test_health_scope_is_the_current_utc_year_for_fts_only():
    from datetime import UTC, datetime

    assert source_runs.health_scope("fts", datetime(2026, 12, 31, 23, 0, tzinfo=UTC)) == "year=2026"
    assert source_runs.health_scope("fts", datetime(2027, 1, 1, 0, 30, tzinfo=UTC)) == "year=2027"
    assert source_runs.health_scope("hdx", datetime(2026, 1, 1, tzinfo=UTC)) is None


def test_source_state_filters_last_runs_by_scope():
    _scoped_run("year=2025", source_runs.STATUS_OK)
    _scoped_run("year=2026", source_runs.STATUS_FAILED, "rate_limit")

    previous = source_runs.source_state("fts", "year=2025")
    assert previous["last_run"]["scope"] == "year=2025"
    assert previous["last_run"]["status"] == source_runs.STATUS_OK
    assert previous["last_success_run"]["scope"] == "year=2025"

    current = source_runs.source_state("fts", "year=2026")
    assert current["last_run"]["scope"] == "year=2026"
    assert current["last_run"]["status"] == source_runs.STATUS_FAILED
    assert current["last_success_run"] is None


def test_source_state_falls_back_to_any_scope_only_when_asked():
    _scoped_run("year=2025", source_runs.STATUS_OK)

    assert source_runs.source_state("fts", "year=2026") is None
    fallback = source_runs.source_state("fts", "year=2026", fallback_to_any_scope=True)
    assert fallback["scope"] == "year=2025"


@pytest.mark.parametrize(
    "current_status, previous_status, label",
    [
        (source_runs.STATUS_OK, source_runs.STATUS_FAILED, "healthy"),
        (source_runs.STATUS_FAILED, source_runs.STATUS_OK, "failed"),
    ],
)
def test_summary_reads_the_current_fts_scope_in_both_orders(current_status, previous_status, label):
    current = source_runs.health_scope("fts")
    previous = f"year={int(current.split('=')[1]) - 1}"
    _scoped_run(previous, previous_status, "rate_limit" if previous_status == source_runs.STATUS_FAILED else "")
    _scoped_run(current, current_status, "rate_limit" if current_status == source_runs.STATUS_FAILED else "")

    assert source_runs.summary(sources=["fts"])["sources"]["fts"]["status_label"] == label

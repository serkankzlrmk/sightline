"""Per-source freshness verdicts (datasources/freshness.py)."""

import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from datasources import freshness, hazards, indicators, source_runs
from datasources.registry import SOURCES, get_source

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _iso(delta: timedelta) -> str:
    return (NOW - delta).isoformat(timespec="seconds")


@pytest.fixture
def stores(tmp_path):
    indicators.configure(str(tmp_path / "ind.db"))
    corpus_path = tmp_path / "corpus.db"
    conn = sqlite3.connect(corpus_path)
    conn.execute("CREATE TABLE reports (id INTEGER PRIMARY KEY, date TEXT, ingested_at TEXT)")
    conn.commit()
    conn.close()
    freshness.reset_cache()
    yield SimpleNamespace(corpus=str(corpus_path))
    indicators.configure("")
    freshness.reset_cache()


def _entry(snap, key):
    for e in snap["sources"]:
        if e["source"] == key:
            return e
    pytest.fail(f"{key} missing from snapshot")


def _put_point(source, fetched_at, as_of="2026-11-30", indicator="x"):
    indicators.store_points(
        [IndicatorPoint(source=source, indicator=indicator, country_iso3="SDN", value=1.0, as_of_date=as_of)]
    )
    conn = indicators.connect()
    try:
        conn.execute("UPDATE indicator_points SET fetched_at=? WHERE source=?", (fetched_at, source))
        conn.commit()
    finally:
        conn.close()


def _put_hazard(source, fetched_at, key=None):
    conn = indicators.connect()
    try:
        hazards._ensure_hazards_schema(conn)
        conn.execute(
            "INSERT INTO live_hazards (event_key, source, hazard_type, severity, title, event_date, fetched_at)"
            " VALUES (?, ?, 'flood', 'high', 't', '2026-12-06', ?)",
            (key or f"{source}-1", source, fetched_at),
        )
        conn.commit()
    finally:
        conn.close()


def _put_report(corpus, ingested_at, date="2026-12-06"):
    conn = sqlite3.connect(corpus)
    conn.execute("INSERT INTO reports (date, ingested_at) VALUES (?, ?)", (date, ingested_at))
    conn.commit()
    conn.close()


def _snap(stores):
    return freshness.source_freshness(now=NOW, corpus_db_path=stores.corpus)


IndicatorPoint = indicators.IndicatorPoint


def test_registry_ttls_match_plan():
    assert (get_source("fts").freshness_ttl_s, get_source("fts").hard_max_age_s) == (86400, 259200)
    assert (get_source("wfp_vam").freshness_ttl_s, get_source("wfp_vam").hard_max_age_s) == (604800, 1814400)
    assert (get_source("reliefweb").freshness_ttl_s, get_source("reliefweb").hard_max_age_s) == (93600, 259200)
    # Hazards refresh hourly: aging after 3h, stale after a day.
    assert (get_source("gdacs").freshness_ttl_s, get_source("gdacs").hard_max_age_s) == (10800, 86400)
    assert (get_source("eonet").freshness_ttl_s, get_source("eonet").hard_max_age_s) == (10800, 86400)
    assert get_source("worldbank").freshness_ttl_s == 0
    assert all(s.hard_max_age_s >= s.freshness_ttl_s for s in SOURCES)


@pytest.mark.parametrize(
    "age,failing,expected",
    [
        (None, False, "never"),
        (0, False, "fresh"),
        (99, False, "fresh"),
        (100, False, "aging"),
        (299, False, "aging"),
        (300, False, "stale"),
        (None, True, "failing"),
        (5, True, "failing"),
    ],
)
def test_classify(age, failing, expected):
    assert freshness.classify(age, 100, 300, failing=failing) == expected


def test_indicator_source_fresh_and_never(stores):
    _put_point("fts", _iso(timedelta(hours=1)))
    snap = _snap(stores)
    fts = _entry(snap, "fts")
    assert (fts["status"], fts["age_s"], fts["latest_observation"], fts["records"]) == ("fresh", 3600, "2026-11-30", 1)
    assert _entry(snap, "hdx")["status"] == "never" and _entry(snap, "hdx")["age_s"] is None
    assert set(fts) == {
        "source",
        "label",
        "tier",
        "status",
        "fetched_at",
        "age_s",
        "ttl_s",
        "hard_max_age_s",
        "latest_observation",
        "records",
        "last_error_class",
    }


def test_status_uses_fetch_clock_not_observation(stores):
    _put_point("fts", _iso(timedelta(hours=1)), as_of="2020-01-01")
    fts = _entry(_snap(stores), "fts")
    assert fts["status"] == "fresh"
    assert fts["latest_observation"] == "2020-01-01"


def test_aging_and_stale(stores):
    _put_point("hdx", _iso(timedelta(days=8)))
    _put_point("fts", _iso(timedelta(days=4)))
    snap = _snap(stores)
    assert _entry(snap, "hdx")["status"] == "aging"
    assert _entry(snap, "fts")["status"] == "stale"


def test_hazards_aliases(stores):
    _put_hazard("gdacs", _iso(timedelta(hours=2)))
    _put_hazard("nasa_eonet", _iso(timedelta(hours=5)))
    snap = _snap(stores)
    assert _entry(snap, "gdacs")["status"] == "fresh"
    assert _entry(snap, "eonet")["status"] == "aging"


def test_corpus_reliefweb(stores):
    _put_report(stores.corpus, _iso(timedelta(hours=2)))
    rw = _entry(_snap(stores), "reliefweb")
    assert (rw["status"], rw["latest_observation"], rw["records"]) == ("fresh", "2026-12-06", 1)


def test_missing_corpus_is_unavailable_not_fatal(stores, tmp_path):
    snap = freshness.source_freshness(now=NOW, corpus_db_path=str(tmp_path / "nope.db"))
    assert "corpus" in snap["unavailable_stores"]
    assert _entry(snap, "reliefweb")["status"] == "never"
    assert _entry(snap, "fts")


def test_naive_and_garbage_timestamps(stores):
    _put_report(stores.corpus, "2026-12-07T10:00:00")
    _put_hazard("gdacs", "not-a-date")
    snap = _snap(stores)
    rw = _entry(snap, "reliefweb")
    assert (rw["age_s"], rw["status"]) == (7200, "fresh")
    assert _entry(snap, "gdacs")["status"] == "never"


def test_future_fetch_clamps_to_zero(stores):
    _put_point("fts", (NOW + timedelta(seconds=30)).isoformat(timespec="seconds"))
    fts = _entry(_snap(stores), "fts")
    assert fts["age_s"] == 0 and fts["status"] == "fresh"


def test_ledger_failure_overrides_fresh(stores, monkeypatch):
    _put_point("fts", _iso(timedelta(hours=1)))
    monkeypatch.setattr(
        source_runs,
        "source_state",
        lambda s, scope=None, **_kw: (
            {"last_attempt_status": "failed", "last_error_class": "rate_limit"} if s == "fts" else None
        ),
    )
    fts = _entry(_snap(stores), "fts")
    assert (fts["status"], fts["last_error_class"]) == ("failing", "rate_limit")


def test_ledger_interrupted_overrides_fresh(stores, monkeypatch):
    _put_point("fts", _iso(timedelta(hours=1)))
    monkeypatch.setattr(
        source_runs,
        "source_state",
        lambda s, scope=None, **_kw: (
            {"last_attempt_status": source_runs.STATUS_INTERRUPTED, "last_error_class": ""} if s == "fts" else None
        ),
    )
    assert _entry(_snap(stores), "fts")["status"] == "failing"


def test_ledger_unavailable_falls_back_to_age(stores, monkeypatch):
    _put_point("fts", _iso(timedelta(hours=1)))

    def boom(*a, **k):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(source_runs, "source_state", boom)
    assert _entry(_snap(stores), "fts")["status"] == "fresh"


def test_entries_sorted_by_tier_then_key(stores):
    snap = _snap(stores)
    keys = [(e["tier"], e["source"]) for e in snap["sources"]]
    assert keys == sorted(keys, key=lambda t: (indicators.TIERS.index(t[0]), t[1]))


def test_cached_snapshot_reuses_within_ttl(monkeypatch):
    calls = []
    monkeypatch.setattr(freshness, "source_freshness", lambda **k: calls.append(1) or {"sources": []})
    t = [0.0]
    freshness.reset_cache()
    freshness.cached_snapshot(clock=lambda: t[0])
    t[0] = 59.0
    freshness.cached_snapshot(clock=lambda: t[0])
    assert len(calls) == 1
    t[0] = 61.0
    freshness.cached_snapshot(clock=lambda: t[0])
    assert len(calls) == 2
    freshness.reset_cache()


def _ledger(status, error_class, accepted):
    def state(source, scope=None, **_kw):
        if source != "fts":
            return None
        return {
            "last_attempt_status": status,
            "last_error_class": error_class,
            "last_run": {"accepted": accepted},
        }

    return state


def test_partial_run_with_only_rejected_rows_is_not_failing(stores, monkeypatch):
    # FTS stores 800 plans and rejects a few malformed ones: the data is fresh.
    _put_point("fts", _iso(timedelta(hours=1)))
    monkeypatch.setattr(source_runs, "source_state", _ledger(source_runs.STATUS_PARTIAL, "validation", 810))
    fts = _entry(_snap(stores), "fts")
    assert (fts["status"], fts["last_error_class"]) == ("fresh", "validation")


def test_partial_rerun_of_unchanged_rows_is_not_failing(stores, monkeypatch):
    # An annual dataset fetched weekly: every row is a duplicate, a few rejected.
    _put_point("fts", _iso(timedelta(hours=1)))

    def state(source, scope=None, **_kw):
        if source != "fts":
            return None
        return {
            "last_attempt_status": source_runs.STATUS_PARTIAL,
            "last_error_class": "validation",
            "last_run": {"accepted": 0, "duplicates": 640, "corrected": 0},
        }

    monkeypatch.setattr(source_runs, "source_state", state)
    assert _entry(_snap(stores), "fts")["status"] == "fresh"


def test_partial_run_that_stored_nothing_is_failing(stores, monkeypatch):
    _put_point("fts", _iso(timedelta(hours=1)))
    monkeypatch.setattr(source_runs, "source_state", _ledger(source_runs.STATUS_PARTIAL, "validation", 0))
    assert _entry(_snap(stores), "fts")["status"] == "failing"


@pytest.mark.parametrize("error_class", ["truncated_page", "identity_collision"])
def test_partial_run_with_structural_fault_is_failing(stores, monkeypatch, error_class):
    _put_point("fts", _iso(timedelta(hours=1)))
    monkeypatch.setattr(source_runs, "source_state", _ledger(source_runs.STATUS_PARTIAL, error_class, 810))
    assert _entry(_snap(stores), "fts")["status"] == "failing"


# ── FTS: the current plan year's ledger scope decides health and age ──────

CURRENT_SCOPE = f"year={NOW.year}"
PREVIOUS_SCOPE = f"year={NOW.year - 1}"


def _fts_run(scope, status, *, error_class="", accepted=0, when=None):
    run = source_runs.begin_run("fts", scope, "2026-12-06", owner="worker-a")
    source_runs.finish_run(run["run_key"], run["attempt"], status, error_class=error_class, error_detail=error_class)
    conn = indicators.connect()
    try:
        conn.execute(
            "UPDATE source_runs SET accepted=?, started_at=COALESCE(?, started_at), "
            "finished_at=COALESCE(?, finished_at) WHERE run_key=?",
            (accepted, when, when, run["run_key"]),
        )
        conn.commit()
    finally:
        conn.close()


def test_current_scope_ok_then_previous_rate_limit_is_not_failing(stores):
    _put_point("fts", _iso(timedelta(hours=1)))
    _fts_run(CURRENT_SCOPE, source_runs.STATUS_OK)
    _fts_run(PREVIOUS_SCOPE, source_runs.STATUS_FAILED, error_class="rate_limit")
    fts = _entry(_snap(stores), "fts")
    assert (fts["status"], fts["last_error_class"]) == ("fresh", "")


def test_current_scope_failed_then_previous_ok_is_failing(stores):
    _put_point("fts", _iso(timedelta(hours=1)))
    _fts_run(CURRENT_SCOPE, source_runs.STATUS_FAILED, error_class="rate_limit")
    _fts_run(PREVIOUS_SCOPE, source_runs.STATUS_OK)
    fts = _entry(_snap(stores), "fts")
    assert (fts["status"], fts["last_error_class"]) == ("failing", "rate_limit")


def test_fts_age_follows_the_current_scope_when_the_closing_year_is_newer(stores):
    # The closing year's rows were stored an hour ago; the current year last delivered five days ago.
    _put_point("fts", _iso(timedelta(hours=1)))
    _fts_run(CURRENT_SCOPE, source_runs.STATUS_OK, accepted=12, when=_iso(timedelta(days=5)))
    _fts_run(PREVIOUS_SCOPE, source_runs.STATUS_OK, accepted=3, when=_iso(timedelta(hours=1)))
    fts = _entry(_snap(stores), "fts")
    assert fts["age_s"] == 5 * 86400
    assert fts["fetched_at"] == _iso(timedelta(days=5))

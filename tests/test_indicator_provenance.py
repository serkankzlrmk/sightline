"""Indicator store v2: provenance columns, additive migration, validated writes."""

import json
import sqlite3

import pytest

from datasources import indicators

_V1_DDL = """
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
CREATE TABLE schema_migrations (
    version    INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    checksum   TEXT NOT NULL DEFAULT ''
);
INSERT INTO schema_migrations VALUES (1, 'source_run_ledger', '2026-11-01T00:00:00+00:00', '');
"""

_NEW_COLUMNS = ("source_url", "reference_period_start", "reference_period_end", "fetched_at")


@pytest.fixture()
def store(tmp_path, monkeypatch):
    db = tmp_path / "indicators.db"
    monkeypatch.setattr(indicators, "db_path", lambda: str(db), raising=False)
    indicators.reset_schema_cache()
    yield indicators
    indicators.reset_schema_cache()


def _fts_point(**overrides):
    fields = {
        "source": "fts",
        "indicator": "fts_requirements_revised",
        "country_iso3": "SDN",
        "value": 1.0,
        "unit": "USD",
        "measure_type": "flow",
        "source_tier": "tier_1_core",
        "as_of_date": "2026-12-31",
        "round": "1",
    }
    fields.update(overrides)
    return indicators.IndicatorPoint(**fields)


def _make_v1_db(tmp_path, *, meta, ingested_at, source, pre_add_columns=False):
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.executescript(_V1_DDL)
    conn.execute(
        "INSERT INTO indicator_points (source, indicator, country_iso3, measure_type, source_tier, as_of_date,"
        " unit, value, meta, ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            source,
            "x_indicator",
            "SDN",
            "stock",
            "tier_1_core",
            "2026-10-31",
            "individuals",
            5.0,
            json.dumps(meta),
            ingested_at,
        ),
    )
    if pre_add_columns:
        for col in _NEW_COLUMNS:
            conn.execute(f"ALTER TABLE indicator_points ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()
    return db


def _open(db, monkeypatch):
    monkeypatch.setattr(indicators, "db_path", lambda: str(db), raising=False)
    indicators.reset_schema_cache()
    return indicators.connect()


def test_store_fills_registry_citation_and_defaults(store):
    res = store.store_points([_fts_point()])
    row = store.latest(source="fts")[0]
    assert res == {"stored": 1, "skipped": 0}
    assert row["source_url"] == "https://fts.unocha.org/"
    assert (row["reference_period_start"], row["reference_period_end"]) == (row["as_of_date"], row["as_of_date"])
    assert row["fetched_at"].endswith("+00:00")


def test_store_keeps_explicit_provenance(store):
    store.store_points(
        [
            _fts_point(
                source_url="https://fts.unocha.org/plans/1/summary",
                reference_period_start="2026-01-01",
                reference_period_end="2026-12-31",
                fetched_at="2026-12-06T06:00:00Z",
            )
        ]
    )
    row = store.latest(source="fts")[0]
    assert row["source_url"] == "https://fts.unocha.org/plans/1/summary"
    assert (row["reference_period_start"], row["reference_period_end"]) == ("2026-01-01", "2026-12-31")
    assert row["fetched_at"] == "2026-12-06T06:00:00+00:00"


def test_store_rejects_credential_url(store):
    p = _fts_point(source_url="https://api.hpc.tools/v2/public/plan?token=x")
    assert store.store_points([p]) == {"stored": 0, "skipped": 1}


def test_store_rejects_unregistered_source_without_url(store):
    p = _fts_point(source="mystery_feed")
    assert store.store_points([p]) == {"stored": 0, "skipped": 1}


def test_ledger_write_counts_provenance_reject(store):
    conn = store.connect()
    try:
        out = store.store_points_with_ledger(
            conn, [_fts_point(reference_period_start="2026-12-31", reference_period_end="2026-01-01")]
        )
    finally:
        conn.close()
    assert out["rejected"] == 1 and out["stored"] == 0


def test_migration_v2_adds_columns_and_backfills(tmp_path, monkeypatch):
    db = _make_v1_db(
        tmp_path,
        meta={
            "source_url": "https://hapi.humdata.org/x?location_code=SDN",
            "period_start": "2026-10-01",
            "period_end": "2026-10-31",
        },
        ingested_at="2026-11-01T06:00:00+00:00",
        source="wfp_vam",
    )
    conn = _open(db, monkeypatch)
    row = conn.execute("SELECT * FROM indicator_points").fetchone()
    assert row["fetched_at"] == "2026-11-01T06:00:00+00:00"
    assert (row["reference_period_start"], row["reference_period_end"]) == ("2026-10-01", "2026-10-31")
    assert row["source_url"] == "https://hapi.humdata.org/x?location_code=SDN"
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert conn.execute("SELECT name FROM schema_migrations WHERE version=2").fetchone()[0] == "indicator_provenance"
    conn.close()


def test_migration_backfills_registry_citation_when_meta_has_none(tmp_path, monkeypatch):
    db = _make_v1_db(tmp_path, meta={}, ingested_at="2026-11-01T06:00:00+00:00", source="fts")
    conn = _open(db, monkeypatch)
    row = conn.execute("SELECT * FROM indicator_points").fetchone()
    assert row["source_url"] == "https://fts.unocha.org/"
    assert (row["reference_period_start"], row["reference_period_end"]) == ("2026-10-31", "2026-10-31")
    conn.close()


def test_migration_ignores_unsafe_meta_url(tmp_path, monkeypatch):
    db = _make_v1_db(
        tmp_path,
        meta={"source_url": "https://hapi.humdata.org/x?app_identifier=abc"},
        ingested_at="2026-11-01T06:00:00+00:00",
        source="hdx",
    )
    conn = _open(db, monkeypatch)
    assert conn.execute("SELECT source_url FROM indicator_points").fetchone()[0] == "https://data.humdata.org/"
    conn.close()


def test_migration_tolerates_existing_columns(tmp_path, monkeypatch):
    db = _make_v1_db(tmp_path, meta={}, ingested_at="2026-11-01T06:00:00+00:00", source="fts", pre_add_columns=True)
    conn = _open(db, monkeypatch)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert conn.execute("SELECT fetched_at FROM indicator_points").fetchone()[0] == "2026-11-01T06:00:00+00:00"
    conn.close()


def test_backfill_is_idempotent(store):
    store.store_points([_fts_point()])
    conn = store.connect()
    try:
        assert store.backfill_provenance(conn) == {"fetched_at": 0, "reference_period": 0, "source_url": 0}
    finally:
        conn.close()


def test_latest_view_exposes_provenance_columns(store):
    store.store_points([_fts_point(source_url="https://fts.unocha.org/plans/1/summary")])
    assert store.latest(source="fts")[0]["source_url"] == "https://fts.unocha.org/plans/1/summary"


def test_business_key_unchanged_by_provenance(store):
    assert store.business_key(_fts_point()) == store.business_key(
        _fts_point(source_url="https://fts.unocha.org/plans/1/summary")
    )


def test_migration_survives_malformed_meta(tmp_path, monkeypatch):
    db = _make_v1_db(tmp_path, meta={}, ingested_at="2026-11-01T06:00:00+00:00", source="fts")
    raw = sqlite3.connect(db)
    raw.execute("UPDATE indicator_points SET meta = 'not json'")
    raw.commit()
    raw.close()
    conn = _open(db, monkeypatch)
    row = conn.execute("SELECT * FROM indicator_points").fetchone()
    assert (row["reference_period_start"], row["reference_period_end"]) == ("2026-10-31", "2026-10-31")
    assert row["source_url"] == "https://fts.unocha.org/"
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    conn.close()

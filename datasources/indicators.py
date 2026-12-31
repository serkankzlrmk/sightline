"""
datasources/indicators.py — structured indicator store (the deterministic core).

Owner brief (docs/DATA_SOURCES_BRIEF_TR.md §3) requires the pipeline to keep
three hard tiers apart instead of dumping every source into one vector pool:

    tier_1_core       exact numbers (population, budget, damage, FX) — the only
                      tier SITREP may quote as facts
    tier_2_context    analytical background / cause-effect
    tier_3_telemetry  unverified early-warning signals — reports must show them
                      in a separate block marked "awaiting field verification"

This module is the store those points land in. It is deliberately separate from
the report corpus (reliefweb.db): reports are qualitative text and chunks;
indicators are typed, dated, place-anchored numbers.

Mandatory metadata per point (all validated on write):
    source_tier, as_of_date, measure_type, admin_pcode  (+ country_iso3)

Design rules enforced here (and mirrored in docs/DATA_INTEGRATION_PLAN.md):
* No point without a tier, an as-of date and a measure type.
* `stock` and `flow` never mix in one aggregate; `individuals` vs `cases` is
  carried in `unit`, not silently summed.
* Rounds/periods are part of the identity — different survey rounds never merge.
* Writes are idempotent: the same (source, indicator, place, round, as_of)
  updates its value instead of duplicating rows.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from datasources import provenance as _prov

logger = logging.getLogger(__name__)

TIERS = ("tier_1_core", "tier_2_context", "tier_3_telemetry")
MEASURE_TYPES = ("stock", "flow", "index", "signal", "rate")

# Returnee series count people who returned DURING the reference period
# (UNHCR returns are annual). They are flows, never a population present at a
# date; older stores labelled them `stock`, which `_ensure_schema` corrects.
FLOW_RETURN_INDICATORS = ("hdx_returnees_total", "unhcr_returned_refugees", "unhcr_returned_idps")

# OCHA FTS donor breakdown of one plan (JSON in meta, not a series): never shown as a figure.
FTS_DONOR_INDICATOR = "fts_funding_donors_usd"

# Indicators that measure the same quantity in a country but come from
# different publishers. Each publisher's figure stays tier_1 (it is that
# publisher's official number), but when the newest national readings disagree
# by more than a threshold the disagreement is reported, so a reader never
# quotes one figure as "the" number without seeing the others.
COMPARABLE_MEASURES: dict[str, dict] = {
    "idps": {
        "label": "Internally displaced people (stock)",
        "indicators": ("dtm_idp_caseload", "hdx_idps_total", "unhcr_idps"),
        # IDMC splits its stock by cause; the comparable figure is their sum at
        # IDMC's newest reference date.
        "summed": {"idmc_idps_total": ("idmc_idps_conflict", "idmc_idps_disaster")},
    },
}
DEFAULT_DISCREPANCY_PCT = 15.0
# Rolling retention for indicator_points, by as_of_date (see purge_old_points).
DEFAULT_RETENTION_DAYS = 365
DISCREPANCY_GUIDANCE = (
    "Official sources disagree on this quantity. Quote each figure with its source and "
    "as_of_date; do not average them or silently pick one. Different reference dates and "
    "definitions (e.g. IDMC adds conflict and disaster IDPs, DTM counts its assessed "
    "caseload) explain part of the gap."
)

_ISO3_RE = re.compile(r"^[A-Z]{3}$")
# Non-country places that legitimately appear as country_iso3.
_SPECIAL_ISO3 = {"WLD", "GLOBAL", "REG", "XKX"}

_SCHEMA_READY = False
_SCHEMA_LOCK = __import__("threading").Lock()


_DB_OVERRIDE: str | None = None


def configure(path: str) -> None:
    """Bind the indicator store to a specific DB (called by the MCP app)."""
    global _DB_OVERRIDE
    _DB_OVERRIDE = str(path) if path else None
    reset_schema_cache()


def db_path() -> str:
    """Indicator DB path: explicit override > INDICATORS_DB_PATH > DB_PATH sibling > default.

    The DB_PATH sibling rule matters in containers: the evidence volume is mounted
    at /app/data, and a bare "indicators.db" would land in the working directory
    where the MCP reader never looks.
    """
    if _DB_OVERRIDE:
        return _DB_OVERRIDE
    explicit = os.getenv("INDICATORS_DB_PATH", "").strip()
    if explicit:
        return explicit
    corpus = os.getenv("DB_PATH", "").strip()
    if corpus:
        return str(Path(corpus).with_name("indicators.db"))
    return "indicators.db"


def _connect() -> sqlite3.Connection:
    path = db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    _ensure_schema(conn)
    return conn


def connect() -> sqlite3.Connection:
    """Public connection to the indicator store (schema ensured).

    The schema owner is this module; other modules (e.g. datasources.source_runs)
    must use this entry point instead of opening the SQLite file directly.
    """
    return _connect()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        # Views are CREATE ... IF NOT EXISTS, so an older definition survives
        # forever on existing databases. Drop v_country_displacement when its
        # stored SQL predates the idmc_*/unhcr_* indicators so the extended
        # view below takes effect.
        existing_view = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = 'v_country_displacement'"
        ).fetchone()
        if existing_view is not None and "idmc_" not in (existing_view["sql"] or ""):
            conn.execute("DROP VIEW v_country_displacement")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS indicator_points (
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
            CREATE INDEX IF NOT EXISTS idx_ind_lookup
                ON indicator_points(indicator, country_iso3, as_of_date DESC);
            CREATE INDEX IF NOT EXISTS idx_ind_source ON indicator_points(source);
            CREATE INDEX IF NOT EXISTS idx_ind_tier ON indicator_points(source_tier);
            CREATE INDEX IF NOT EXISTS idx_ind_country ON indicator_points(country_iso3);

            -- Country displacement board: newest row per displacement indicator.
            CREATE VIEW IF NOT EXISTS v_country_displacement AS
            SELECT country_iso3, indicator, value, unit, as_of_date, source, source_tier
            FROM v_latest_indicator
            WHERE indicator IN (
                'dtm_idp_caseload', 'hdx_idps_total',
                'hdx_refugees_hosted', 'hdx_refugees_origin', 'hdx_returnees_total',
                'idmc_idps_conflict', 'idmc_idps_disaster',
                'idmc_new_displacements_conflict', 'idmc_new_displacements_disaster',
                'unhcr_refugees_origin', 'unhcr_asylum_seekers_origin', 'unhcr_idps',
                'unhcr_returned_refugees', 'unhcr_returned_idps',
                'unhcr_stateless', 'unhcr_ooc'
            );

            -- One row per country: the numbers the read layer/brief needs, pivoted.
            CREATE VIEW IF NOT EXISTS v_country_indicator_overview AS
            SELECT
                country_iso3,
                MAX(CASE WHEN indicator = 'fts_requirements_revised' THEN value END) AS funding_requirements_usd,
                MAX(CASE WHEN indicator = 'dtm_idp_caseload' THEN value END) AS idp_dtm,
                MAX(CASE WHEN indicator = 'hdx_idps_total' THEN value END) AS idp_hdx,
                MAX(CASE WHEN indicator = 'hdx_refugees_origin' THEN value END) AS refugees_origin,
                MAX(CASE WHEN indicator = 'hdx_refugees_hosted' THEN value END) AS refugees_hosted,
                MAX(CASE WHEN indicator = 'hdx_returnees_total' THEN value END) AS returnees,
                MAX(as_of_date) AS latest_as_of,
                COUNT(DISTINCT source) AS sources
            FROM v_latest_indicator
            GROUP BY country_iso3;

            -- Per source/indicator freshness: how old is the newest reading?
            CREATE VIEW IF NOT EXISTS v_indicator_freshness AS
            SELECT
                source,
                indicator,
                COUNT(DISTINCT country_iso3) AS countries,
                MAX(as_of_date) AS latest_as_of,
                CAST(julianday('now') - julianday(MAX(as_of_date)) AS INTEGER) AS age_days
            FROM indicator_points
            GROUP BY source, indicator;

            -- Latest point per (source, indicator, place, round): what reports
            -- and the agent read. Never aggregates across tiers.
            CREATE VIEW IF NOT EXISTS v_latest_indicator AS
            SELECT p.* FROM indicator_points p
            JOIN (
                SELECT source, indicator, country_iso3, admin_pcode, round,
                       MAX(as_of_date) AS newest
                FROM indicator_points
                GROUP BY source, indicator, country_iso3, admin_pcode, round
            ) latest
              ON p.source = latest.source
             AND p.indicator = latest.indicator
             AND p.country_iso3 = latest.country_iso3
             AND p.admin_pcode = latest.admin_pcode
             AND p.round = latest.round
             AND p.as_of_date = latest.newest;

            -- ── Ingest run ledger (A04) ──────────────────────────────────
            -- Additive tables: existing readers never query them, an older
            -- image keeps working after they exist, and a rollback only has to
            -- ignore them. DDL lives here because this module owns indicators.db
            -- (docs/SCHEMA_OWNERSHIP_A03.md). See datasources/source_runs.py for
            -- the operational API.
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version    INTEGER PRIMARY KEY,
                name       TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                checksum   TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS source_runs (
                run_key          TEXT    NOT NULL,
                attempt          INTEGER NOT NULL,
                source           TEXT    NOT NULL,
                scope            TEXT    NOT NULL,
                window           TEXT    NOT NULL,
                status           TEXT    NOT NULL,
                started_at       TEXT    NOT NULL,
                finished_at      TEXT    NOT NULL DEFAULT '',
                cursor_before    TEXT    NOT NULL DEFAULT '',
                cursor_after     TEXT    NOT NULL DEFAULT '',
                upstream_status  TEXT    NOT NULL DEFAULT '',
                pages            INTEGER NOT NULL DEFAULT 0,
                accepted         INTEGER NOT NULL DEFAULT 0,
                rejected         INTEGER NOT NULL DEFAULT 0,
                duplicates       INTEGER NOT NULL DEFAULT 0,
                corrected        INTEGER NOT NULL DEFAULT 0,
                collisions       INTEGER NOT NULL DEFAULT 0,
                error_class      TEXT    NOT NULL DEFAULT '',
                error_detail     TEXT    NOT NULL DEFAULT '',
                lease_owner      TEXT    NOT NULL DEFAULT '',
                lease_expires_at TEXT    NOT NULL DEFAULT '',
                PRIMARY KEY (run_key, attempt)
            );
            CREATE INDEX IF NOT EXISTS idx_source_runs_source_time
                ON source_runs(source, started_at DESC);
            CREATE TABLE IF NOT EXISTS source_run_pages (
                run_key          TEXT    NOT NULL,
                attempt          INTEGER NOT NULL,
                page_index       INTEGER NOT NULL,
                status           TEXT    NOT NULL,
                cursor_before    TEXT    NOT NULL DEFAULT '',
                cursor_after     TEXT    NOT NULL DEFAULT '',
                upstream_status  TEXT    NOT NULL DEFAULT '',
                rows_seen        INTEGER NOT NULL DEFAULT 0,
                accepted         INTEGER NOT NULL DEFAULT 0,
                rejected         INTEGER NOT NULL DEFAULT 0,
                duplicates       INTEGER NOT NULL DEFAULT 0,
                corrected        INTEGER NOT NULL DEFAULT 0,
                collisions       INTEGER NOT NULL DEFAULT 0,
                payload_sha256   TEXT    NOT NULL DEFAULT '',
                fetched_at       TEXT    NOT NULL DEFAULT '',
                durable_at       TEXT    NOT NULL DEFAULT '',
                error_class      TEXT    NOT NULL DEFAULT '',
                error_detail     TEXT    NOT NULL DEFAULT '',
                PRIMARY KEY (run_key, attempt, page_index)
            );
            CREATE TABLE IF NOT EXISTS source_leases (
                source     TEXT NOT NULL,
                scope      TEXT NOT NULL,
                owner      TEXT NOT NULL,
                run_key    TEXT NOT NULL,
                acquired_at TEXT NOT NULL,
                renewed_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                PRIMARY KEY (source, scope)
            );
            CREATE TABLE IF NOT EXISTS source_cursors (
                source             TEXT NOT NULL,
                scope              TEXT NOT NULL,
                cursor             TEXT NOT NULL DEFAULT '',
                run_key            TEXT NOT NULL DEFAULT '',
                updated_at         TEXT NOT NULL DEFAULT '',
                observation_max    TEXT NOT NULL DEFAULT '',
                last_success_at    TEXT NOT NULL DEFAULT '',
                last_attempt_at    TEXT NOT NULL DEFAULT '',
                last_attempt_status TEXT NOT NULL DEFAULT '',
                last_error_class   TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (source, scope)
            );
            CREATE VIEW IF NOT EXISTS v_source_ingest_state AS
            SELECT r.source, r.run_key, r.attempt, r.status, r.started_at, r.finished_at,
                   r.cursor_after, r.upstream_status, r.pages, r.accepted, r.rejected,
                   r.duplicates, r.corrected, r.collisions, r.error_class
            FROM source_runs r
            WHERE NOT EXISTS (
                SELECT 1 FROM source_runs r2
                WHERE r2.source = r.source
                  AND (r2.started_at > r.started_at
                       OR (r2.started_at = r.started_at AND r2.attempt > r.attempt))
            );
            """
        )
        # Idempotent data fix: returnee series are flows (see FLOW_RETURN_INDICATORS).
        placeholders = ",".join("?" for _ in FLOW_RETURN_INDICATORS)
        conn.execute(
            f"UPDATE indicator_points SET measure_type = 'flow' "
            f"WHERE measure_type = 'stock' AND indicator IN ({placeholders})",
            FLOW_RETURN_INDICATORS,
        )
        # Additive migration marker: one integer version, applied exactly once.
        current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current_version < 1:
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at, checksum) VALUES (?,?,?,?)",
                (1, "source_run_ledger", datetime.now(UTC).isoformat(timespec="seconds"), ""),
            )
            conn.execute("PRAGMA user_version=1")
        conn.commit()
        if int(conn.execute("PRAGMA user_version").fetchone()[0]) < 2:
            _migrate_v2_provenance(conn)
        _SCHEMA_READY = True


_PROVENANCE_COLUMNS = ("source_url", "reference_period_start", "reference_period_end", "fetched_at")


def _migrate_v2_provenance(conn: sqlite3.Connection) -> None:
    """Additive v2: provenance columns + one-time backfill (docs/LOCAL_FIRST_ROADMAP_TR.md §2.3).

    Web, MCP and ingest may all open the store first after a deploy, so the
    column check is repeated under BEGIN IMMEDIATE and a concurrently added
    column ("duplicate column name") counts as already applied. An older image
    simply ignores the extra columns; rows it writes keep '' and the read path
    falls back (provenance.provenance_block).
    """
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if int(conn.execute("PRAGMA user_version").fetchone()[0]) >= 2:
            conn.rollback()
            return
        existing = {r[1] for r in conn.execute("PRAGMA table_info(indicator_points)")}
        for column in _PROVENANCE_COLUMNS:
            if column in existing:
                continue
            try:
                conn.execute(f"ALTER TABLE indicator_points ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        backfill_provenance(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at, checksum) VALUES (?,?,?,?)",
            (2, "indicator_provenance", _utcnow_iso(), ""),
        )
        conn.execute("PRAGMA user_version=2")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def backfill_provenance(conn: sqlite3.Connection) -> dict:
    """Fill empty provenance columns from meta / as-of / ingested_at / registry (idempotent).

    Runs inside the caller's transaction; returns rows updated per field.
    A meta URL is only copied when it passes the source_url rules; otherwise the
    registry citation URL is used. Sources with neither keep '' and are served
    with provenance_complete=False. Malformed meta JSON is treated as empty, so
    one bad row can never block the migration (and with it every connect()).
    """
    fetched = conn.execute("UPDATE indicator_points SET fetched_at = ingested_at WHERE fetched_at = ''").rowcount
    period = conn.execute(
        """
        UPDATE indicator_points SET
            reference_period_start = COALESCE(
                NULLIF(CASE WHEN json_valid(meta) THEN json_extract(meta, '$.period_start') END, ''), as_of_date),
            reference_period_end   = COALESCE(
                NULLIF(CASE WHEN json_valid(meta) THEN json_extract(meta, '$.period_end') END, ''), as_of_date)
        WHERE reference_period_start = '' OR reference_period_end = ''
        """
    ).rowcount
    urls = 0
    rows = conn.execute(
        "SELECT id, source, CASE WHEN json_valid(meta) THEN json_extract(meta, '$.source_url') END AS meta_url"
        " FROM indicator_points WHERE source_url = ''"
    ).fetchall()
    for row in rows:
        row_id, source, meta_url = row[0], row[1], row[2]
        url = ""
        if meta_url:
            try:
                url = _prov.validate_source_url(str(meta_url))
            except ValueError:
                url = ""
        if not url:
            try:
                url = _prov.resolve_source_url(source, "")
            except ValueError:
                continue
        conn.execute("UPDATE indicator_points SET source_url = ? WHERE id = ?", (url, row_id))
        urls += 1
    return {"fetched_at": fetched, "reference_period": period, "source_url": urls}


def reset_schema_cache() -> None:
    """Test helper: force schema re-initialisation after switching DB path."""
    global _SCHEMA_READY
    with _SCHEMA_LOCK:
        _SCHEMA_READY = False


# ── Validation ─────────────────────────────────────────────────────────────


class IndicatorValidationError(ValueError):
    """Raised when a point violates the mandatory metadata contract."""


def _validate_date(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError) as exc:
        raise IndicatorValidationError(f"as_of_date must be YYYY-MM-DD, got {value!r}") from exc


def _validate_iso3(value: str) -> str:
    v = (value or "").strip().upper()
    if v in _SPECIAL_ISO3:
        return v
    if not _ISO3_RE.match(v):
        raise IndicatorValidationError(f"country_iso3 must be ISO3 (e.g. SDN), got {value!r}")
    return v


def _validate_admin_pcode(value: str) -> str:
    """Admin p-codes are uppercase alphanumerics with dashes; case-insensitive."""
    v = (value or "").strip().upper()
    if not v:
        return ""
    if not re.match(r"^[A-Z0-9][A-Z0-9\-]{0,31}$", v):
        raise IndicatorValidationError(f"admin_pcode has invalid characters: {value!r}")
    return v


@dataclass
class IndicatorPoint:
    source: str
    indicator: str
    country_iso3: str
    value: float | None = None
    unit: str = ""
    admin_pcode: str = ""
    measure_type: str = "stock"
    source_tier: str = "tier_1_core"
    as_of_date: str = ""
    round: str = ""
    value_text: str = ""
    meta: dict = field(default_factory=dict)
    # Provenance contract (datasources/provenance.py). Empty values resolve to
    # the registry citation URL, the as-of date and the write time.
    source_url: str = ""
    reference_period_start: str = ""
    reference_period_end: str = ""
    fetched_at: str = ""


# ── Writes ─────────────────────────────────────────────────────────────────


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _validated_values(point: IndicatorPoint, now: str | None = None) -> dict:
    """Validate one point and return the bound row values (raises on invalid)."""
    if point.source_tier not in TIERS:
        raise IndicatorValidationError(f"unknown source_tier {point.source_tier!r}")
    if point.measure_type not in MEASURE_TYPES:
        raise IndicatorValidationError(f"unknown measure_type {point.measure_type!r}")
    if not point.source or not point.indicator:
        raise IndicatorValidationError("source and indicator are required")
    as_of = _validate_date(point.as_of_date)
    try:
        source_url = _prov.resolve_source_url(point.source, point.source_url)
        period_start, period_end = _prov.resolve_reference_period(
            as_of, point.reference_period_start, point.reference_period_end
        )
        fetched_at = _prov.resolve_fetched_at(point.fetched_at, now or _utcnow_iso())
    except ValueError as exc:
        raise IndicatorValidationError(str(exc)) from exc
    return {
        "source": point.source,
        "indicator": point.indicator,
        "country_iso3": _validate_iso3(point.country_iso3),
        "admin_pcode": _validate_admin_pcode(point.admin_pcode),
        "measure_type": point.measure_type,
        "source_tier": point.source_tier,
        "as_of_date": as_of,
        "round": str(point.round or ""),
        "unit": point.unit,
        "value": point.value,
        "value_text": point.value_text,
        "meta": json.dumps(point.meta or {}, default=str),
        "source_url": source_url,
        "reference_period_start": period_start,
        "reference_period_end": period_end,
        "fetched_at": fetched_at,
    }


def business_key(point: IndicatorPoint) -> tuple:
    """Validated business identity for one point (matches the UNIQUE constraint).

    Raises IndicatorValidationError for an invalid point, so callers can count
    rejected rows without writing them.
    """
    values = _validated_values(point)
    return (
        values["source"],
        values["indicator"],
        values["country_iso3"],
        values["admin_pcode"],
        values["round"],
        values["as_of_date"],
    )


def _upsert_values(conn: sqlite3.Connection, values: dict, now: str) -> None:
    conn.execute(
        """
        INSERT INTO indicator_points
            (source, indicator, country_iso3, admin_pcode, measure_type,
             source_tier, as_of_date, round, unit, value, value_text, meta, ingested_at,
             source_url, reference_period_start, reference_period_end, fetched_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(source, indicator, country_iso3, admin_pcode, round, as_of_date)
        DO UPDATE SET
            measure_type = excluded.measure_type,
            source_tier  = excluded.source_tier,
            unit         = excluded.unit,
            value        = excluded.value,
            value_text   = excluded.value_text,
            meta         = excluded.meta,
            ingested_at  = excluded.ingested_at,
            source_url   = excluded.source_url,
            reference_period_start = excluded.reference_period_start,
            reference_period_end   = excluded.reference_period_end,
            fetched_at   = excluded.fetched_at
        """,
        (
            values["source"],
            values["indicator"],
            values["country_iso3"],
            values["admin_pcode"],
            values["measure_type"],
            values["source_tier"],
            values["as_of_date"],
            values["round"],
            values["unit"],
            values["value"],
            values["value_text"],
            values["meta"],
            now,
            values["source_url"],
            values["reference_period_start"],
            values["reference_period_end"],
            values["fetched_at"],
        ),
    )


def store_points(points: list[IndicatorPoint]) -> dict:
    """Validate and upsert indicator points. Returns {"stored": n, "skipped": k}.

    Invalid points are skipped (and counted), never silently coerced — a bad
    tier or date must fail loudly in the caller's logs while the good points
    still land. Replaying the same identity updates the row instead of
    duplicating it.
    """
    if not points:
        return {"stored": 0, "skipped": 0}
    stored = 0
    skipped = 0
    now = datetime.now(UTC).isoformat(timespec="seconds")
    conn = _connect()
    try:
        with conn:
            for p in points:
                try:
                    values = _validated_values(p, now)
                except IndicatorValidationError as exc:
                    skipped += 1
                    logger.warning("indicator point skipped (%s): %s", p.indicator, exc)
                    continue
                _upsert_values(conn, values, now)
                stored += 1
    finally:
        conn.close()
    return {"stored": stored, "skipped": skipped}


def store_points_with_ledger(conn: sqlite3.Connection, points: list[IndicatorPoint], now: str | None = None) -> dict:
    """Classify and upsert points inside the CALLER's transaction.

    Used by datasources.source_runs.record_page so the page rows, the
    classification counters and the advanced cursor commit atomically: a crash
    can never persist a cursor past rows that did not land, nor rows without the
    page/cursor record.

    Returns accepted (new business keys), duplicates (same key + value),
    corrected (same key, changed value), rejected (invalid rows), stored
    (rows written, = accepted + duplicates + corrected) and rejected_details.
    """
    timestamp = now or datetime.now(UTC).isoformat(timespec="seconds")
    accepted = duplicates = corrected = rejected = collisions = stored = 0
    rejected_details: list[str] = []
    seen: dict[tuple, tuple] = {}
    for p in points:
        try:
            values = _validated_values(p, timestamp)
        except IndicatorValidationError as exc:
            rejected += 1
            rejected_details.append(f"{p.indicator}: {exc}")
            continue
        key = (
            values["source"],
            values["indicator"],
            values["country_iso3"],
            values["admin_pcode"],
            values["round"],
            values["as_of_date"],
        )
        fingerprint = (values["value"], values["value_text"])
        if key in seen:
            if seen[key] == fingerprint:
                duplicates += 1
            else:
                # Two distinct provider rows collapsed onto the same business key
                # (e.g. two FTS plans without plan_id in the identity). Never let
                # the later row silently overwrite the earlier one: keep the
                # first, count the collision, and let the run surface as partial.
                collisions += 1
                rejected_details.append(f"{values['indicator']} {values['country_iso3']}: identity collision")
            continue
        seen[key] = fingerprint
        existing = conn.execute(
            "SELECT value, value_text FROM indicator_points "
            "WHERE source=? AND indicator=? AND country_iso3=? AND admin_pcode=? AND round=? AND as_of_date=?",
            key,
        ).fetchone()
        if existing is None:
            accepted += 1
        elif existing[0] == values["value"] and existing[1] == values["value_text"]:
            duplicates += 1
        else:
            corrected += 1
        _upsert_values(conn, values, timestamp)
        stored += 1
    return {
        "stored": stored,
        "accepted": accepted,
        "duplicates": duplicates,
        "corrected": corrected,
        "collisions": collisions,
        "rejected": rejected,
        "rejected_details": rejected_details,
    }


# ── Reads ──────────────────────────────────────────────────────────────────


def latest(
    *,
    indicator: str | None = None,
    country_iso3: str | None = None,
    source: str | None = None,
    tier: str | None = None,
    limit: int = 200,
) -> list[dict]:
    """Latest readings from the view, filtered; tier never blends silently."""
    sql = "SELECT * FROM v_latest_indicator WHERE 1=1"
    params: list = []
    if indicator:
        sql += " AND indicator = ?"
        params.append(indicator)
    if country_iso3:
        sql += " AND country_iso3 = ?"
        params.append(country_iso3.upper())
    if source:
        sql += " AND source = ?"
        params.append(source)
    if tier:
        if tier not in TIERS:
            raise IndicatorValidationError(f"unknown tier {tier!r}")
        sql += " AND source_tier = ?"
        params.append(tier)
    sql += " ORDER BY as_of_date DESC, id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 1000)))
    conn = _connect()
    try:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def read_points(
    *,
    country_iso3: str = "",
    source: str = "",
    indicator: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """Read every indicator row, filtered and paginated (read-only access)."""
    limit = max(1, min(int(limit or 100), 300))
    conn = _connect()
    try:
        where = " WHERE 1=1"
        params: list = []
        if country_iso3:
            where += " AND country_iso3 = ?"
            params.append(_validate_iso3(country_iso3) or country_iso3.upper())
        if source:
            where += " AND source = ?"
            params.append(source)
        if indicator:
            where += " AND indicator = ?"
            params.append(indicator)
        offset = max(0, int(offset or 0))
        total = conn.execute(f"SELECT COUNT(*) FROM indicator_points{where}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT source, indicator, country_iso3, admin_pcode, measure_type, value, unit, "
            f"source_tier, as_of_date, round, meta, source_url, reference_period_start, "
            f"reference_period_end, fetched_at, ingested_at FROM indicator_points{where} "
            "ORDER BY as_of_date DESC, country_iso3, id LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return {
            "items": [_with_provenance(dict(r)) for r in rows],
            "total": int(total),
        }
    finally:
        conn.close()


def country_sources(country_iso3: str) -> list[dict]:
    """Every (source, source_tier) pair with at least one row for the country."""
    iso = (country_iso3 or "").strip().upper()
    if not iso:
        return []
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT DISTINCT source, source_tier FROM indicator_points WHERE country_iso3 = ? ORDER BY source, source_tier",
            (iso,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


_RAW_PROVENANCE_KEYS = ("source_url", "reference_period_start", "reference_period_end", "fetched_at", "ingested_at")


def _with_provenance(row: dict) -> dict:
    """Replace the raw provenance columns with the read-side provenance block."""
    block = _prov.provenance_block(row)
    item = {k: v for k, v in row.items() if k not in _RAW_PROVENANCE_KEYS}
    item.update({k: v for k, v in block.items() if k != "source"})
    return item


def summary() -> dict:
    """Store snapshot for the admin view: volumes, tiers, freshness."""
    conn = _connect()
    try:
        total = conn.execute("SELECT COUNT(*) AS c FROM indicator_points").fetchone()["c"]
        by_tier = {
            r["source_tier"]: r["c"]
            for r in conn.execute("SELECT source_tier, COUNT(*) AS c FROM indicator_points GROUP BY source_tier")
        }
        by_measure = {
            r["measure_type"]: r["c"]
            for r in conn.execute("SELECT measure_type, COUNT(*) AS c FROM indicator_points GROUP BY measure_type")
        }
        by_source = [
            {"source": r["source"], "count": r["c"], "latest": r["latest"]}
            for r in conn.execute(
                "SELECT source, COUNT(*) AS c, MAX(as_of_date) AS latest "
                "FROM indicator_points GROUP BY source ORDER BY c DESC LIMIT 15"
            )
        ]
        countries = conn.execute("SELECT COUNT(DISTINCT country_iso3) AS c FROM indicator_points").fetchone()["c"]
        return {
            "points": int(total),
            "countries": int(countries),
            "by_tier": by_tier,
            "by_measure_type": by_measure,
            "by_source": by_source,
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("indicator summary failed: %s", exc)
        return {}
    finally:
        conn.close()


DEFAULT_SOURCE_STALE_DAYS = {
    "fts": 45,
    "hdx": 420,
    "iom_dtm": 420,
    "unhcr_population": 420,
    "idmc": 420,
}


def source_stale_thresholds(default_days: int = 30) -> dict[str, int]:
    """Per-source freshness thresholds (JSON env, else sensible defaults).

    Funding plans (FTS) are refreshed constantly; displacement (HDX/DTM) is
    published quarterly/annually, so a single 45-day rule would fail every week.
    """
    import json as _json
    import os as _os

    raw = _os.getenv("DQ_SOURCE_STALE_DAYS", "").strip()
    merged = dict(DEFAULT_SOURCE_STALE_DAYS)
    if raw:
        try:
            merged.update({str(k): int(v) for k, v in _json.loads(raw).items()})
        except (ValueError, TypeError, AttributeError):
            pass
    return merged


def discrepancy_threshold_pct() -> float:
    try:
        return float(os.getenv("DQ_SOURCE_DISCREPANCY_PCT", str(DEFAULT_DISCREPANCY_PCT)))
    except ValueError:
        return DEFAULT_DISCREPANCY_PCT


def source_discrepancies(country_iso3: str = "", threshold_pct: float | None = None) -> list[dict]:
    """Countries where sources disagree on the same quantity (see COMPARABLE_MEASURES).

    Uses the newest national-level reading (admin_pcode == '') per indicator.
    The spread is (max - min) / max; readings are listed with their dates so the
    reader can see whether a difference is a timing gap or a definitional one.
    """
    threshold = discrepancy_threshold_pct() if threshold_pct is None else float(threshold_pct)
    wanted: set[str] = set()
    for spec in COMPARABLE_MEASURES.values():
        wanted.update(spec["indicators"])
        for parts in spec.get("summed", {}).values():
            wanted.update(parts)
    placeholders = ",".join("?" for _ in wanted)
    sql = (
        "SELECT indicator, country_iso3, source, source_tier, value, as_of_date, id "
        f"FROM v_latest_indicator WHERE admin_pcode = '' AND value IS NOT NULL AND indicator IN ({placeholders})"
    )
    params: list = sorted(wanted)
    if country_iso3:
        sql += " AND country_iso3 = ?"
        params.append(country_iso3.strip().upper())
    conn = _connect()
    try:
        rows = [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()

    # Newest reading per (country, indicator): several survey rounds can be latest in their own round.
    newest: dict[tuple[str, str], dict] = {}
    for r in rows:
        key = (r["country_iso3"], r["indicator"])
        prev = newest.get(key)
        if prev is None or (r["as_of_date"], r["id"]) > (prev["as_of_date"], prev["id"]):
            newest[key] = r

    found: list[dict] = []
    countries = sorted({c for c, _ in newest})
    for measure, spec in COMPARABLE_MEASURES.items():
        for country in countries:
            readings = []
            for ind in spec["indicators"]:
                r = newest.get((country, ind))
                if r:
                    readings.append(
                        {
                            "indicator": ind,
                            "source": r["source"],
                            "tier": r["source_tier"],
                            "value": float(r["value"]),
                            "as_of_date": r["as_of_date"],
                        }
                    )
            for name, parts in spec.get("summed", {}).items():
                part_rows = [newest[(country, p)] for p in parts if (country, p) in newest]
                if not part_rows:
                    continue
                as_of = max(pr["as_of_date"] for pr in part_rows)
                same_date = [pr for pr in part_rows if pr["as_of_date"] == as_of]
                readings.append(
                    {
                        "indicator": name,
                        "source": same_date[0]["source"],
                        "tier": same_date[0]["source_tier"],
                        "value": float(sum(pr["value"] for pr in same_date)),
                        "as_of_date": as_of,
                        "components": sorted(pr["indicator"] for pr in same_date),
                    }
                )
            if len(readings) < 2:
                continue
            values = [rd["value"] for rd in readings]
            high = max(values)
            if high <= 0:
                continue
            spread = (high - min(values)) / high * 100
            if spread <= threshold:
                continue
            found.append(
                {
                    "measure": measure,
                    "label": spec["label"],
                    "country_iso3": country,
                    "readings": sorted(readings, key=lambda rd: rd["value"], reverse=True),
                    "spread_pct": round(spread, 1),
                    "threshold_pct": threshold,
                    "guidance": DISCREPANCY_GUIDANCE,
                }
            )
    return found


def quality_report(stale_days: int = 30) -> dict:
    """Data-quality snapshot: stale points, missing p-codes, tier conflicts.

    - `stale_sources`: sources whose newest point is older than `stale_days`
    - `missing_pcode`: points with no admin p-code (country-level only)
    - `tier_conflicts`: same (indicator, country, as_of) reported by sources in
      different tiers — a signal that needs human adjudication
    - `source_discrepancies`: different publishers' figures for the same
      quantity (e.g. IDPs) that disagree beyond the threshold — every figure is
      still tier_1, so this is reported, never auto-resolved
    """
    conn = _connect()
    try:
        thresholds = source_stale_thresholds(default_days=int(stale_days))
        stale = []
        for r in conn.execute("SELECT source, MAX(as_of_date) AS latest FROM indicator_points GROUP BY source"):
            latest = r["latest"] or ""
            limit = int(thresholds.get(r["source"], stale_days))
            cutoff = date.today().toordinal() - limit
            try:
                if date.fromisoformat(latest).toordinal() < cutoff:
                    stale.append({"source": r["source"], "latest": latest, "max_days": limit})
            except ValueError:
                stale.append({"source": r["source"], "latest": latest, "max_days": limit})
        missing_pcode = conn.execute("SELECT COUNT(*) AS c FROM indicator_points WHERE admin_pcode = ''").fetchone()[
            "c"
        ]
        conflicts = [
            {
                "indicator": r["indicator"],
                "country_iso3": r["country_iso3"],
                "as_of_date": r["as_of_date"],
                "tiers": r["tiers"],
            }
            for r in conn.execute(
                """
                SELECT indicator, country_iso3, as_of_date,
                       GROUP_CONCAT(DISTINCT source_tier) AS tiers
                FROM indicator_points
                GROUP BY indicator, country_iso3, as_of_date
                HAVING COUNT(DISTINCT source_tier) > 1
                ORDER BY as_of_date DESC LIMIT 50
                """
            )
        ]
    finally:
        conn.close()
    try:
        discrepancies = source_discrepancies()
    except sqlite3.Error as exc:
        logger.debug("source discrepancy check failed: %s", exc)
        discrepancies = []
    return {
        "stale_sources": stale,
        "missing_pcode_count": int(missing_pcode),
        "tier_conflicts": conflicts,
        "tier_conflict_count": len(conflicts),
        "source_discrepancies": discrepancies[:50],
        "source_discrepancy_count": len(discrepancies),
    }


# ── Retention ──────────────────────────────────────────────────────────────


def retention_days() -> int:
    """INDICATOR_RETENTION_DAYS (default 365). 0 or a negative value disables the purge."""
    raw = os.getenv("INDICATOR_RETENTION_DAYS", "").strip()
    if not raw:
        return DEFAULT_RETENTION_DAYS
    try:
        return int(raw)
    except ValueError:
        logger.warning("INDICATOR_RETENTION_DAYS=%r is not an integer; using %d", raw, DEFAULT_RETENTION_DAYS)
        return DEFAULT_RETENTION_DAYS


# A point is dropped only when it is older than the cutoff AND a newer point
# exists for the same series. The newest reading of a series is always kept,
# so slow-moving annual indicators (UNHCR, IDMC, FTS plans) never disappear
# from briefs just because their publisher has not released a newer figure.
_PURGE_WHERE = """
    p.as_of_date < :cutoff
    AND EXISTS (
        SELECT 1 FROM indicator_points n
        WHERE n.source = p.source
          AND n.indicator = p.indicator
          AND n.country_iso3 = p.country_iso3
          AND n.admin_pcode = p.admin_pcode
          AND n.as_of_date > p.as_of_date
    )
"""


def purge_old_points(days: int | None = None, today: date | None = None, dry_run: bool = False) -> dict:
    """Delete indicator points whose as_of_date is older than ``days``.

    The newest point of each (source, indicator, country, admin area) series is
    kept regardless of age. Returns {"enabled", "retention_days", "cutoff",
    "deleted", "kept_latest_older_than_cutoff", "dry_run"}.
    """
    days = retention_days() if days is None else days
    if days <= 0:
        return {"enabled": False, "retention_days": days, "cutoff": "", "deleted": 0, "dry_run": dry_run}
    today = today or datetime.now(UTC).date()
    cutoff = (today - timedelta(days=days)).isoformat()
    conn = connect()
    try:
        with conn:
            if dry_run:
                deleted = conn.execute(
                    f"SELECT COUNT(*) FROM indicator_points p WHERE {_PURGE_WHERE}", {"cutoff": cutoff}
                ).fetchone()[0]
            else:
                cur = conn.execute(
                    f"DELETE FROM indicator_points WHERE id IN (SELECT p.id FROM indicator_points p WHERE {_PURGE_WHERE})",
                    {"cutoff": cutoff},
                )
                deleted = cur.rowcount or 0
        old_total = conn.execute("SELECT COUNT(*) FROM indicator_points WHERE as_of_date < ?", (cutoff,)).fetchone()[0]
        kept = old_total - (deleted if dry_run else 0)
    finally:
        conn.close()
    logger.info("indicator retention: cutoff=%s deleted=%d dry_run=%s", cutoff, deleted, dry_run)
    return {
        "enabled": True,
        "retention_days": days,
        "cutoff": cutoff,
        "deleted": int(deleted),
        "kept_latest_older_than_cutoff": int(kept),
        "dry_run": dry_run,
    }


def main(argv: list[str] | None = None) -> int:
    """python -m datasources.indicators --purge [--dry-run] [--days N]"""
    import argparse

    parser = argparse.ArgumentParser(description="Indicator store maintenance")
    parser.add_argument("--purge", action="store_true", help="apply the rolling retention window")
    parser.add_argument("--days", type=int, default=None, help="override INDICATOR_RETENTION_DAYS")
    parser.add_argument("--dry-run", action="store_true", help="count what would be deleted, change nothing")
    args = parser.parse_args(argv)
    if not args.purge:
        parser.print_help()
        return 2
    print(json.dumps(purge_old_points(days=args.days, dry_run=args.dry_run), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

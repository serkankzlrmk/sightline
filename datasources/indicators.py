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
from datetime import UTC, date, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

TIERS = ("tier_1_core", "tier_2_context", "tier_3_telemetry")
MEASURE_TYPES = ("stock", "flow", "index", "signal", "rate")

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
            """
        )
        conn.commit()
        _SCHEMA_READY = True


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


# ── Writes ─────────────────────────────────────────────────────────────────


def store_points(points: list[IndicatorPoint]) -> dict:
    """Validate and upsert indicator points. Returns {"stored": n, "skipped": k}.

    Invalid points are skipped (and counted), never silently coerced — a bad
    tier or date must fail loudly in the caller's logs while the good points
    still land.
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
                    if p.source_tier not in TIERS:
                        raise IndicatorValidationError(f"unknown source_tier {p.source_tier!r}")
                    if p.measure_type not in MEASURE_TYPES:
                        raise IndicatorValidationError(f"unknown measure_type {p.measure_type!r}")
                    if not p.source or not p.indicator:
                        raise IndicatorValidationError("source and indicator are required")
                    iso3 = _validate_iso3(p.country_iso3)
                    pcode = _validate_admin_pcode(p.admin_pcode)
                    as_of = _validate_date(p.as_of_date)
                except IndicatorValidationError as exc:
                    skipped += 1
                    logger.warning("indicator point skipped (%s): %s", p.indicator, exc)
                    continue
                conn.execute(
                    """
                    INSERT INTO indicator_points
                        (source, indicator, country_iso3, admin_pcode, measure_type,
                         source_tier, as_of_date, round, unit, value, value_text, meta, ingested_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(source, indicator, country_iso3, admin_pcode, round, as_of_date)
                    DO UPDATE SET
                        measure_type = excluded.measure_type,
                        source_tier  = excluded.source_tier,
                        unit         = excluded.unit,
                        value        = excluded.value,
                        value_text   = excluded.value_text,
                        meta         = excluded.meta,
                        ingested_at  = excluded.ingested_at
                    """,
                    (
                        p.source,
                        p.indicator,
                        iso3,
                        pcode,
                        p.measure_type,
                        p.source_tier,
                        as_of,
                        str(p.round or ""),
                        p.unit,
                        p.value,
                        p.value_text,
                        json.dumps(p.meta or {}, default=str),
                        now,
                    ),
                )
                stored += 1
    finally:
        conn.close()
    return {"stored": stored, "skipped": skipped}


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
        total = conn.execute(f"SELECT COUNT(*) FROM indicator_points{where}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT source, indicator, country_iso3, admin_pcode, measure_type, value, unit, "
            f"source_tier, as_of_date, round, meta FROM indicator_points{where} "
            "ORDER BY as_of_date DESC, country_iso3 LIMIT ? OFFSET ?",
            [*params, limit, max(0, int(offset or 0))],
        ).fetchall()
        return {
            "items": [dict(r) for r in rows],
            "total": int(total),
            "next_offset": offset + limit if offset + limit < total else None,
        }
    finally:
        conn.close()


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
        except (ValueError, TypeError):
            pass
    return merged


def quality_report(stale_days: int = 30) -> dict:
    """Data-quality snapshot: stale points, missing p-codes, tier conflicts.

    - `stale_sources`: sources whose newest point is older than `stale_days`
    - `missing_pcode`: points with no admin p-code (country-level only)
    - `tier_conflicts`: same (indicator, country, as_of) reported by sources in
      different tiers — a signal that needs human adjudication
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
        return {
            "stale_sources": stale,
            "missing_pcode_count": int(missing_pcode),
            "tier_conflicts": conflicts,
            "tier_conflict_count": len(conflicts),
        }
    finally:
        conn.close()

"""Local store of WFP VAM market-level food prices (the "hazır veri tabanı").

The weekly WFP ingest writes the last 12 months of market rows per country
into ``wfp_market_prices`` in indicators.db. The chat tool reads the newest
period from here in milliseconds instead of paging HDX HAPI live; it only goes
live when a country was never ingested or its rows are older than
``WFP_LOCAL_MAX_AGE_DAYS``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

from datasources import indicators

RETENTION_DAYS = 365

_COLUMNS = (
    "country_iso3",
    "market_name",
    "admin1_name",
    "admin2_name",
    "commodity_category",
    "commodity_name",
    "unit",
    "currency_code",
    "price_flag",
    "price_type",
    "price",
    "lat",
    "lon",
    "reference_period_start",
    "reference_period_end",
    "resource_hdx_id",
    "fetched_at",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS wfp_market_prices (
    country_iso3            TEXT NOT NULL,
    market_name             TEXT NOT NULL DEFAULT '',
    admin1_name             TEXT NOT NULL DEFAULT '',
    admin2_name             TEXT NOT NULL DEFAULT '',
    commodity_category      TEXT NOT NULL DEFAULT '',
    commodity_name          TEXT NOT NULL,
    unit                    TEXT NOT NULL DEFAULT '',
    currency_code           TEXT NOT NULL DEFAULT '',
    price_flag              TEXT NOT NULL DEFAULT '',
    price_type              TEXT NOT NULL DEFAULT '',
    price                   REAL NOT NULL,
    lat                     REAL,
    lon                     REAL,
    reference_period_start  TEXT NOT NULL DEFAULT '',
    reference_period_end    TEXT NOT NULL,
    resource_hdx_id         TEXT NOT NULL DEFAULT '',
    fetched_at              TEXT NOT NULL,
    PRIMARY KEY (country_iso3, market_name, commodity_name, unit, currency_code,
                 price_flag, price_type, reference_period_start, reference_period_end)
);
CREATE INDEX IF NOT EXISTS idx_wfp_market_prices_country_end
    ON wfp_market_prices (country_iso3, reference_period_end);
"""


def _connect():
    conn = indicators.connect()
    conn.executescript(_SCHEMA)
    return conn


def _text(value) -> str:
    return str(value or "").strip()


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _row_values(code: str, row: dict, fetched_at: str) -> tuple | None:
    price = _float(row.get("price"))
    commodity = _text(row.get("commodity_name"))
    end = _text(row.get("reference_period_end"))[:10]
    if price is None or price <= 0 or not commodity or not end:
        return None
    return (
        code,
        _text(row.get("market_name")),
        _text(row.get("admin1_name")),
        _text(row.get("admin2_name")),
        _text(row.get("commodity_category")),
        commodity,
        _text(row.get("unit")),
        _text(row.get("currency_code")).upper(),
        _text(row.get("price_flag")),
        _text(row.get("price_type")),
        price,
        _float(row.get("lat")),
        _float(row.get("lon")),
        _text(row.get("reference_period_start"))[:10],
        end,
        _text(row.get("resource_hdx_id")),
        fetched_at,
    )


def replace_country(code: str, rows: list[dict], fetched_at: str | None = None) -> int:
    """Replace one country's stored rows with a fresh window. Returns rows stored.

    An empty fetch keeps the previous rows (last good observation wins over an
    upstream gap).
    """
    code = _text(code).upper()
    fetched_at = fetched_at or datetime.now(UTC).isoformat(timespec="seconds")
    values = [v for v in (_row_values(code, r, fetched_at) for r in rows if isinstance(r, dict)) if v]
    if not values:
        return 0
    placeholders = ",".join("?" for _ in _COLUMNS)
    conn = _connect()
    try:
        with conn:
            conn.execute("DELETE FROM wfp_market_prices WHERE country_iso3 = ?", (code,))
            conn.executemany(
                f"INSERT OR REPLACE INTO wfp_market_prices ({','.join(_COLUMNS)}) VALUES ({placeholders})",
                values,
            )
    finally:
        conn.close()
    return len(values)


def purge(days: int = RETENTION_DAYS, today=None) -> int:
    """Drop rows whose reference period ended more than ``days`` ago."""
    today = today or datetime.now(UTC).date()
    cutoff = (today - timedelta(days=days)).isoformat()
    conn = _connect()
    try:
        with conn:
            cur = conn.execute("DELETE FROM wfp_market_prices WHERE reference_period_end < ?", (cutoff,))
        return cur.rowcount or 0
    finally:
        conn.close()


def local_max_age_days() -> int:
    try:
        return max(1, int(os.getenv("WFP_LOCAL_MAX_AGE_DAYS", "14")))
    except ValueError:
        return 14


def country_rows(code: str, max_age_days: int | None = None, now: datetime | None = None) -> dict | None:
    """Stored rows for a country, or None when missing or older than ``max_age_days``.

    Returns {"rows": [...], "fetched_at": str}.
    """
    code = _text(code).upper()
    max_age = local_max_age_days() if max_age_days is None else max_age_days
    now = now or datetime.now(UTC)
    try:
        conn = _connect()
    except Exception:  # noqa: BLE001 — a missing store means "go live", never an error
        return None
    try:
        rows = conn.execute(
            f"SELECT {','.join(_COLUMNS)} FROM wfp_market_prices WHERE country_iso3 = ?", (code,)
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return None
    fetched_at = max(r["fetched_at"] for r in rows)
    try:
        fetched = datetime.fromisoformat(fetched_at)
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=UTC)
    except ValueError:
        return None
    if now - fetched > timedelta(days=max_age):
        return None
    return {"rows": [dict(r) for r in rows], "fetched_at": fetched_at}

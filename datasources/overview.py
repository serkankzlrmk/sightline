"""Admin data overview: aggregate state of every local data store.

Read-only and aggregate-only. It reports row counts, date ranges, retention
state, per-source ingest outcomes and per-country coverage, never row
contents. Every probe is guarded, so a missing or locked store shows up as
``available: False`` instead of failing the whole view.

Served by ``GET /api/admin/data/overview`` (admin only).
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from datasources import freshness, indicators, source_runs
from datasources.registry import SOURCES

logger = logging.getLogger(__name__)

# Source columns of the coverage grid: registry key -> label. WFP market rows
# live in their own table; every other column comes from indicator_points.
GRID_SOURCES: tuple[tuple[str, str], ...] = (
    ("fts", "FTS funding"),
    ("hdx", "HDX displacement"),
    ("unhcr_population", "UNHCR"),
    ("idmc", "IDMC"),
    ("iom_dtm", "IOM DTM"),
    ("ipc_hapi", "IPC Phase 3+"),
    ("wfp_vam", "WFP food prices"),
    ("wfp_markets", "WFP market prices"),
)

# Scheduler defaults, mirrored from scripts/daily_scheduler.sh so the grid can
# flag a country that is meant to be ingested but has no rows.
_DEFAULT_DTM_COUNTRIES = "AFG,SDN,SSD,UKR,SYR,YEM,COD,ETH,NGA,SOM,PAK,HTI,MLI,NER,TCD,KEN"
_DEFAULT_WFP_COUNTRIES = "SDN,YEM,SSD,ETH,AFG,SYR,COD,NGA,HTI"

WFP_RETENTION_DAYS = 365
HAZARD_PURGE_GRACE_S = 2 * 3600


def _codes(env: str, default: str) -> list[str]:
    raw = os.getenv(env, "") or default
    return [c.strip().upper() for c in raw.split(",") if c.strip()]


def scheduled_countries() -> dict[str, list[str]]:
    """Grid column -> countries the scheduler is configured to ingest."""
    wfp = _codes("WFP_PRICES_INGEST_COUNTRIES", _DEFAULT_WFP_COUNTRIES)
    return {
        "iom_dtm": _codes("DTM_INGEST_COUNTRIES", _DEFAULT_DTM_COUNTRIES),
        "wfp_markets": wfp,
    }


def _file_size(path: str) -> int:
    total = 0
    for suffix in ("", "-wal"):
        try:
            total += Path(path + suffix).stat().st_size
        except OSError:
            pass
    return total


def _table(conn: sqlite3.Connection, name: str, date_col: str | None) -> dict[str, Any]:
    try:
        if date_col:
            row = conn.execute(
                f"SELECT COUNT(*), MIN(NULLIF({date_col}, '')), MAX(NULLIF({date_col}, '')) FROM {name}"
            ).fetchone()
            return {
                "table": name,
                "rows": int(row[0]),
                "oldest": (row[1] or "")[:10],
                "newest": (row[2] or "")[:10],
            }
        return {"table": name, "rows": int(conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])}
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return {"table": name, "rows": 0, "missing": True}
        raise


def _cutoff(days: int, today: date) -> str:
    return (today - timedelta(days=days)).isoformat()


def _corpus_store(path: str, today: date) -> dict[str, Any]:
    import config

    days = int(config.CORPUS_RETENTION_DAYS)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        reports = _table(conn, "reports", "SUBSTR(date, 1, 10)")
        chunks = _table(conn, "chunks", None)
        cutoff = _cutoff(days, today)
        over = int(conn.execute("SELECT COUNT(*) FROM reports WHERE SUBSTR(date, 1, 10) < ?", (cutoff,)).fetchone()[0])
        last = conn.execute("SELECT MAX(ingested_at) FROM reports").fetchone()[0] or ""
    finally:
        conn.close()
    return {
        "key": "reports",
        "label": "Report corpus (ReliefWeb)",
        "file": Path(path).name,
        "size_bytes": _file_size(path),
        "tables": [reports, chunks],
        "last_write": last,
        "retention": {"days": days, "cutoff": cutoff, "rows_past_window": over, "ok": over == 0},
    }


def _indicator_stores(today: date, now: datetime) -> list[dict[str, Any]]:
    path = indicators.db_path()
    conn = indicators.connect()
    try:
        points = _table(conn, "indicator_points", "as_of_date")
        points_last = conn.execute("SELECT MAX(ingested_at) FROM indicator_points").fetchone()[0] or ""
        wfp = _table(conn, "wfp_market_prices", "reference_period_end")
        wfp_last = ""
        wfp_over = 0
        wfp_cutoff = _cutoff(WFP_RETENTION_DAYS, today)
        if not wfp.get("missing"):
            wfp_last = conn.execute("SELECT MAX(fetched_at) FROM wfp_market_prices").fetchone()[0] or ""
            wfp_over = int(
                conn.execute(
                    "SELECT COUNT(*) FROM wfp_market_prices WHERE reference_period_end < ?", (wfp_cutoff,)
                ).fetchone()[0]
            )
        hazards = _table(conn, "live_hazards", "event_date")
        hazards_last = ""
        expired = 0
        if not hazards.get("missing"):
            hazards_last = conn.execute("SELECT MAX(fetched_at) FROM live_hazards").fetchone()[0] or ""
            # Expired events are purged on every refresh, so only rows that
            # outlived a missed refresh (2 h grace) count as overdue.
            overdue_iso = (now - timedelta(seconds=HAZARD_PURGE_GRACE_S)).isoformat(timespec="seconds")
            expired = int(
                conn.execute(
                    "SELECT COUNT(*) FROM live_hazards WHERE expires_at != '' AND expires_at < ?", (overdue_iso,)
                ).fetchone()[0]
            )
        runs = _table(conn, "source_runs", "started_at")
    finally:
        conn.close()

    purge = indicators.purge_old_points(today=today, dry_run=True)
    size = _file_size(path)
    name = Path(path).name
    return [
        {
            "key": "indicators",
            "label": "Indicators (FTS, HDX, UNHCR, IDMC, DTM, IPC, WFP)",
            "file": name,
            "size_bytes": size,
            "tables": [points],
            "last_write": points_last,
            "retention": {
                "days": purge["retention_days"],
                "cutoff": purge["cutoff"],
                "rows_past_window": purge["deleted"],
                "latest_readings_kept": purge.get("kept_latest_older_than_cutoff", 0),
                "ok": (not purge["enabled"]) or purge["deleted"] == 0,
                "enabled": purge["enabled"],
            },
        },
        {
            "key": "wfp_markets",
            "label": "WFP market prices",
            "file": name,
            "size_bytes": None,
            "tables": [wfp],
            "last_write": wfp_last,
            "retention": {
                "days": WFP_RETENTION_DAYS,
                "cutoff": wfp_cutoff,
                "rows_past_window": wfp_over,
                "ok": wfp_over == 0,
            },
        },
        {
            "key": "hazards",
            "label": "Live hazards (GDACS, EONET, USGS)",
            "file": name,
            "size_bytes": None,
            "tables": [hazards],
            "last_write": hazards_last,
            "retention": {"rule": "expiry", "rows_past_window": expired, "ok": expired == 0},
        },
        {
            "key": "ledger",
            "label": "Ingest run ledger",
            "file": name,
            "size_bytes": None,
            "tables": [runs],
            "last_write": runs.get("newest", ""),
            "retention": None,
        },
    ]


def _sources() -> list[dict[str, Any]]:
    snapshot = freshness.source_freshness()
    out = []
    for entry in snapshot.get("sources", []):
        key = entry["source"]
        try:
            state = source_runs.source_state(key, source_runs.health_scope(key), fallback_to_any_scope=True) or {}
        except Exception:  # noqa: BLE001 — ledger trouble must not break the view
            state = {}
        last_run = state.get("last_run") or {}
        out.append(
            {
                **entry,
                "last_success_at": state.get("last_success_at", ""),
                "last_attempt_at": state.get("last_attempt_at", ""),
                "last_attempt_status": state.get("last_attempt_status", ""),
                "last_run_accepted": int(last_run.get("accepted") or 0) if last_run else None,
                "last_run_rejected": int(last_run.get("rejected") or 0) if last_run else None,
                "last_error_detail": str(last_run.get("error_detail") or "")[:300] if last_run else "",
            }
        )
    return out


def _cell_status(fetched_at: str, ttl_s: int, hard_max_s: int, now: datetime) -> str:
    age = freshness._age_s(fetched_at, now)
    return freshness.classify(age, ttl_s, hard_max_s)


def _coverage(now: datetime) -> dict[str, Any]:
    specs = {s.key: s for s in SOURCES}
    cells: dict[str, dict[str, dict[str, Any]]] = {}
    conn = indicators.connect()
    try:
        rows = conn.execute(
            "SELECT source, country_iso3, MAX(fetched_at), MAX(as_of_date), COUNT(*) "
            "FROM indicator_points GROUP BY source, country_iso3"
        ).fetchall()
        try:
            wfp_rows = conn.execute(
                "SELECT country_iso3, MAX(fetched_at), MAX(reference_period_end), COUNT(*) "
                "FROM wfp_market_prices GROUP BY country_iso3"
            ).fetchall()
        except sqlite3.OperationalError:
            wfp_rows = []
    finally:
        conn.close()

    grid_keys = {k for k, _ in GRID_SOURCES}

    def _put(source: str, country: str, fetched: str, latest: str, count: int) -> None:
        spec = specs.get("wfp_vam" if source == "wfp_markets" else source)
        ttl = spec.freshness_ttl_s if spec and spec.freshness_ttl_s > 0 else 7 * 86400
        hard = spec.hard_max_age_s if spec and spec.hard_max_age_s > 0 else 30 * 86400
        cells.setdefault(country, {})[source] = {
            "status": _cell_status(fetched or "", ttl, hard, now),
            "latest": (latest or "")[:10],
            "fetched_at": fetched or "",
            "rows": int(count),
        }

    for source, country, fetched, latest, count in rows:
        if source in grid_keys and country:
            _put(source, country, fetched, latest, count)
    for country, fetched, latest, count in wfp_rows:
        if country:
            _put("wfp_markets", country, fetched, latest, count)

    scheduled = scheduled_countries()
    priority = sorted({c for codes in scheduled.values() for c in codes})
    missing = [
        {"source": src, "country": code}
        for src, codes in scheduled.items()
        for code in codes
        if src not in cells.get(code, {})
    ]
    countries = sorted(cells.keys() | set(priority))
    return {
        "sources": [{"key": k, "label": label} for k, label in GRID_SOURCES],
        "countries": [{"iso3": c, "priority": c in priority, "cells": cells.get(c, {})} for c in countries],
        "scheduled": scheduled,
        "missing_scheduled": missing,
    }


def _alerts(stores: list[dict], sources: list[dict], coverage: dict | None, unavailable: list[str]) -> list[dict]:
    alerts: list[dict] = []
    for name in unavailable:
        alerts.append({"level": "error", "area": "store", "message": f"{name} store could not be read"})
    for src in sources:
        status = src.get("status")
        if status == "failing":
            detail = src.get("last_error_class") or "last run failed"
            reason = src.get("last_error_detail") or ""
            message = f"{src['label']}: failing ({detail})" + (f" - {reason}" if reason else "")
            alerts.append({"level": "error", "area": "source", "message": message})
        elif status == "stale":
            alerts.append({"level": "warn", "area": "source", "message": f"{src['label']}: data is stale"})
        elif status == "never":
            alerts.append({"level": "warn", "area": "source", "message": f"{src['label']}: no data ingested yet"})
        elif src.get("last_error_class") == "validation":
            detail = src.get("last_error_detail") or "some provider rows were rejected"
            alerts.append({"level": "warn", "area": "source", "message": f"{src['label']}: {detail}"})
        elif src.get("last_error_class") == "country_skipped":
            detail = src.get("last_error_detail") or "some countries were skipped"
            alerts.append({"level": "warn", "area": "source", "message": f"{src['label']}: {detail}"})
    for store in stores:
        ret = store.get("retention") or {}
        if ret and not ret.get("ok", True):
            alerts.append(
                {
                    "level": "warn",
                    "area": "retention",
                    "message": f"{store['label']}: {ret.get('rows_past_window', 0)} rows past the retention window",
                }
            )
    if coverage:
        labels = dict(GRID_SOURCES)
        by_source: dict[str, list[str]] = {}
        for gap in coverage.get("missing_scheduled", []):
            by_source.setdefault(gap["source"], []).append(gap["country"])
        for src, codes in by_source.items():
            alerts.append(
                {
                    "level": "warn",
                    "area": "coverage",
                    "message": f"{labels.get(src, src)}: no data for scheduled {', '.join(sorted(codes))}",
                }
            )
    order = {"error": 0, "warn": 1}
    alerts.sort(key=lambda a: order.get(a["level"], 2))
    return alerts


def data_overview(*, now: datetime | None = None, corpus_db_path: str | None = None) -> dict[str, Any]:
    """Aggregate overview of every local data store. Never raises."""
    now = now or datetime.now(UTC)
    today = now.date()
    if corpus_db_path is None:
        import config

        corpus_db_path = str(config.DB_PATH)
    unavailable: list[str] = []

    def _safe(name: str, fn: Callable[[], Any], fallback: Any) -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 — one store must not break the overview
            logger.warning("data overview: %s unavailable: %s", name, exc)
            unavailable.append(name)
            return fallback

    stores: list[dict] = []
    corpus = _safe("reports", lambda: _corpus_store(corpus_db_path, today), None)
    if corpus:
        stores.append(corpus)
    stores.extend(_safe("indicators", lambda: _indicator_stores(today, now), []))
    sources = _safe("sources", _sources, [])
    coverage = _safe("coverage", lambda: _coverage(now), None)
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "alerts": _alerts(stores, sources, coverage, unavailable),
        "stores": stores,
        "sources": sources,
        "coverage": coverage,
        "unavailable": sorted(unavailable),
    }

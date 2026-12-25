"""Per-source freshness verdicts from the sync clock (spec §2.3 / §2.4).

Status is driven by *when we last fetched* (`fetched_at`, corpus `ingested_at`),
never by the observation date. `latest_observation` is reported alongside only.

Precedence: failing > never > fresh (age < ttl) > aging (age < hard max) > stale.
A partial run whose only fault is rejected rows, with rows accepted, is not
failing: its `last_error_class` still reads `validation`.

Nothing here raises to a caller: a store that cannot be probed is listed in
`unavailable_stores` and its sources read `never`.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

from datasources import indicators, source_runs
from datasources.provenance import _parse_utc
from datasources.registry import SOURCES

logger = logging.getLogger(__name__)

STATUSES = ("fresh", "aging", "stale", "failing", "never")

# Registry key -> live_hazards.source value.
_HAZARD_SOURCES = {
    "gdacs": "gdacs",
    "eonet": "nasa_eonet",
    "usgs": "usgs",
    "emsc": "emsc",
    "copernicus_ems": "copernicus_ems",
}
_CORPUS_SOURCE = "reliefweb"
# Registry key -> news_signals.source value (media signals, datasources/gdelt.py).
_NEWS_SOURCES = {"gdelt": "gdelt"}

# (latest fetched_at, latest observation, record count)
_Probe = tuple[str, str, int]


def classify(age_s: int | None, ttl_s: int, hard_max_age_s: int, *, failing: bool = False) -> str:
    if failing:
        return "failing"
    if age_s is None:
        return "never"
    if age_s < ttl_s:
        return "fresh"
    if age_s < hard_max_age_s:
        return "aging"
    return "stale"


def _probe_grouped(table: str, obs_col: str) -> dict[str, _Probe]:
    conn = indicators.connect()
    try:
        try:
            rows = conn.execute(
                f"SELECT source, MAX(fetched_at), MAX({obs_col}), COUNT(*) FROM {table} GROUP BY source"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):  # store exists, nothing written yet
                return {}
            raise
    finally:
        conn.close()
    return {r[0]: (r[1] or "", r[2] or "", int(r[3])) for r in rows}


def _probe_corpus(path: str) -> dict[str, _Probe]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        row = conn.execute("SELECT MAX(ingested_at), MAX(SUBSTR(date,1,10)), COUNT(*) FROM reports").fetchone()
    finally:
        conn.close()
    if not row or not row[2]:
        return {}
    return {_CORPUS_SOURCE: (row[0] or "", row[1] or "", int(row[2]))}


def _age_s(fetched_at: str, now: datetime) -> int | None:
    if not fetched_at:
        return None
    try:
        moment = _parse_utc(fetched_at)
    except (TypeError, ValueError):
        return None
    return max(0, int((now - moment).total_seconds()))


def _ledger_overlay(key: str, now: datetime | None = None) -> tuple[bool, str]:
    try:
        state = source_runs.source_state(key, source_runs.health_scope(key, now), fallback_to_any_scope=True)
    except Exception:  # noqa: BLE001 — ledger trouble must not break the verdict
        return False, ""
    if not state:
        return False, ""
    status = state.get("last_attempt_status")
    error_class = str(state.get("last_error_class") or "")
    failing = status in {
        source_runs.STATUS_FAILED,
        source_runs.STATUS_PARTIAL,
        source_runs.STATUS_INTERRUPTED,
    }
    if failing and status == source_runs.STATUS_PARTIAL and error_class in {"validation", "country_skipped"}:
        # A run that stored rows and rejected a few malformed provider rows
        # (e.g. an FTS plan with no requirement yet), or skipped a country whose
        # upstream request failed while the others succeeded, delivered fresh
        # data. It keeps its error class for the operator but does not read as
        # failing. Truncated pages and identity collisions still do.
        last_run = state.get("last_run") or {}
        if source_runs.delivered_rows(last_run) > 0:
            failing = False
    return failing, error_class


def _fts_delivered_at(key: str, fetched_at: str, now: datetime) -> str:
    """FTS rows span both plan years, so MAX(fetched_at) can come from the closing year.

    When the current year's scope last delivered rows earlier than that, its delivery
    time is the age of the current year's figures.
    """
    scope = source_runs.health_scope(key, now)
    if not scope:
        return fetched_at
    try:
        delivered = source_runs.last_delivered_at(key, scope)
    except sqlite3.Error:
        return fetched_at
    if not delivered or not fetched_at:
        return fetched_at
    if _parse_utc(delivered) < _parse_utc(fetched_at):
        return delivered
    return fetched_at


def _ledger_last_success(key: str) -> str:
    try:
        state = source_runs.source_state(key)
    except Exception:  # noqa: BLE001
        return ""
    return str((state or {}).get("last_success_at") or "")


def _newer(a: str, b: str) -> str:
    if not b:
        return a
    if not a:
        return b
    try:
        return a if _parse_utc(a) >= _parse_utc(b) else b
    except (TypeError, ValueError):
        return a


def source_freshness(*, now: datetime | None = None, corpus_db_path: str | None = None) -> dict:
    now = now or datetime.now(UTC)
    if corpus_db_path is None:
        import config

        corpus_db_path = config.DB_PATH

    unavailable: list[str] = []

    def _safe(name: str, probe: Callable[[], dict[str, _Probe]]) -> dict[str, _Probe]:
        try:
            return probe()
        except (sqlite3.Error, OSError) as exc:
            logger.debug("freshness probe %s unavailable: %s", name, exc)
            unavailable.append(name)
            return {}

    indicator_rows = _safe("indicators", lambda: _probe_grouped("indicator_points", "as_of_date"))
    hazard_rows = _safe("hazards", lambda: _probe_grouped("live_hazards", "event_date"))
    corpus_rows = _safe("corpus", lambda: _probe_corpus(corpus_db_path))
    news_rows = _safe("news", lambda: _probe_grouped("news_signals", "seen_at"))

    entries = []
    for spec in SOURCES:
        if spec.freshness_ttl_s <= 0:
            continue
        if spec.key == _CORPUS_SOURCE:
            probe = corpus_rows.get(spec.key)
        elif spec.key in _HAZARD_SOURCES:
            probe = hazard_rows.get(_HAZARD_SOURCES[spec.key])
        elif spec.key in _NEWS_SOURCES:
            probe = news_rows.get(_NEWS_SOURCES[spec.key])
        else:
            probe = indicator_rows.get(spec.key)
        fetched_at, observation, records = probe or ("", "", 0)
        if spec.key in _HAZARD_SOURCES or spec.key in _NEWS_SOURCES:
            # A feed that answered with zero events writes no rows, so the
            # table's fetched_at stops advancing. The run ledger records that
            # check as an `empty` success; take whichever is newer.
            fetched_at = _newer(fetched_at, _ledger_last_success(spec.key))
        if spec.key == "fts":
            fetched_at = _fts_delivered_at(spec.key, fetched_at, now)
        age = _age_s(fetched_at, now)
        failing, error_class = _ledger_overlay(spec.key, now)
        entries.append(
            {
                "source": spec.key,
                "label": spec.label,
                "tier": spec.tier,
                "status": classify(age, spec.freshness_ttl_s, spec.hard_max_age_s, failing=failing),
                "fetched_at": fetched_at if age is not None else "",
                "age_s": age,
                "ttl_s": spec.freshness_ttl_s,
                "hard_max_age_s": spec.hard_max_age_s,
                "latest_observation": observation,
                "records": records,
                "last_error_class": error_class,
            }
        )
    entries.sort(key=lambda e: (indicators.TIERS.index(e["tier"]), e["source"]))
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "sources": entries,
        "unavailable_stores": sorted(unavailable),
    }


# ── In-process snapshot cache (shared by the HTTP/MCP surfaces) ─────────────

_cache_lock = threading.Lock()
_cache: tuple[float, dict] | None = None


def cached_snapshot(*, ttl_s: float = 60.0, clock: Callable[[], float] = time.monotonic) -> dict:
    global _cache
    with _cache_lock:
        current = clock()
        if _cache is not None and current - _cache[0] < ttl_s:
            return _cache[1]
        snapshot = source_freshness()
        _cache = (current, snapshot)
        return snapshot


def reset_cache() -> None:
    global _cache
    with _cache_lock:
        _cache = None

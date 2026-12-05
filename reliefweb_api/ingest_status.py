"""Operational status helpers for the daily ReliefWeb ingestion pipeline."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path


def database_freshness(
    db_path: Path | str | None = None,
    max_age_days: int | None = None,
    now: datetime | None = None,
) -> dict:
    from config import DATA_FRESHNESS_MAX_AGE_DAYS, DB_PATH

    path = Path(db_path or DB_PATH)
    freshness_limit = max_age_days if max_age_days is not None else DATA_FRESHNESS_MAX_AGE_DAYS
    result = {
        "status": "unknown",
        "is_fresh": False,
        "latest_report_date": "",
        "latest_ingested_at": "",
        "age_days": None,
        "report_count": 0,
    }
    try:
        conn = sqlite3.connect(str(path))
        try:
            row = conn.execute("SELECT MAX(SUBSTR(date, 1, 10)), MAX(ingested_at), COUNT(*) FROM reports").fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return result

    latest_date = str(row[0] or "") if row else ""
    result["latest_report_date"] = latest_date
    result["latest_ingested_at"] = str(row[1] or "") if row else ""
    result["report_count"] = int(row[2] or 0) if row else 0
    if not latest_date:
        return result
    try:
        latest = datetime.fromisoformat(latest_date).date()
        current = (now or datetime.now(UTC)).date()
        age_days = max(0, (current - latest).days)
    except ValueError:
        return result

    result["age_days"] = age_days
    result["is_fresh"] = age_days <= freshness_limit
    result["status"] = "fresh" if result["is_fresh"] else "stale"
    return result


def write_ingest_status(payload: dict, path: Path | str | None = None) -> None:
    from config import INGEST_STATUS_PATH

    target = Path(path or INGEST_STATUS_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(f"{target.suffix}.tmp")
    temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary.replace(target)


def read_ingest_status(path: Path | str | None = None) -> dict:
    from config import INGEST_STATUS_PATH

    target = Path(path or INGEST_STATUS_PATH)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "unknown"}
    return data if isinstance(data, dict) else {"status": "unknown"}


# ── Indicator source run state (A04) ───────────────────────────────────────

# Compact keys for the per-source run state and the bounded run history. The
# full ledger summary is far too wide for an admin/status payload.
_SOURCE_STATE_KEYS = (
    "status_label",
    "fetch_status",
    "last_attempt_at",
    "last_attempt_age_hours",
    "last_success_at",
    "last_success_age_hours",
    "last_error_class",
)
_RUN_HISTORY_KEYS = (
    "run_key",
    "attempt",
    "source",
    "scope",
    "window",
    "status",
    "started_at",
    "finished_at",
    "accepted",
    "rejected",
    "duplicates",
    "corrected",
    "collisions",
    "error_class",
)


def _compact_run_summary(data: dict, limit: int) -> dict:
    """Shrink a ``source_runs.summary()`` payload for HTTP responses."""
    raw_sources = data.get("sources")
    sources_raw = raw_sources if isinstance(raw_sources, dict) else {}
    sources: dict = {}
    for name in sorted(sources_raw):
        state = sources_raw.get(name) if isinstance(sources_raw.get(name), dict) else {}
        observation = state.get("observation") if isinstance(state.get("observation"), dict) else {}
        compact = {key: state.get(key) for key in _SOURCE_STATE_KEYS}
        compact["status_label"] = compact["status_label"] or "missing"
        compact["fetch_status"] = compact["fetch_status"] or "missing"
        compact["last_error_class"] = compact["last_error_class"] or ""
        compact["observation"] = {
            "latest": observation.get("latest") or "",
            "age_days": observation.get("age_days"),
            "count": observation.get("count", 0),
        }
        sources[name] = compact
    raw_history = data.get("run_history")
    history = [
        {key: run.get(key) for key in _RUN_HISTORY_KEYS}
        for run in (raw_history if isinstance(raw_history, list) else [])[: max(1, min(limit, 50))]
        if isinstance(run, dict)
    ]
    return {
        "available": True,
        "status": "ok",
        "generated_at": data.get("generated_at") or "",
        "instrumented_sources": list(data.get("instrumented_sources") or sorted(sources)),
        "max_age_hours": data.get("max_age_hours"),
        "sources": sources,
        "run_history": history,
    }


def indicator_source_status(limit: int = 10) -> dict:
    """Compact per-source ingest run state from the A04 run ledger.

    Lazily imports ``datasources.source_runs.summary`` and never raises: when
    the indicator DB (or its additive ledger tables) is absent/locked, callers
    get ``{"status": "unavailable", "reason": ...}`` so admin/status endpoints
    keep working. ``status_label`` values are the ledger's own:
    healthy / failed / partial / missing / running / interrupted / fetch_stale
    (``running`` is transient, not a failure).
    """
    try:
        from datasources.source_runs import FAILING_STATUS_LABELS, summary

        payload = _compact_run_summary(summary(limit=limit), limit)
    except Exception as exc:  # noqa: BLE001 — a missing ledger must not break an endpoint
        return {
            "available": False,
            "status": "unavailable",
            "reason": f"{type(exc).__name__}: {exc}",
            "instrumented_sources": [],
            "sources": {},
            "run_history": [],
        }
    payload["failing_sources"] = _classify_failing_sources(payload, FAILING_STATUS_LABELS)
    return payload


def _classify_failing_sources(payload: dict, failing_labels) -> list[str]:
    """Failing source names, using the quality gate's canonical classifier.

    Reuses ``datasources.quality.source_fetch_status`` so the admin payload and
    the ``source_fetch_health`` gate agree on the empty-ledger rule (an empty
    ledger is "not yet run", not "failed"). Falls back to the raw label set if
    the quality module cannot be imported.
    """
    try:
        from datasources.quality import source_fetch_status

        return list(source_fetch_status(payload).get("failing") or [])
    except Exception:  # noqa: BLE001 — classification is best-effort
        return [name for name, state in payload["sources"].items() if state["status_label"] in failing_labels]

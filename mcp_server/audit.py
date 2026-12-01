"""
mcp_server.audit — one event per tool call (spec §9).

What we log: timestamp, user id, client id, tool name, an argument SUMMARY built
from an allowlist (lengths, ISO3 codes, enums — never free text), latency,
result count, cache hit, quota group, status and upstream cost units.

What we never log: bearer tokens, refresh tokens, API keys, full chat text
(the MCP server never receives a conversation), or raw user queries beyond a
length/echo decision: query text is truncated to a short prefix and flagged,
because operators need to debug relevance complaints without storing prompts.

Writes are best-effort: auditing must never break a tool call.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False

# Fields that may appear in args_summary. Anything else is dropped.
ALLOWED_ARG_FIELDS = {
    "query_len",
    "query_prefix",
    "countries",
    "sources",
    "date_from",
    "date_to",
    "limit",
    "cursor",
    "country_iso3",
    "indicator",
    "tier",
    "report_id",
    "sitrep_id",
}


_DB_OVERRIDE: str | None = None


def configure(path: str) -> None:
    """Bind audit storage to a specific DB file (called by create_app)."""
    global _DB_OVERRIDE
    _DB_OVERRIDE = str(path) if path else None
    reset_schema_cache()


def db_path() -> str:
    return _DB_OVERRIDE or os.getenv("MCP_EVENTS_DB_PATH", "mcp_events.db")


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
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS mcp_events (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                ts                  REAL    NOT NULL,
                day                 TEXT    NOT NULL,
                uid                 TEXT    NOT NULL DEFAULT '',
                client              TEXT    NOT NULL DEFAULT '',
                tool                TEXT    NOT NULL,
                args_summary        TEXT    NOT NULL DEFAULT '{}',
                latency_ms          INTEGER NOT NULL DEFAULT 0,
                result_count        INTEGER NOT NULL DEFAULT 0,
                cache_hit           INTEGER NOT NULL DEFAULT 0,
                quota_group         TEXT    NOT NULL DEFAULT 'index',
                status              TEXT    NOT NULL DEFAULT 'ok',
                upstream_cost_units INTEGER NOT NULL DEFAULT 0,
                error               TEXT    NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_events_day ON mcp_events(day);
            CREATE INDEX IF NOT EXISTS idx_events_tool ON mcp_events(tool);
            CREATE INDEX IF NOT EXISTS idx_events_uid ON mcp_events(uid);
            """
        )
        conn.commit()
        _SCHEMA_READY = True


def reset_schema_cache() -> None:
    global _SCHEMA_READY
    with _SCHEMA_LOCK:
        _SCHEMA_READY = False


def summarize_args(args: dict | None) -> dict:
    """Build the allowlisted argument summary (never raw query text)."""
    summary: dict = {}
    for key, value in (args or {}).items():
        if key not in ALLOWED_ARG_FIELDS:
            continue
        if key == "query":
            summary["query_len"] = len(str(value))
            continue
        if isinstance(value, (list, tuple)):
            summary[key] = [str(v)[:40] for v in value][:10]
        elif isinstance(value, str):
            summary[key] = value[:120]
        elif isinstance(value, (int, float, bool)) or value is None:
            summary[key] = value
    # Deliberately NO query text (not even a prefix): the spec requires that we
    # never store prompts, and a prefix can still contain personal details.
    if "query" in (args or {}):
        summary["query_len"] = len(str(args.get("query") or ""))
    summary.pop("query_prefix", None)
    return summary


def log_event(
    *,
    uid: str,
    tool: str,
    client: str = "",
    args: dict | None = None,
    latency_ms: int = 0,
    result_count: int = 0,
    cache_hit: bool = False,
    quota_group: str = "index",
    status: str = "ok",
    upstream_cost_units: int = 0,
    error: str = "",
) -> None:
    """Record one tool call; never raises."""
    try:
        now = time.time()
        conn = _connect()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO mcp_events (ts, day, uid, client, tool, args_summary, latency_ms,"
                    " result_count, cache_hit, quota_group, status, upstream_cost_units, error)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        now,
                        time.strftime("%Y-%m-%d", time.gmtime(now)),
                        uid or "",
                        client or "",
                        tool,
                        json.dumps(summarize_args(args), default=str),
                        int(latency_ms or 0),
                        int(result_count or 0),
                        1 if cache_hit else 0,
                        quota_group,
                        status,
                        int(upstream_cost_units or 0),
                        (error or "")[:200],
                    ),
                )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — auditing must never break a call
        logger.debug("audit write failed: %s", exc)


def stats(days: int = 7) -> dict:
    """Aggregates for the admin view (simple SQL first, dashboard later)."""
    since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - max(1, days) * 86400))
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT day, COUNT(*) AS calls, COUNT(DISTINCT uid) AS users,"
            " SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS errors,"
            " SUM(cache_hit) AS cache_hits,"
            " SUM(upstream_cost_units) AS upstream_cost"
            " FROM mcp_events WHERE day >= ? GROUP BY day ORDER BY day DESC",
            (since,),
        ).fetchall()
        by_tool = conn.execute(
            "SELECT tool, COUNT(*) AS calls FROM mcp_events WHERE day >= ? GROUP BY tool ORDER BY calls DESC LIMIT 20",
            (since,),
        ).fetchall()
        statuses = conn.execute(
            "SELECT status, COUNT(*) AS calls FROM mcp_events WHERE day >= ? GROUP BY status ORDER BY calls DESC",
            (since,),
        ).fetchall()
        latencies = [
            r["latency_ms"]
            for r in conn.execute(
                "SELECT latency_ms FROM mcp_events WHERE day >= ? ORDER BY latency_ms", (since,)
            ).fetchall()
        ]
        quota_rejections = conn.execute(
            "SELECT COUNT(*) AS c FROM mcp_events WHERE day >= ? AND status = 'quota'", (since,)
        ).fetchone()["c"]
    finally:
        conn.close()

    def _p95(values: list[int]) -> int:
        if not values:
            return 0
        idx = min(len(values) - 1, int(len(values) * 0.95))
        return int(values[idx])

    return {
        "window_days": days,
        "daily": [dict(r) for r in rows],
        "by_tool": [dict(r) for r in by_tool],
        "statuses": [dict(r) for r in statuses],
        "quota_rejections": int(quota_rejections or 0),
        "p95_latency_ms": _p95(latencies),
    }

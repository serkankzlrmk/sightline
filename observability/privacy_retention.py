"""Scheduled enforcement of the retention periods stated in the privacy policy.

Run daily from ``scripts/daily_scheduler.sh``::

    python -m observability.privacy_retention

Each period is configurable (see ``config.py``) and every step is best-effort:
a missing database or a failing step is reported but never aborts the others.

What is deleted, and when (defaults):

* product usage events (``events``), except admin audit entries   – 90 days
* admin audit entries (``events`` rows named ``audit:*``)         – 365 days
* guest preview usage counters (hashed IP, ``guest_usage``)       – 90 days
* stale per-user daily rate-limit counters (``rate_limits``)      – 90 days
* guest preview chats never claimed by a signed-in account        – 30 days
* MCP tool-call audit events and daily quota counters             – 90 days
* waitlist / contact leads (``leads``)                            – 730 days
* chat telemetry (``obs.db``) and error logs (``errors.db``)      – 90 days

Chats of signed-in users, assistant memory and connected AI keys are *not*
time-limited here: they are kept until the user deletes them (or the account),
as the privacy policy states.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

_DAY = 86400


def _cutoff(days: int, now: float) -> float:
    return now - int(days) * _DAY


def _day_str(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")


def _open(path: str | Path) -> sqlite3.Connection | None:
    """Open an existing SQLite DB; never create one just to purge it."""
    p = Path(path)
    if not p.is_file():
        return None
    conn = sqlite3.connect(str(p), timeout=10)
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def purge_chats_db(
    path: str | Path,
    *,
    events_days: int,
    audit_days: int,
    guest_usage_days: int,
    guest_chat_days: int,
    now: float | None = None,
) -> dict:
    """Purge usage events, guest counters, stale rate limits and unclaimed guest chats."""
    now = time.time() if now is None else now
    out = {"events": 0, "audit_events": 0, "guest_usage": 0, "rate_limits": 0, "guest_chats": 0}
    conn = _open(path)
    if conn is None:
        out["skipped"] = "missing"
        return out
    with closing(conn):
        if _has_table(conn, "events"):
            if events_days > 0:
                out["events"] = conn.execute(
                    "DELETE FROM events WHERE ts < ? AND event NOT LIKE 'audit:%'",
                    (_cutoff(events_days, now),),
                ).rowcount
            if audit_days > 0:
                out["audit_events"] = conn.execute(
                    "DELETE FROM events WHERE ts < ? AND event LIKE 'audit:%'",
                    (_cutoff(audit_days, now),),
                ).rowcount
        if guest_usage_days > 0:
            if _has_table(conn, "guest_usage"):
                out["guest_usage"] = conn.execute(
                    "DELETE FROM guest_usage WHERE last_at < ?", (_cutoff(guest_usage_days, now),)
                ).rowcount
            if _has_table(conn, "rate_limits"):
                out["rate_limits"] = conn.execute(
                    "DELETE FROM rate_limits WHERE date < ?", (_day_str(_cutoff(guest_usage_days, now)),)
                ).rowcount
        if guest_chat_days > 0 and _has_table(conn, "chats"):
            cutoff = _cutoff(guest_chat_days, now)
            ids = [
                r[0]
                for r in conn.execute(
                    "SELECT id FROM chats WHERE uid LIKE 'guest-%' AND created < ?", (cutoff,)
                ).fetchall()
            ]
            for chat_id in ids:
                if _has_table(conn, "chat_messages"):
                    conn.execute("DELETE FROM chat_messages WHERE chat_id = ?", (chat_id,))
                conn.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
            out["guest_chats"] = len(ids)
        conn.commit()
    return out


def purge_mcp_events_db(path: str | Path, *, days: int, now: float | None = None) -> dict:
    """Purge MCP tool-call audit events and per-user daily quota counters."""
    now = time.time() if now is None else now
    out = {"mcp_events": 0, "mcp_quota_daily": 0}
    if days <= 0:
        return out
    conn = _open(path)
    if conn is None:
        out["skipped"] = "missing"
        return out
    cutoff = _cutoff(days, now)
    with closing(conn):
        if _has_table(conn, "mcp_events"):
            out["mcp_events"] = conn.execute("DELETE FROM mcp_events WHERE ts < ?", (cutoff,)).rowcount
        if _has_table(conn, "mcp_quota_daily"):
            out["mcp_quota_daily"] = conn.execute(
                "DELETE FROM mcp_quota_daily WHERE day < ?", (_day_str(cutoff),)
            ).rowcount
        conn.commit()
    return out


def purge_leads_db(path: str | Path, *, days: int, now: float | None = None) -> dict:
    """Purge waitlist/contact leads older than the retention window."""
    now = time.time() if now is None else now
    out = {"leads": 0}
    if days <= 0:
        return out
    conn = _open(path)
    if conn is None:
        out["skipped"] = "missing"
        return out
    with closing(conn):
        if _has_table(conn, "leads"):
            out["leads"] = conn.execute(
                "DELETE FROM leads WHERE updated_at < ?", (_cutoff(days, now),)
            ).rowcount
        conn.commit()
    return out


def run(now: float | None = None) -> dict:
    """Apply every configured retention period; return deleted-row counts per step."""
    import config

    result: dict = {}

    def _step(name, fn):
        try:
            result[name] = fn()
        except Exception as exc:  # one failing store must not stop the others
            logger.warning("privacy_retention: %s failed: %s", name, exc)
            result[name] = {"error": type(exc).__name__}

    _step(
        "chats",
        lambda: purge_chats_db(
            config.CHATS_DB_PATH,
            events_days=config.EVENTS_RETENTION_DAYS,
            audit_days=config.AUDIT_EVENTS_RETENTION_DAYS,
            guest_usage_days=config.GUEST_USAGE_RETENTION_DAYS,
            guest_chat_days=config.GUEST_CHAT_RETENTION_DAYS,
            now=now,
        ),
    )

    def _mcp():
        # The MCP role also prunes this DB itself (mcp_server.audit, once a day);
        # this step covers deployments where the DB is mounted here too.
        from mcp_server import audit

        return purge_mcp_events_db(audit.db_path(), days=config.MCP_EVENTS_RETENTION_DAYS, now=now)

    _step("mcp_events", _mcp)
    _step("leads", lambda: purge_leads_db(config.GSC_DB_PATH, days=config.LEADS_RETENTION_DAYS, now=now))

    def _obs():
        from observability import store

        return {"turns": store.prune()}

    def _errors():
        from observability import error_tracking

        return {"error_events": error_tracking.prune()}

    _step("obs", _obs)
    _step("errors", _errors)
    return result


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    result = run()
    print(json.dumps(result, sort_keys=True))
    failed = any(isinstance(v, dict) and "error" in v for v in result.values())
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

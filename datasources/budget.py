"""Shared upstream request budget across processes (web, MCP, ingest).

Each process used to keep its own in-memory rate limiter (HDX client) or none
at all (ReliefWeb), so the real request rate to an upstream was the sum over
all gunicorn workers, the MCP server and the ingest container. This module
keeps one budget per upstream in a small SQLite file shared by every process
(``SYNC_STATE_DB_PATH``, default ``sync_state.db`` next to the indicator
store) and splits it into two lanes:

* ``sync`` — scheduled ingest (``datasources/adapters.py``, WFP prices, the
  corpus ingest). Set with :func:`lane`.
* ``interactive`` — chat and MCP requests (the default).

A lane always gets its reserved share of each window and may use spare
capacity beyond it, minus a small headroom kept for the other lane. A quiet
night lets ingest run at nearly full speed, while a busy chat hour cannot
starve ingest completely (and vice versa).

Every request, refusal and upstream ``429`` is recorded, which is what the
budget alarms in ``scripts/alert_check.py`` read (:func:`usage`).

The budget **fails open**: if the state file cannot be opened or locked, the
request goes ahead and a warning is logged. A broken budget store must never
take chat or ingest down.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import math
import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger("datasources.budget")

LANES = ("sync", "interactive")
_lane: contextvars.ContextVar[str] = contextvars.ContextVar("upstream_budget_lane", default="")


@dataclass(frozen=True)
class Budget:
    upstream: str
    per_minute: int = 0  # 0 = no per-minute cap
    per_day: int = 0  # 0 = no daily cap
    sync_share: float = 0.5  # guaranteed share of each window for the sync lane
    # "enforce" refuses requests past the budget; "observe" lets them through
    # but records them as over budget, so the alarm fires before enforcing.
    mode: str = "enforce"


# Defaults reflect each provider's published or observed limits; override with
# UPSTREAM_BUDGET_<NAME>_PER_MINUTE / _PER_DAY / _SYNC_SHARE.
DEFAULT_BUDGETS: dict[str, Budget] = {
    # HDX HAPI: shared app identifier; config.HDX_RATE_LIMIT is 60/min.
    "hdx": Budget("hdx", per_minute=60, sync_share=0.67),
    # ReliefWeb API: ~1000 calls/day per appname.
    # Observe-only until real usage is known: chat must not start failing on a
    # guessed cap. Set UPSTREAM_BUDGET_RELIEFWEB_MODE=enforce to refuse.
    "reliefweb": Budget("reliefweb", per_minute=60, per_day=1000, sync_share=0.3, mode="observe"),
}

# Host -> upstream name, for callers that only know the URL.
HOSTS: dict[str, str] = {
    "hapi.humdata.org": "hdx",
    "api.reliefweb.int": "reliefweb",
}


def _env_number(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("ignoring invalid %s=%r", name, raw)
        return default


def budget_for(upstream: str) -> Budget | None:
    base = DEFAULT_BUDGETS.get(upstream)
    if base is None:
        return None
    prefix = f"UPSTREAM_BUDGET_{upstream.upper()}_"
    return Budget(
        upstream,
        per_minute=int(_env_number(prefix + "PER_MINUTE", base.per_minute)),
        per_day=int(_env_number(prefix + "PER_DAY", base.per_day)),
        sync_share=min(1.0, max(0.0, _env_number(prefix + "SYNC_SHARE", base.sync_share))),
        mode=_mode(os.getenv(prefix + "MODE", ""), base.mode),
    )


def _mode(raw: str, default: str) -> str:
    value = (raw or "").strip().lower()
    return value if value in {"enforce", "observe"} else default


def upstream_for_url(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    return HOSTS.get(host, "")


def enabled() -> bool:
    return os.getenv("UPSTREAM_BUDGET_ENABLED", "1").strip().lower() not in {"0", "false", "off", "no"}


def current_lane() -> str:
    value = _lane.get() or os.getenv("UPSTREAM_BUDGET_LANE", "").strip().lower()
    return value if value in LANES else "interactive"


@contextlib.contextmanager
def lane(name: str) -> Iterator[None]:
    """Run the block in the given lane (``sync`` for scheduled ingest)."""
    token = _lane.set(name if name in LANES else "interactive")
    try:
        yield
    finally:
        _lane.reset(token)


def db_path() -> str:
    explicit = os.getenv("SYNC_STATE_DB_PATH", "").strip()
    if explicit:
        return explicit
    from datasources import indicators

    return str(Path(indicators.db_path()).with_name("sync_state.db"))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS upstream_events (
    upstream TEXT NOT NULL,
    lane TEXT NOT NULL,
    kind TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_upstream_events ON upstream_events(upstream, kind, ts);
"""

KIND_REQUEST = "request"
KIND_DENIED = "denied"
KIND_RATE_LIMITED = "rate_limited"
KIND_OVER_BUDGET = "over_budget"  # observe mode: past the budget but let through
RETENTION_S = 2 * 86400


def _connect() -> sqlite3.Connection:
    path = db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    return conn


def _count(conn: sqlite3.Connection, upstream: str, since: float, lane_name: str | None = None) -> int:
    if lane_name:
        row = conn.execute(
            "SELECT COUNT(*) FROM upstream_events WHERE upstream=? AND kind=? AND lane=? AND ts>=?",
            (upstream, KIND_REQUEST, lane_name, since),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) FROM upstream_events WHERE upstream=? AND kind=? AND ts>=?",
            (upstream, KIND_REQUEST, since),
        ).fetchone()
    return int(row[0])


HEADROOM_FRACTION = 0.1


def _window_allows(total: int, mine: int, cap: int, share: float) -> bool:
    """A lane always gets its reserved share; past it, spare capacity minus headroom.

    The headroom (10% of the window, at most the other lane's unused
    reservation) keeps a few slots free for the other lane, so ingest cannot
    lock chat out of a provider for a full minute (or day), and vice versa.
    """
    if cap <= 0:
        return True
    if total >= cap:
        return False
    reserved_mine = int(round(cap * share))
    if mine < reserved_mine:
        return True
    other = total - mine
    reserved_other_unused = max(0, (cap - reserved_mine) - other)
    headroom = min(reserved_other_unused, max(1, math.ceil(cap * HEADROOM_FRACTION)))
    return total < cap - headroom


_warned: set[str] = set()


def _warn_once(message: str) -> None:
    key = message.split("(")[0]
    if key not in _warned:
        _warned.add(key)
        logger.warning(message)


def try_acquire(upstream: str, *, now: float | None = None, lane_name: str | None = None) -> tuple[bool, float]:
    """Reserve one request; returns ``(allowed, retry_after_seconds)``."""
    spec = budget_for(upstream)
    if spec is None or not enabled():
        return True, 0.0
    lane_name = lane_name or current_lane()
    moment = time.time() if now is None else now
    try:
        conn = _connect()
    except (sqlite3.Error, OSError) as exc:
        _warn_once(f"upstream budget unavailable ({exc}); allowing requests")
        return True, 0.0
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            share = spec.sync_share if lane_name == "sync" else 1.0 - spec.sync_share
            allowed = True
            retry_after = 0.0
            if spec.per_minute:
                since = moment - 60.0
                total = _count(conn, upstream, since)
                mine = _count(conn, upstream, since, lane_name)
                if not _window_allows(total, mine, spec.per_minute, share):
                    allowed = False
                    oldest = conn.execute(
                        "SELECT MIN(ts) FROM upstream_events WHERE upstream=? AND kind=? AND ts>=?",
                        (upstream, KIND_REQUEST, since),
                    ).fetchone()[0]
                    retry_after = max(0.5, (oldest or moment) + 60.0 - moment)
            if allowed and spec.per_day:
                since = moment - 86400.0
                total = _count(conn, upstream, since)
                mine = _count(conn, upstream, since, lane_name)
                if not _window_allows(total, mine, spec.per_day, share):
                    allowed = False
                    retry_after = 3600.0
            if not allowed and spec.mode == "observe":
                conn.execute(
                    "INSERT INTO upstream_events(upstream, lane, kind, ts) VALUES (?,?,?,?)",
                    (upstream, lane_name, KIND_OVER_BUDGET, moment),
                )
                allowed, retry_after = True, 0.0
            conn.execute(
                "INSERT INTO upstream_events(upstream, lane, kind, ts) VALUES (?,?,?,?)",
                (upstream, lane_name, KIND_REQUEST if allowed else KIND_DENIED, moment),
            )
            # Cheap rolling prune: ~1% of calls.
            if int(moment * 1000) % 100 == 0:
                conn.execute("DELETE FROM upstream_events WHERE ts < ?", (moment - RETENTION_S,))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return allowed, retry_after
    except sqlite3.Error as exc:
        _warn_once(f"upstream budget check failed ({exc}); allowing requests")
        return True, 0.0
    finally:
        conn.close()


def acquire(
    upstream: str,
    *,
    max_wait_s: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> bool:
    """Reserve one request, waiting up to ``max_wait_s`` for the window to free up."""
    deadline = clock() + max(0.0, max_wait_s)
    while True:
        allowed, retry_after = try_acquire(upstream, now=clock())
        if allowed:
            return True
        remaining = deadline - clock()
        if remaining <= 0 or retry_after > remaining:
            logger.warning("upstream budget for %s exhausted (%s lane)", upstream, current_lane())
            return False
        sleep(retry_after)


def record_rate_limited(upstream: str, *, now: float | None = None) -> None:
    """Record an upstream 429 so alarms can see provider pushback."""
    if not upstream or not enabled():
        return
    try:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO upstream_events(upstream, lane, kind, ts) VALUES (?,?,?,?)",
                (upstream, current_lane(), KIND_RATE_LIMITED, time.time() if now is None else now),
            )
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("could not record 429 for %s: %s", upstream, exc)


def usage(*, window_s: float = 3600.0, now: float | None = None) -> dict[str, Any]:
    """Per upstream: requests / refusals / 429s in the window, and daily use vs cap."""
    if not enabled():
        return {"available": False, "error": "disabled", "upstreams": {}}
    moment = time.time() if now is None else now
    out: dict[str, Any] = {}
    try:
        conn = _connect()
    except (sqlite3.Error, OSError) as exc:
        return {"available": False, "error": str(exc)[:200], "upstreams": {}}
    try:
        for name in DEFAULT_BUDGETS:
            spec = budget_for(name)
            assert spec is not None
            counts: dict[str, dict[str, int]] = {}
            for kind, lane_name, count in conn.execute(
                "SELECT kind, lane, COUNT(*) FROM upstream_events WHERE upstream=? AND ts>=? GROUP BY kind, lane",
                (name, moment - window_s),
            ):
                counts.setdefault(kind, {})[lane_name] = int(count)
            day_requests = _count(conn, name, moment - 86400.0)
            out[name] = {
                "per_minute": spec.per_minute,
                "per_day": spec.per_day,
                "sync_share": spec.sync_share,
                "mode": spec.mode,
                "over_budget": counts.get(KIND_OVER_BUDGET, {}),
                "requests": counts.get(KIND_REQUEST, {}),
                "denied": counts.get(KIND_DENIED, {}),
                "rate_limited": counts.get(KIND_RATE_LIMITED, {}),
                "day_requests": day_requests,
                "day_used_pct": round(100.0 * day_requests / spec.per_day, 1) if spec.per_day else None,
            }
    finally:
        conn.close()
    return {"available": True, "window_s": window_s, "upstreams": out}

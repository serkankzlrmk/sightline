"""
mcp_server.quota — per-user quotas, burst limiting, cache and circuit breaker.

Spec §6: index tools are cheap and generous; live tools are costly and tight.
Everything is env-configurable (no hardcoded numbers in the logic beyond the
documented defaults).

Groups
    index : reads from Sightline's own corpus/indicators — no upstream cost
    live  : paid upstreams (news, web search) — v1 is index-only (owner D4)

Controls implemented:
* daily quota per (user, group) with tier defaults;
* per-user burst limit (rolling 60 s window);
* TTL cache whose hits do NOT consume quota (cached live results stay free);
* global daily budget per upstream with a warning at 90 % and a circuit
  breaker that disables live tools for shared-key users at 100 %;
* LLM-friendly quota messages from the spec (§6.5) returned as tool errors.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False

GROUP_INDEX = "index"
GROUP_LIVE = "live"
# SITREP bundle: the server does no LLM work, the client's own model writes the
# report. Capped because a bundle is the front door to a full report, and one
# deliberate report a day is the free contract.
GROUP_GENERATE = "generate"
GROUPS = (GROUP_INDEX, GROUP_LIVE, GROUP_GENERATE)

QUOTA_EXHAUSTED_MESSAGE = (
    "Live search quota for today is used up (resets at 00:00 UTC). Continuing with "
    "Sightline's indexed evidence is possible; tell the user live results are "
    "unavailable. They can add their own API key in Sightline Settings to remove "
    "this limit."
)
INDEX_EXHAUSTED_MESSAGE = (
    "Daily indexed-evidence quota for this account is used up (resets at 00:00 UTC). "
    "Indexed search will be available again tomorrow."
)
BURST_MESSAGE = (
    "Too many requests in a short window. Wait a few seconds and try again — "
    "Sightline applies a per-user burst limit to keep the service available for everyone."
)
BREAKER_MESSAGE = "Live search is temporarily unavailable. Use search_evidence instead."
GENERATE_EXHAUSTED_MESSAGE = (
    "Today's SITREP bundle quota is used up (resets at 00:00 UTC). Use "
    "search_evidence and get_country_brief to assemble evidence directly, or "
    "contact Sightline for a higher limit."
)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


# Tier defaults (spec §6.2). Env overrides keep deployments tunable.
def tier_limits() -> dict[str, dict[str, int]]:
    # Reading is cheap (local FTS/SQLite, no upstream cost), so the limits are
    # generous on purpose: the product bet is that reading widely with mandatory
    # citations produces better reports than a narrow quota would.
    free_index = _env_int("MCP_QUOTA_FREE_INDEX", 500)
    free_live = _env_int("MCP_QUOTA_FREE_LIVE", 30)
    verified_index = _env_int("MCP_QUOTA_VERIFIED_INDEX", 2000)
    verified_live = _env_int("MCP_QUOTA_VERIFIED_LIVE", 120)
    free_generate = _env_int("MCP_QUOTA_FREE_GENERATE", 1)
    verified_generate = _env_int("MCP_QUOTA_VERIFIED_GENERATE", 5)
    return {
        "free": {GROUP_INDEX: free_index, GROUP_LIVE: free_live, GROUP_GENERATE: free_generate},
        "verified_org": {
            GROUP_INDEX: verified_index,
            GROUP_LIVE: verified_live,
            GROUP_GENERATE: verified_generate,
        },
        "sponsored": {
            GROUP_INDEX: _env_int("MCP_QUOTA_SPONSORED_INDEX", verified_index),
            GROUP_LIVE: _env_int("MCP_QUOTA_SPONSORED_LIVE", verified_live),
            GROUP_GENERATE: _env_int("MCP_QUOTA_SPONSORED_GENERATE", verified_generate),
        },
        # BYOK users are limited by their own provider key, not by Sightline live
        # quota; index/generate quota still applies to our storage and evidence.
        "byok": {
            GROUP_INDEX: _env_int("MCP_QUOTA_BYOK_INDEX", verified_index),
            GROUP_LIVE: 10**9,
            GROUP_GENERATE: _env_int("MCP_QUOTA_BYOK_GENERATE", 10),
        },
    }


def burst_limit() -> int:
    return _env_int("MCP_BURST_LIMIT", 30)


def burst_window_s() -> int:
    return _env_int("MCP_BURST_WINDOW", 60)


_DB_OVERRIDE: str | None = None


def configure(path: str) -> None:
    """Bind quota state to a specific DB file (called by create_app)."""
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
            CREATE TABLE IF NOT EXISTS mcp_quota_daily (
                uid   TEXT NOT NULL,
                day   TEXT NOT NULL,
                grp   TEXT NOT NULL,
                used  INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (uid, day, grp)
            );
            CREATE TABLE IF NOT EXISTS mcp_burst (
                uid TEXT NOT NULL,
                ts  REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_burst_uid_ts ON mcp_burst(uid, ts);
            CREATE TABLE IF NOT EXISTS mcp_upstream_daily (
                upstream TEXT NOT NULL,
                day      TEXT NOT NULL,
                used     INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (upstream, day)
            );
            """
        )
        conn.commit()
        _SCHEMA_READY = True


def reset_schema_cache() -> None:
    global _SCHEMA_READY
    with _SCHEMA_LOCK:
        _SCHEMA_READY = False


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


# ── Decisions ──────────────────────────────────────────────────────────────


@dataclass
class Decision:
    allowed: bool
    reason: str = ""
    message: str = ""
    tier: str = "free"
    group: str = GROUP_INDEX
    limit: int = 0
    used: int = 0
    remaining: int = 0

    def as_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "tier": self.tier,
            "group": self.group,
            "limit": self.limit,
            "used": self.used,
            "remaining": self.remaining,
        }


def check_and_consume(uid: str, group: str = GROUP_INDEX, *, tier: str = "free", cost: int = 1) -> Decision:
    """Atomically check quotas and consume one unit when allowed."""
    limits = tier_limits()
    tier_limits_for_user = limits.get(tier) or limits["free"]
    limit = int(tier_limits_for_user.get(group, 0))
    group = group if group in GROUPS else GROUP_INDEX
    if not uid:
        return Decision(False, "unauthenticated", "Authentication required.", tier, group, limit, 0, 0)

    now = time.time()
    day = _today()
    conn = _connect()
    try:
        with conn:
            # Burst limit (rolling window) across all groups.
            window = burst_window_s()
            conn.execute("DELETE FROM mcp_burst WHERE ts < ?", (now - window * 4,))
            recent = conn.execute(
                "SELECT COUNT(*) AS c FROM mcp_burst WHERE uid = ? AND ts >= ?",
                (uid, now - window),
            ).fetchone()["c"]
            if recent >= burst_limit():
                return Decision(False, "burst", BURST_MESSAGE, tier, group, limit, recent, 0)
            conn.execute("INSERT INTO mcp_burst (uid, ts) VALUES (?, ?)", (uid, now))

            row = conn.execute(
                "SELECT used FROM mcp_quota_daily WHERE uid = ? AND day = ? AND grp = ?",
                (uid, day, group),
            ).fetchone()
            used = int(row["used"]) if row else 0
            if used + cost > limit:
                if group == GROUP_GENERATE:
                    message = GENERATE_EXHAUSTED_MESSAGE
                elif group == GROUP_LIVE:
                    message = QUOTA_EXHAUSTED_MESSAGE
                else:
                    message = INDEX_EXHAUSTED_MESSAGE
                return Decision(False, "quota", message, tier, group, limit, used, 0)
            if row:
                conn.execute(
                    "UPDATE mcp_quota_daily SET used = used + ? WHERE uid = ? AND day = ? AND grp = ?",
                    (cost, uid, day, group),
                )
            else:
                conn.execute(
                    "INSERT INTO mcp_quota_daily (uid, day, grp, used) VALUES (?, ?, ?, ?)",
                    (uid, day, group, cost),
                )
            return Decision(True, "", "", tier, group, limit, used + cost, max(0, limit - (used + cost)))
    finally:
        conn.close()


def status(uid: str, *, tier: str = "free", byok: bool = False) -> dict:
    """Quota snapshot for `get_quota_status`."""
    limits = tier_limits().get(tier) or tier_limits()["free"]
    day = _today()
    conn = _connect()
    try:
        rows = conn.execute("SELECT grp, used FROM mcp_quota_daily WHERE uid = ? AND day = ?", (uid, day)).fetchall()
    finally:
        conn.close()
    used = {r["grp"]: int(r["used"]) for r in rows}
    quota = {}
    for group in GROUPS:
        limit = int(limits.get(group, 0))
        used_n = used.get(group, 0)
        quota[group] = {
            "limit": limit,
            "used": used_n,
            "remaining": max(0, limit - used_n),
            "group": {
                GROUP_INDEX: "indexed evidence",
                GROUP_LIVE: "live search",
                GROUP_GENERATE: "SITREP bundle",
            }.get(group, group),
        }
    return {
        "tier": tier,
        "quota": quota,
        "burst": {"limit_per_minute": burst_limit()},
        "byok_active": byok,
        "resets_at": "00:00 UTC",
    }


# ── Global upstream budget + circuit breaker ───────────────────────────────


@dataclass
class Budget:
    upstream: str
    limit: int
    used: int
    state: str = "ok"  # ok | warning | open

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)


def upstream_budget(upstream: str) -> Budget:
    limit = _env_int(f"MCP_BUDGET_{upstream.upper()}_DAILY", 0)
    if limit <= 0:
        return Budget(upstream, 0, 0, "ok")  # unconfigured = no breaker
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT used FROM mcp_upstream_daily WHERE upstream = ? AND day = ?",
            (upstream, _today()),
        ).fetchone()
        used = int(row["used"]) if row else 0
    finally:
        conn.close()
    state = "open" if used >= limit else ("warning" if used >= limit * 0.9 else "ok")
    if state == "warning":
        logger.warning("MCP: upstream %s at %d/%d of its daily budget", upstream, used, limit)
    return Budget(upstream, limit, used, state)


def consume_upstream(upstream: str, cost: int = 1) -> bool:
    """Account one upstream call. False when the breaker is open (call refused)."""
    budget = upstream_budget(upstream)
    if budget.limit <= 0:
        return True
    if budget.state == "open":
        return False
    conn = _connect()
    try:
        with conn:
            conn.execute(
                "INSERT INTO mcp_upstream_daily (upstream, day, used) VALUES (?, ?, ?) "
                "ON CONFLICT(upstream, day) DO UPDATE SET used = used + ?",
                (upstream, _today(), cost, cost),
            )
    finally:
        conn.close()
    return True


# ── TTL cache (live tools; cache hits are free) ────────────────────────────


@dataclass
class TTLCache:
    default_ttl: float = 1800.0
    _entries: dict = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def get(self, key: str):
        with self._lock:
            hit = self._entries.get(key)
            if not hit:
                return None
            value, expires = hit
            if expires <= time.time():
                self._entries.pop(key, None)
                return None
            return value

    def set(self, key: str, value, ttl: float | None = None) -> None:
        with self._lock:
            self._entries[key] = (value, time.time() + (ttl or self.default_ttl))

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def live_ttl(tool_name: str) -> float:
    """Per-tool cache TTLs from the spec (§6.3)."""
    defaults = {
        "search_live_news": 1800,
        "search_live_web": 21600,
        "get_weather": 3600,
        "get_alerts": 900,
    }
    env_key = f"MCP_CACHE_TTL_{tool_name.upper()}"
    return float(_env_int(env_key, defaults.get(tool_name, 1800)))

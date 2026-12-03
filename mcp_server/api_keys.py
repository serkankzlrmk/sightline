"""
mcp_server.api_keys — per-user API keys for programmatic access.

Owner requirement (roadmap Phase 5): a user signs up with email, receives a key,
and can point their own agent/CLI at Sightline. OAuth covers interactive
connectors (Claude/ChatGPT); API keys cover scripts, MCP stdio clients and
integrations that cannot run a browser consent flow.

Security properties:
* the plaintext key is shown **once** at creation and never stored;
* only a SHA-256 hash is persisted (same DB as OAuth state, `mcp_state` volume);
* keys are bound to a uid and a scope set, and carry a label for revocation;
* `last_used_at` is updated lazily (never blocking the request path);
* revocation is immediate — the next request with that key fails.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False

KEY_PREFIX = "sk_sl_"
MAX_ACTIVE_KEYS = int(os.getenv("MCP_MAX_KEYS_PER_USER", "5"))

SCOPES = {
    "sightline:read": "Read cited reports, country briefs, indicators and SITREPs",
    "sightline:proposal": "Use rule-based proposal templates and SMART/consistency checks",
    "sightline:write": "Reserved — no write tools exist in v1",
}
# "sightline:write" is reserved for future write tools: users must not be able
# to self-issue it, so keys can only ever carry the issuable (non-reserved)
# scopes. Issuing reserved scopes to a user key would grant capabilities the
# product does not review.
RESERVED_SCOPES = frozenset({"sightline:write"})
ISSUABLE_SCOPES = frozenset(s for s in SCOPES if s not in RESERVED_SCOPES)

_DB_OVERRIDE: str | None = None


def configure(path: str) -> None:
    """Bind the key store to a specific DB file (called by create_app / Flask)."""
    global _DB_OVERRIDE
    _DB_OVERRIDE = str(path) if path else None
    reset_schema_cache()


def db_path() -> str:
    return _DB_OVERRIDE or os.getenv("MCP_OAUTH_DB_PATH", "mcp_oauth.db")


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
            CREATE TABLE IF NOT EXISTS api_keys (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                uid          TEXT NOT NULL,
                label        TEXT NOT NULL DEFAULT '',
                key_hash     TEXT NOT NULL UNIQUE,
                key_prefix   TEXT NOT NULL DEFAULT '',
                scopes       TEXT NOT NULL DEFAULT 'sightline:read',
                created_at   INTEGER NOT NULL,
                last_used_at INTEGER,
                revoked_at   INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_keys_uid ON api_keys(uid);
            """
        )
        conn.commit()
        _SCHEMA_READY = True


def reset_schema_cache() -> None:
    global _SCHEMA_READY
    with _SCHEMA_LOCK:
        _SCHEMA_READY = False


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def now() -> int:
    return int(time.time())


@dataclass
class IssuedKey:
    key: str  # plaintext — return to the user once, never store
    key_id: int
    prefix: str
    scopes: tuple[str, ...]


def _normalize_scopes(scopes) -> tuple[str, ...]:
    if not scopes:
        return ("sightline:read",)
    if isinstance(scopes, str):
        scopes = [part.strip() for part in scopes.replace(",", " ").split()]
    # Only issuable scopes are accepted; reserved scopes (e.g. sightline:write)
    # are silently dropped so a caller-supplied scope list cannot self-grant them.
    valid = tuple(s for s in scopes if s in ISSUABLE_SCOPES)
    return valid or ("sightline:read",)


def issue_key(uid: str, label: str = "", scopes=None) -> IssuedKey:
    """Create a key for `uid`. Raises ValueError when the user is at the limit."""
    if not uid:
        raise ValueError("uid is required")
    scopes_tuple = _normalize_scopes(scopes)
    conn = _connect()
    try:
        with conn:
            active = conn.execute(
                "SELECT COUNT(*) AS c FROM api_keys WHERE uid = ? AND revoked_at IS NULL",
                (uid,),
            ).fetchone()["c"]
            if active >= MAX_ACTIVE_KEYS:
                raise ValueError(f"key limit reached ({MAX_ACTIVE_KEYS} active) — revoke an old key first")
            key = KEY_PREFIX + secrets.token_urlsafe(32)
            prefix = key[: len(KEY_PREFIX) + 6]
            cur = conn.execute(
                "INSERT INTO api_keys (uid, label, key_hash, key_prefix, scopes, created_at) VALUES (?,?,?,?,?,?)",
                (uid, (label or "")[:80], _hash(key), prefix, " ".join(scopes_tuple), now()),
            )
            key_id = int(cur.lastrowid)
    finally:
        conn.close()
    logger.info("API key issued for uid=%s id=%s scopes=%s", uid, key_id, scopes_tuple)
    return IssuedKey(key=key, key_id=key_id, prefix=prefix, scopes=scopes_tuple)


@dataclass
class KeyContext:
    uid: str
    scopes: tuple[str, ...]
    key_id: int


def verify_key(key: str) -> KeyContext | None:
    """Resolve a plaintext key; None when unknown, revoked or malformed."""
    if not key or not key.startswith(KEY_PREFIX):
        return None
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT id, uid, scopes FROM api_keys WHERE key_hash = ? AND revoked_at IS NULL",
            (_hash(key),),
        ).fetchone()
        if not row:
            return None
        try:
            with conn:
                conn.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now(), row["id"]))
        except sqlite3.OperationalError:
            pass  # last-used bookkeeping must never block a valid key
        return KeyContext(uid=row["uid"], scopes=tuple((row["scopes"] or "").split()), key_id=row["id"])
    finally:
        conn.close()


def list_keys(uid: str) -> list[dict]:
    """Keys for the settings UI — hashes are never returned, only the prefix."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT id, label, key_prefix, scopes, created_at, last_used_at, revoked_at "
            "FROM api_keys WHERE uid = ? ORDER BY created_at DESC",
            (uid,),
        ).fetchall()
    finally:
        conn.close()
    return [
        {
            "id": r["id"],
            "label": r["label"],
            "prefix": r["key_prefix"],
            "scopes": (r["scopes"] or "").split(),
            "created_at": r["created_at"],
            "last_used_at": r["last_used_at"],
            "revoked": r["revoked_at"] is not None,
        }
        for r in rows
    ]


def revoke_key(uid: str, key_id: int) -> bool:
    """Revoke one of the user's keys. False when it does not belong to them."""
    conn = _connect()
    try:
        with conn:
            cur = conn.execute(
                "UPDATE api_keys SET revoked_at = ? WHERE id = ? AND uid = ? AND revoked_at IS NULL",
                (now(), int(key_id), uid),
            )
            return bool(cur.rowcount)
    finally:
        conn.close()


def has_scope(ctx: KeyContext | None, scope: str) -> bool:
    return bool(ctx and scope in ctx.scopes)

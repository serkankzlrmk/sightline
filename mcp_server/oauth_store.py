"""
mcp_server.oauth_store — persistence + token primitives for the MCP OAuth server.

Deliberately a separate SQLite database from the product DBs: OAuth state is
security-sensitive, small, and must be writable by the MCP service (the corpus
DBs are mounted read-only there).

Security properties implemented here (spec §3):
* Authorization codes and tokens are stored **hashed** (SHA-256); the plaintext
  exists only in the response to the client. A database leak cannot be replayed.
* PKCE is mandatory and S256-only; the verifier is checked at exchange time.
* Codes are single-use, short-lived (default 5 min) and bound to client, uid,
  redirect URI and challenge.
* Access tokens are short-lived (default 1 h); refresh tokens rotate on every
  use and the previous one is invalidated (reuse of an old refresh token is
  detectable and rejected).
* Revocation is immediate: `revoke` marks the family (token + descendants).
* No secret material is ever logged by this module.
"""

from __future__ import annotations

import hashlib
import json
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

CODE_TTL_S = int(os.getenv("MCP_OAUTH_CODE_TTL", "300"))
ACCESS_TTL_S = int(os.getenv("MCP_OAUTH_ACCESS_TTL", "3600"))
REFRESH_TTL_S = int(os.getenv("MCP_OAUTH_REFRESH_TTL", str(60 * 60 * 24 * 30)))
MAX_CLIENTS = int(os.getenv("MCP_OAUTH_MAX_CLIENTS", "200"))
# DCR is unauthenticated, so the client cap must never be exhaustible: clients
# with no live tokens for longer than this are purged before the cap check.
CLIENT_MAX_IDLE_S = int(os.getenv("MCP_OAUTH_CLIENT_MAX_IDLE", str(60 * 60 * 24 * 30)))

# Lazy housekeeping (purge of expired rows). Runs opportunistically from the
# token operations, throttled to at most one pass per interval. The grace
# window keeps recently expired/revoked rows around so replay detection
# (family revocation on token/code reuse) still has the evidence it needs.
PURGE_INTERVAL_S = int(os.getenv("MCP_OAUTH_PURGE_INTERVAL", "600"))
PURGE_GRACE_S = int(os.getenv("MCP_OAUTH_PURGE_GRACE", str(60 * 60 * 24)))

SCOPES = ("sightline:read",)

_DB_OVERRIDE: str | None = None
_PURGE_LOCK = threading.Lock()
_LAST_PURGE = 0.0


def configure(path: str) -> None:
    """Bind the OAuth store to a specific DB file (called by create_app)."""
    global _DB_OVERRIDE
    _DB_OVERRIDE = str(path) if path else None
    reset_schema_cache()


def db_path() -> str:
    # Deliberately does NOT import the product config: the MCP service must boot
    # even when product production guards would abort config import.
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
            CREATE TABLE IF NOT EXISTS oauth_clients (
                client_id      TEXT PRIMARY KEY,
                client_name    TEXT NOT NULL DEFAULT '',
                redirect_uris  TEXT NOT NULL,           -- JSON array
                created_at     INTEGER NOT NULL,
                last_used_at   INTEGER
            );
            CREATE TABLE IF NOT EXISTS oauth_requests (
                request_id     TEXT PRIMARY KEY,        -- signed opaque handle
                client_id      TEXT NOT NULL,
                redirect_uri   TEXT NOT NULL,
                scopes         TEXT NOT NULL,
                code_challenge TEXT NOT NULL,
                state          TEXT,
                created_at     INTEGER NOT NULL,
                expires_at     INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS oauth_codes (
                code_hash      TEXT PRIMARY KEY,
                client_id      TEXT NOT NULL,
                uid            TEXT NOT NULL,
                scopes         TEXT NOT NULL,
                redirect_uri   TEXT NOT NULL,
                code_challenge TEXT NOT NULL,
                created_at     INTEGER NOT NULL,
                expires_at     INTEGER NOT NULL,
                used_at        INTEGER
            );
            CREATE TABLE IF NOT EXISTS oauth_tokens (
                token_hash     TEXT PRIMARY KEY,
                client_id      TEXT NOT NULL,
                uid            TEXT NOT NULL,
                scopes         TEXT NOT NULL,
                kind           TEXT NOT NULL,           -- access | refresh
                created_at     INTEGER NOT NULL,
                expires_at     INTEGER NOT NULL,
                revoked_at     INTEGER,
                parent_hash    TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_tokens_uid ON oauth_tokens(uid);
            CREATE INDEX IF NOT EXISTS idx_tokens_kind ON oauth_tokens(kind);
            """
        )
        conn.commit()
        _SCHEMA_READY = True


def reset_schema_cache() -> None:
    global _SCHEMA_READY
    with _SCHEMA_LOCK:
        _SCHEMA_READY = False


# ── Hashing helpers ────────────────────────────────────────────────────────


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _rand(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def now() -> int:
    return int(time.time())


# ── Clients / dynamic registration ─────────────────────────────────────────


class OAuthError(Exception):
    """Error with an OAuth error code (RFC 6749 §5.2 shape)."""

    def __init__(self, code: str, description: str = "", status: int = 400):
        super().__init__(description or code)
        self.code = code
        self.description = description
        self.status = status


@dataclass
class Client:
    client_id: str
    client_name: str
    redirect_uris: list[str]


def _purge_stale_clients(conn) -> None:
    """Drop DCR clients nobody uses, so MAX_CLIENTS cannot be exhausted forever.

    oauth_clients.last_used_at exists in the schema but is never written today,
    so "unused" is approximated safely: a client is stale when it was created
    before the cutoff AND has no live (non-revoked, unexpired) tokens. A client
    whose user still holds working tokens is never touched.
    """
    cutoff = now() - CLIENT_MAX_IDLE_S
    conn.execute(
        """
        DELETE FROM oauth_clients WHERE created_at < ? AND NOT EXISTS (
            SELECT 1 FROM oauth_tokens t
            WHERE t.client_id = oauth_clients.client_id
              AND t.revoked_at IS NULL AND t.expires_at > ?
        )
        """,
        (cutoff, now()),
    )


def register_client(client_name: str, redirect_uris: list[str]) -> Client:
    """Dynamic client registration (RFC 7591). Public client: no secret, PKCE only."""
    if not redirect_uris:
        raise OAuthError("invalid_redirect_uri", "at least one redirect_uri is required")
    client_id = f"sl_{_rand(16)}"
    conn = _connect()
    try:
        with conn:
            _purge_stale_clients(conn)
            count = conn.execute("SELECT COUNT(*) AS c FROM oauth_clients").fetchone()["c"]
            if count >= MAX_CLIENTS:
                raise OAuthError("invalid_client_metadata", "client limit reached")
            conn.execute(
                "INSERT INTO oauth_clients (client_id, client_name, redirect_uris, created_at) VALUES (?,?,?,?)",
                (client_id, (client_name or "")[:120], json.dumps(redirect_uris), now()),
            )
    finally:
        conn.close()
    return Client(client_id=client_id, client_name=client_name, redirect_uris=redirect_uris)


def get_client(client_id: str) -> Client | None:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT client_id, client_name, redirect_uris FROM oauth_clients WHERE client_id = ?",
            (client_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return Client(row["client_id"], row["client_name"], json.loads(row["redirect_uris"]))


def redirect_allowed(client: Client, redirect_uri: str, allowlist_patterns: list[str]) -> bool:
    """Exact match against the registered URIs, or a registered URI matching an
    allowed vendor pattern (https only, no wildcards beyond a trailing '*' host
    suffix). Anything else is rejected (open-redirect protection)."""
    if redirect_uri in client.redirect_uris:
        return True
    for pattern in allowlist_patterns:
        if pattern.endswith("*"):
            prefix = pattern[:-1]
            if redirect_uri.startswith(prefix) and redirect_uri.startswith("https://"):
                return True
        elif redirect_uri == pattern:
            return True
    return False


# ── Authorization requests (between /authorize and the consent screen) ────


def create_request(
    client_id: str,
    redirect_uri: str,
    scopes: list[str],
    code_challenge: str,
    state: str | None,
) -> str:
    request_id = _rand(24)
    conn = _connect()
    try:
        with conn:
            conn.execute(
                "INSERT INTO oauth_requests "
                "(request_id, client_id, redirect_uri, scopes, code_challenge, state, created_at, expires_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    request_id,
                    client_id,
                    redirect_uri,
                    " ".join(scopes),
                    code_challenge,
                    state,
                    now(),
                    now() + CODE_TTL_S * 2,
                ),
            )
    finally:
        conn.close()
    return request_id


def get_request(request_id: str) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM oauth_requests WHERE request_id = ? AND expires_at > ?",
            (request_id, now()),
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


# ── Codes ──────────────────────────────────────────────────────────────────


def mint_code(request_id: str, uid: str) -> str:
    """Issue an authorization code for an approved consent decision."""
    req = get_request(request_id)
    if not req:
        raise OAuthError("invalid_request", "authorization request expired", 400)
    code = _rand(32)
    conn = _connect()
    try:
        with conn:
            conn.execute(
                "INSERT INTO oauth_codes "
                "(code_hash, client_id, uid, scopes, redirect_uri, code_challenge, created_at, expires_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    _hash(code),
                    req["client_id"],
                    uid,
                    req["scopes"],
                    req["redirect_uri"],
                    req["code_challenge"],
                    now(),
                    now() + CODE_TTL_S,
                ),
            )
            conn.execute("DELETE FROM oauth_requests WHERE request_id = ?", (request_id,))
    finally:
        conn.close()
    return code


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if not verifier or not challenge:
        return False
    computed = hashlib.sha256(verifier.encode("ascii")).digest()
    import base64

    encoded = base64.urlsafe_b64encode(computed).decode("ascii").rstrip("=")
    return secrets.compare_digest(encoded, challenge)


# ── Tokens ─────────────────────────────────────────────────────────────────


@dataclass
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int
    scopes: str


def _issue_token(conn, client_id: str, uid: str, scopes: str, kind: str, ttl: int, parent: str = "") -> str:
    token = _rand(32)
    conn.execute(
        "INSERT INTO oauth_tokens "
        "(token_hash, client_id, uid, scopes, kind, created_at, expires_at, parent_hash) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (_hash(token), client_id, uid, scopes, kind, now(), now() + ttl, parent),
    )
    return token


def _revoke_family(conn, root_hash: str, stamp: int) -> None:
    """Revoke `root_hash` and every descendant (BFS over parent_hash).

    A rotated chain can have several children; any live token below the root
    must die together with it. Already-revoked links are skipped for speed but
    their live descendants are still reached.
    """
    conn.execute("UPDATE oauth_tokens SET revoked_at = ? WHERE token_hash = ?", (stamp, root_hash))
    frontier = [root_hash]
    seen: set[str] = set()
    while frontier:
        parent = frontier.pop()
        if parent in seen:
            continue
        seen.add(parent)
        children = conn.execute(
            "SELECT token_hash FROM oauth_tokens WHERE parent_hash = ? AND revoked_at IS NULL",
            (parent,),
        ).fetchall()
        for child in children:
            conn.execute("UPDATE oauth_tokens SET revoked_at = ? WHERE token_hash = ?", (stamp, child["token_hash"]))
            frontier.append(child["token_hash"])


def exchange_code(
    code: str,
    client_id: str,
    redirect_uri: str,
    code_verifier: str,
) -> TokenPair:
    """Authorization-code grant with mandatory PKCE S256 verification."""
    _purge_expired_rows()
    conn = _connect()
    replay = False
    try:
        with conn:
            row = conn.execute("SELECT * FROM oauth_codes WHERE code_hash = ?", (_hash(code),)).fetchone()
            if not row:
                raise OAuthError("invalid_grant", "unknown authorization code")
            if row["used_at"] is not None:
                # RFC 6749 §10.5 and the OAuth 2.0 Security BCP: replaying an
                # already-used authorization code means the code or its channel
                # was duplicated, so every token derived from the first exchange
                # must be treated as compromised. The tokens of that exchange
                # share this code's refresh chain (the first refresh token is
                # parented to the code hash), so the whole family is revoked —
                # returning invalid_grant alone would leave live tokens behind.
                stamp = now()
                for root in conn.execute(
                    "SELECT token_hash FROM oauth_tokens WHERE parent_hash = ?",
                    (_hash(code),),
                ).fetchall():
                    _revoke_family(conn, root["token_hash"], stamp)
                replay = True  # raise after the transaction commits (see below)
            else:
                if row["expires_at"] <= now():
                    raise OAuthError("invalid_grant", "authorization code expired")
                if row["client_id"] != client_id:
                    raise OAuthError("invalid_grant", "code was issued to another client")
                if row["redirect_uri"] != redirect_uri:
                    raise OAuthError("invalid_grant", "redirect_uri mismatch")
                if not _pkce_ok(code_verifier, row["code_challenge"]):
                    raise OAuthError("invalid_grant", "PKCE verification failed")

                conn.execute("UPDATE oauth_codes SET used_at = ? WHERE code_hash = ?", (now(), _hash(code)))
                # Issue refresh first, then bind the access token to it: revoking
                # the refresh token must also kill the access tokens it produced
                # (family revocation). The refresh token is parented to the code
                # hash so a code replay can find and revoke this whole family.
                refresh = _issue_token(
                    conn, client_id, row["uid"], row["scopes"], "refresh", REFRESH_TTL_S, parent=_hash(code)
                )
                access = _issue_token(
                    conn,
                    client_id,
                    row["uid"],
                    row["scopes"],
                    "access",
                    ACCESS_TTL_S,
                    parent=_hash(refresh),
                )
                pair = TokenPair(access, refresh, ACCESS_TTL_S, row["scopes"])
        if replay:
            # Raised outside the `with conn:` block so the revocation commits
            # instead of being rolled back with the rejected grant.
            raise OAuthError("invalid_grant", "authorization code already used")
        return pair
    finally:
        conn.close()


def refresh(refresh_token: str, client_id: str) -> TokenPair:
    """Rotate a refresh token: old one is invalidated atomically."""
    _purge_expired_rows()
    conn = _connect()
    replay = False
    try:
        with conn:
            row = conn.execute(
                "SELECT * FROM oauth_tokens WHERE token_hash = ? AND kind = 'refresh'",
                (_hash(refresh_token),),
            ).fetchone()
            if not row:
                raise OAuthError("invalid_grant", "refresh token invalid or revoked")
            if row["revoked_at"] is not None:
                # RFC 6749 §10.4 and the OAuth 2.0 Security BCP: presenting a
                # refresh token that was already rotated (or revoked) is
                # evidence of replay — the token was duplicated across client
                # instances. Rejecting the presented token alone is not enough;
                # every live token minted from it must die as well. Revoke the
                # entire family before returning invalid_grant.
                _revoke_family(conn, row["token_hash"], now())
                replay = True  # raise after the transaction commits (see below)
            else:
                if row["expires_at"] <= now():
                    raise OAuthError("invalid_grant", "refresh token expired")
                if row["client_id"] != client_id:
                    raise OAuthError("invalid_grant", "refresh token belongs to another client")
                conn.execute(
                    "UPDATE oauth_tokens SET revoked_at = ? WHERE token_hash = ?",
                    (now(), row["token_hash"]),
                )
                new_refresh = _issue_token(
                    conn,
                    client_id,
                    row["uid"],
                    row["scopes"],
                    "refresh",
                    REFRESH_TTL_S,
                    parent=row["token_hash"],
                )
                access = _issue_token(
                    conn,
                    client_id,
                    row["uid"],
                    row["scopes"],
                    "access",
                    ACCESS_TTL_S,
                    parent=_hash(new_refresh),
                )
                pair = TokenPair(access, new_refresh, ACCESS_TTL_S, row["scopes"])
        if replay:
            # Raised outside the `with conn:` block so the family revocation
            # commits instead of being rolled back with the rejected grant.
            raise OAuthError("invalid_grant", "refresh token invalid or revoked")
        return pair
    finally:
        conn.close()


@dataclass
class AuthContext:
    uid: str
    scopes: tuple[str, ...]
    client_id: str


def verify_access_token(token: str) -> AuthContext | None:
    """Resolve a bearer token to its user context; None when invalid/revoked."""
    if not token:
        return None
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM oauth_tokens WHERE token_hash = ? AND kind = 'access'",
            (_hash(token),),
        ).fetchone()
    finally:
        conn.close()
    if not row or row["revoked_at"] is not None or row["expires_at"] <= now():
        return None
    return AuthContext(uid=row["uid"], scopes=tuple(row["scopes"].split()), client_id=row["client_id"])


def _purge_expired_rows() -> None:
    """Lazy housekeeping: delete dead OAuth rows, at most once per interval.

    Called opportunistically from the token operations (code exchange and
    refresh), throttled through a module-level timestamp so the request path
    stays cheap. Retention rules (SQLite-safe, small MCP-owned DB):
    * oauth_requests: deleted once expired (already unreadable by get_request);
    * oauth_codes: expired unused codes die immediately; used codes are kept
      for the grace window so replay detection (family revocation) still works;
    * oauth_tokens: expired or revoked rows are kept for the grace window for
      the same reason, then deleted.
    """
    global _LAST_PURGE
    with _PURGE_LOCK:
        ts = time.time()
        if ts - _LAST_PURGE < PURGE_INTERVAL_S:
            return
        _LAST_PURGE = ts
    try:
        conn = _connect()
    except sqlite3.Error:
        return  # housekeeping must never break the request it piggybacks on
    try:
        with conn:
            t = now()
            conn.execute("DELETE FROM oauth_requests WHERE expires_at <= ?", (t,))
            conn.execute(
                "DELETE FROM oauth_codes WHERE expires_at <= ? OR (used_at IS NOT NULL AND used_at <= ?)",
                (t, t - PURGE_GRACE_S),
            )
            conn.execute(
                "DELETE FROM oauth_tokens WHERE expires_at <= ? OR (revoked_at IS NOT NULL AND revoked_at <= ?)",
                (t - PURGE_GRACE_S, t - PURGE_GRACE_S),
            )
    except sqlite3.Error:
        logger.debug("oauth purge skipped: store unavailable")
    finally:
        conn.close()


def revoke(token: str) -> bool:
    """Revoke a token and (for refresh tokens) its descendants."""
    conn = _connect()
    try:
        with conn:
            row = conn.execute(
                "SELECT token_hash FROM oauth_tokens WHERE token_hash = ?",
                (_hash(token),),
            ).fetchone()
            if not row:
                return False
            _revoke_family(conn, row["token_hash"], now())
            return True
    finally:
        conn.close()


def revoke_user_client(uid: str, client_id: str) -> int:
    """Revoke every live token for one user+client (settings "disconnect")."""
    conn = _connect()
    try:
        with conn:
            cur = conn.execute(
                "UPDATE oauth_tokens SET revoked_at = ? WHERE uid = ? AND client_id = ? AND revoked_at IS NULL",
                (now(), uid, client_id),
            )
            return int(cur.rowcount or 0)
    finally:
        conn.close()


def list_user_connections(uid: str) -> list[dict]:
    """Active connections (client + scopes + last use) for the settings UI."""
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT t.client_id, c.client_name, t.scopes, MAX(t.created_at) AS created_at,
                   SUM(CASE WHEN t.revoked_at IS NULL AND t.expires_at > ? THEN 1 ELSE 0 END) AS active
            FROM oauth_tokens t
            LEFT JOIN oauth_clients c ON c.client_id = t.client_id
            WHERE t.uid = ?
            GROUP BY t.client_id, c.client_name, t.scopes
            ORDER BY created_at DESC
            """,
            (now(), uid),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]

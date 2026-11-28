"""
blueprints/helpers.py — Shared helpers for Flask Blueprints.

Centralises database access, rate limiting, chat state, event logging,
SITREP job management, and other utilities used across multiple blueprints.

Blueprints should import from this module instead of importing server.py
directly, to avoid circular dependencies.
"""

import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import uuid

from config import (
    ADMIN_MESSAGE_LIMIT,
    CHATS_DB_PATH,
    DAILY_MESSAGE_LIMIT,
    DB_PATH,
    PREMIUM_MESSAGE_LIMIT,
    SITREP_JOB_TIMEOUT,
)

# ── SEO public page views ─────────────────────────────────────────────────────
# Daily-aggregate counter for the SEO HTML routes. One row per (date, path),
# UPSERTed on each view. Bot user-agents are skipped so the "SEO compounds"
# metric reflects real visitors, not crawlers.

_BOT_UA_RE = re.compile(
    r"(googlebot|bingbot|duckduckbot|baiduspider|yandex|slurp|"
    r"ia_archiver|facebookexternalhit|twitterbot|linkedinbot|"
    r"petalbot|applebot|ahrefs|semrush|mj12|dotbot|gptbot|"
    r"python-requests|curl|wget|scrapy|headless)",
    re.IGNORECASE,
)


def _is_bot_user_agent(user_agent: str = "") -> bool:
    """True when the UA is a known crawler/bot — excluded from page views."""
    if not user_agent:
        return True  # missing UA is treated as a bot (curl, scripts)
    return bool(_BOT_UA_RE.search(user_agent))


def record_page_view(path: str, user_agent: str = "") -> None:
    """Record one anonymous page view on an SEO route (daily aggregate).

    Skips known crawler user-agents. Missing UA is treated as a bot.
    Writes one row per (date, path); repeated views the same day increment
    the count (UPSERT). Failures are logged at debug level — a broken
    counter must never break the page.
    """
    if _is_bot_user_agent(user_agent):
        return
    try:
        conn = chats_db()
        conn.execute(
            "INSERT INTO page_views (date, path, count) VALUES (?, ?, 1) "
            "ON CONFLICT(date, path) DO UPDATE SET count = count + 1",
            (time.strftime("%Y-%m-%d"), path[:500]),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.debug("Failed to record page view %s: %s", path, e)


def get_page_views(days: int = 30) -> list[dict]:
    """Recent page-view aggregates for admin analytics (per path)."""
    try:
        conn = chats_db()
        rows = conn.execute(
            "SELECT date, path, count FROM page_views "
            "WHERE date >= date('now', ?) ORDER BY date DESC, count DESC LIMIT 500",
            (f"-{int(days)} days",),
        ).fetchall()
        conn.close()
        return [{"date": r[0], "path": r[1], "count": r[2]} for r in rows]
    except Exception as e:
        logger.debug("Failed to read page views: %s", e)
        return []


logger = logging.getLogger(__name__)

# ── Chat database connection ─────────────────────────────────────────────────

_chats_lock = threading.Lock()
_user_active_chat = {}  # uid → chat_id
_user_active_chat_lock = threading.Lock()
_user_agent_busy = {}  # uid → bool
_user_agent_busy_since = {}  # uid → timestamp
_user_agent_busy_lock = threading.Lock()
_AGENT_BUSY_TIMEOUT = int(os.getenv("AGENT_BUSY_TIMEOUT", "120"))

# ── Per-IP API rate limiting ─────────────────────────────────────────────────

_api_rate_lock = threading.Lock()
_api_rate_counts = {}  # ip → {date: str, count: int}
_API_DAILY_LIMIT = int(os.getenv("API_DAILY_LIMIT", "100"))

# ── SITREP job runner state ──────────────────────────────────────────────────

_jobs: dict = {}
_jobs_lock = threading.Lock()
_JOBS_MAX_AGE = int(os.getenv("SITREP_JOBS_MAX_AGE", "3600"))

# ── Nonce store for SITREP stream auth ───────────────────────────────────────

_stream_nonces: dict = {}
_stream_nonces_lock = threading.Lock()
_STREAM_NONCE_TTL = int(os.getenv("STREAM_NONCE_TTL", "300"))

# ── ANSI / GPU noise suppression ─────────────────────────────────────────────

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[mGKHF]")
_NOISE = [
    "onnxruntime",
    "tensorrt",
    "cublas",
    "cudnn",
    "ep error",
    "falling back to",
    "onnxruntime_providers",
    "executionprovider",
    "requires",
    "from tensorrt",
    "cann execution",
    "cublaslt",
    "provider_bridge_ort",
    "cudaexecutionprovider",
    "tensorrtexecutionprovider",
]


# ═══════════════════════════════════════════════════════════════════════════
# Database connections
# ═══════════════════════════════════════════════════════════════════════════


_chats_schema_ready = False
_chats_schema_lock = threading.Lock()


def chats_db():
    """Return a connection to the chats SQLite database.

    Lazily runs init_chats_db() (idempotent CREATE TABLE + migrations) on the
    first connection per process, so a newly-added column (e.g.
    chat_messages.meta) auto-applies to pre-existing volume databases without a
    manual migration step.
    """
    conn = sqlite3.connect(str(CHATS_DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    _ensure_chats_schema()
    return conn


def _ensure_chats_schema():
    """Run init_chats_db() once per process (thread-safe, recursion-safe)."""
    global _chats_schema_ready
    if _chats_schema_ready:
        return
    with _chats_schema_lock:
        if _chats_schema_ready:
            return
        # Set BEFORE init_chats_db() so its internal chats_db() call doesn't recurse.
        _chats_schema_ready = True
        try:
            init_chats_db()
        except Exception as e:
            _chats_schema_ready = False  # allow retry on next connection
            logger.warning("Chats schema init failed: %s", e)


def db_conn():
    """Return a connection to the reliefweb SQLite database with WAL mode."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def row_to_dict(row):
    """Convert a sqlite3.Row to a plain dict."""
    return dict(row)


def parse_countries(json_str):
    """Parse a JSON string of countries, returning [] on failure."""
    try:
        return json.loads(json_str or "[]")
    except Exception:
        return []


# ═══════════════════════════════════════════════════════════════════════════
# Rate limiting
# ═══════════════════════════════════════════════════════════════════════════


def check_api_rate_limit():
    """Per-IP rate limit for API endpoints. Returns (ok, remaining)."""
    from datetime import date

    from flask import request

    from auth import _dev_mode

    if _dev_mode():
        return True, 9999
    today = date.today().isoformat()
    ip = request.remote_addr or "0.0.0.0"
    with _api_rate_lock:
        if len(_api_rate_counts) > 1000:
            stale = [k for k, v in _api_rate_counts.items() if v["date"] != today]
            for k in stale:
                del _api_rate_counts[k]
        entry = _api_rate_counts.get(ip)
        if not entry or entry["date"] != today:
            entry = {"date": today, "count": 0}
            _api_rate_counts[ip] = entry
        entry["count"] += 1
        remaining = max(0, _API_DAILY_LIMIT - entry["count"])
    return entry["count"] <= _API_DAILY_LIMIT, remaining


def check_rate_limit(uid: str, role: str = "free") -> dict:
    """Check daily message count for a user. Returns {remaining, limit, used}."""
    from datetime import date

    today = date.today().isoformat()
    conn = chats_db()
    try:
        row = conn.execute("SELECT date, count FROM rate_limits WHERE uid = ?", (uid,)).fetchone()
        if row and row["date"] == today:
            used = row["count"]
        else:
            used = 0
    finally:
        conn.close()
    if role == "admin":
        limit = ADMIN_MESSAGE_LIMIT  # effectively unlimited, env-overridable
    elif role == "premium":
        limit = PREMIUM_MESSAGE_LIMIT
    else:
        limit = DAILY_MESSAGE_LIMIT
    remaining = max(0, limit - used)
    allowed = remaining > 0
    return {"remaining": remaining, "limit": limit, "used": used, "allowed": allowed}


def check_and_increment_rate_limit(uid: str, role: str = "free") -> dict:
    """Atomically check the daily rate limit AND increment the counter.
    Returns {remaining, limit, used, allowed}.
    """
    from datetime import date

    today = date.today().isoformat()
    if role == "admin":
        limit = ADMIN_MESSAGE_LIMIT  # effectively unlimited, env-overridable
    elif role == "premium":
        limit = PREMIUM_MESSAGE_LIMIT
    else:
        limit = DAILY_MESSAGE_LIMIT
    conn = chats_db()
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        with conn:
            row = conn.execute("SELECT date, count FROM rate_limits WHERE uid = ?", (uid,)).fetchone()
            if row and row["date"] == today:
                used = row["count"]
            else:
                used = 0
            allowed = used < limit
            if allowed:
                new_count = used + 1
                if row:
                    conn.execute("UPDATE rate_limits SET count = ? WHERE uid = ?", (new_count, uid))
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO rate_limits (uid, date, count) VALUES (?, ?, 1)",
                        (uid, today),
                    )
            else:
                new_count = used
        remaining = max(0, limit - new_count)
        return {"remaining": remaining, "limit": limit, "used": new_count, "allowed": allowed}
    finally:
        conn.close()


def increment_rate_limit(uid: str) -> int:
    """Atomically increment daily message count for a user. Returns new count."""
    from datetime import date

    today = date.today().isoformat()
    conn = chats_db()
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        with conn:
            row = conn.execute("SELECT date, count FROM rate_limits WHERE uid = ?", (uid,)).fetchone()
            if row and row["date"] == today:
                new_count = row["count"] + 1
                conn.execute("UPDATE rate_limits SET count = ? WHERE uid = ?", (new_count, uid))
            else:
                new_count = 1
                conn.execute(
                    "INSERT OR REPLACE INTO rate_limits (uid, date, count) VALUES (?, ?, 1)",
                    (uid, today),
                )
    finally:
        conn.close()
    return new_count


# ═══════════════════════════════════════════════════════════════════════════
# Chat database schema initialisation
# ═══════════════════════════════════════════════════════════════════════════


def init_chats_db():
    """Create chats tables if they don't exist."""
    conn = chats_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS chats (
            id       TEXT PRIMARY KEY,
            uid      TEXT NOT NULL DEFAULT '',
            title    TEXT NOT NULL DEFAULT 'New Chat',
            created  REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chat_messages (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id  TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
            role     TEXT NOT NULL,
            content  TEXT NOT NULL,
            ts       REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_chatmsg_chat ON chat_messages(chat_id);
        CREATE TABLE IF NOT EXISTS rate_limits (
            uid  TEXT PRIMARY KEY,
            date TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS events (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            ts        REAL NOT NULL,
            uid       TEXT NOT NULL DEFAULT '',
            event     TEXT NOT NULL,
            props     TEXT NOT NULL DEFAULT '{}',
            session   TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS page_views (
            date  TEXT NOT NULL,
            path  TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (date, path)
        );
        CREATE INDEX IF NOT EXISTS idx_events_ts    ON events(ts);
        CREATE INDEX IF NOT EXISTS idx_events_uid   ON events(uid);
        CREATE INDEX IF NOT EXISTS idx_events_event ON events(event);
        CREATE TABLE IF NOT EXISTS guest_usage (
            guest_id   TEXT PRIMARY KEY,
            messages   INTEGER NOT NULL DEFAULT 0,
            first_at   REAL NOT NULL,
            last_at    REAL NOT NULL,
            ip_hash    TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_guest_usage_ip ON guest_usage(ip_hash, last_at);
        CREATE TABLE IF NOT EXISTS users (
            uid            TEXT PRIMARY KEY,
            email          TEXT NOT NULL DEFAULT '',
            role           TEXT NOT NULL DEFAULT 'free',
            created_at     REAL NOT NULL,
            last_seen      REAL NOT NULL,
            signup_source  TEXT NOT NULL DEFAULT 'web'
        );
        CREATE TABLE IF NOT EXISTS user_llm_credentials (
            uid               TEXT PRIMARY KEY,
            provider          TEXT NOT NULL,
            key_ciphertext    TEXT NOT NULL,
            key_last4         TEXT NOT NULL DEFAULT '',
            status            TEXT NOT NULL DEFAULT 'active',
            created_at        REAL NOT NULL,
            last_validated_at REAL NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_chats_uid ON chats(uid);
    """)
    # Migration: add uid column if missing
    cols = [r[1] for r in conn.execute("PRAGMA table_info(chats)").fetchall()]
    if "uid" not in cols:
        conn.execute("ALTER TABLE chats ADD COLUMN uid TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chats_uid ON chats(uid)")
        conn.commit()
    # Migration: add meta column to chat_messages for turn telemetry
    msg_cols = [r[1] for r in conn.execute("PRAGMA table_info(chat_messages)").fetchall()]
    if "meta" not in msg_cols:
        conn.execute("ALTER TABLE chat_messages ADD COLUMN meta TEXT NOT NULL DEFAULT '{}'")
    conn.commit()
    conn.close()


# ═══════════════════════════════════════════════════════════════════════════
# Event logging & user tracking
# ═══════════════════════════════════════════════════════════════════════════


def log_audit(uid: str, action: str, target: str = "", details: dict | None = None) -> None:
    """Record an admin action in the events table (event='audit:<action>')."""
    props = {"target": str(target or "")}
    props.update(details or {})
    log_event(uid, f"audit:{action}", props)


def log_event(uid: str, event: str, props: dict = None, session: str = ""):
    """Log a user/system event to the local events table."""
    try:
        conn = chats_db()
        conn.execute(
            "INSERT INTO events (ts, uid, event, props, session) VALUES (?, ?, ?, ?, ?)",
            (time.time(), uid or "", event, json.dumps(props or {}), session),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.debug("Failed to log event %s: %s", event, e)


def upsert_user(uid: str, email: str = "", role: str = "free", signup_source: str = "web", force_role: bool = False):
    """Insert or update a user in the local users table.

    By default role is only written on INSERT (new user) — the stored role
    is preserved so a stale Firebase claim cannot silently escalate a user.
    Pass force_role=True to overwrite the stored role (used by set_user_role
    when an admin explicitly changes a user's role).
    """
    if not uid:
        return
    try:
        conn = chats_db()
        now = time.time()
        if force_role:
            conn.execute(
                """
                INSERT INTO users (uid, email, role, created_at, last_seen, signup_source)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    email     = excluded.email,
                    role      = excluded.role,
                    last_seen = excluded.last_seen
            """,
                (uid, email, role, now, now, signup_source),
            )
        else:
            conn.execute(
                """
                INSERT INTO users (uid, email, role, created_at, last_seen, signup_source)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    email     = excluded.email,
                    last_seen = excluded.last_seen
            """,
                (uid, email, role, now, now, signup_source),
            )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.debug("Failed to upsert user %s: %s", uid, e)


def get_user_role(uid: str) -> str:
    """Return the stored role for a user from the local users table.

    Returns 'free' if the user is not present (or on any DB error) so a
    missing row never escalates privileges. The local users table is the
    source of truth for role.
    """
    if not uid:
        return "free"
    try:
        conn = chats_db()
        try:
            row = conn.execute("SELECT role FROM users WHERE uid = ?", (uid,)).fetchone()
        finally:
            conn.close()
        if row and row["role"] in ("free", "premium", "admin"):
            return row["role"]
        return "free"
    except Exception as e:
        logger.debug("get_user_role failed for %s: %s", uid, e)
        return "free"


def get_user_role_or_none(uid: str) -> str | None:
    """Return the stored role, or None if the user has no row in the table.

    Used by _resolve_role to distinguish 'no DB record' (fall back to
    Firebase claim) from 'DB record says free' (source of truth wins).
    """
    if not uid:
        return None
    try:
        conn = chats_db()
        try:
            row = conn.execute("SELECT role FROM users WHERE uid = ?", (uid,)).fetchone()
        finally:
            conn.close()
        if row and row["role"] in ("free", "premium", "admin"):
            return row["role"]
        return None
    except Exception as e:
        logger.debug("get_user_role_or_none failed for %s: %s", uid, e)
        return None


# ═══════════════════════════════════════════════════════════════════════════
# Chat CRUD helpers
# ═══════════════════════════════════════════════════════════════════════════


def new_chat_id():
    """Generate a new unique chat ID."""
    return uuid.uuid4().hex[:8]


def db_chat_exists(chat_id):
    conn = chats_db()
    row = conn.execute("SELECT 1 FROM chats WHERE id = ?", (chat_id,)).fetchone()
    conn.close()
    return row is not None


def db_create_chat(chat_id, uid="", title="New Chat"):
    conn = chats_db()
    conn.execute("INSERT INTO chats (id, uid, title, created) VALUES (?, ?, ?, ?)", (chat_id, uid, title, time.time()))
    conn.commit()
    conn.close()


def db_get_chats_by_uid(uid):
    conn = chats_db()
    rows = conn.execute(
        "SELECT c.id, c.title, c.created, COUNT(m.id) AS msg_count "
        "FROM chats c LEFT JOIN chat_messages m ON m.chat_id = c.id "
        "WHERE c.uid = ? "
        "GROUP BY c.id ORDER BY c.created DESC",
        (uid,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def db_chat_belongs_to(chat_id, uid):
    conn = chats_db()
    row = conn.execute("SELECT uid FROM chats WHERE id = ?", (chat_id,)).fetchone()
    conn.close()
    return row is not None and row["uid"] == uid


def db_add_message(chat_id, role, content, meta=None):
    conn = chats_db()
    conn.execute(
        "INSERT INTO chat_messages (chat_id, role, content, ts, meta) VALUES (?, ?, ?, ?, ?)",
        (chat_id, role, content, time.time(), json.dumps(meta) if meta else "{}"),
    )
    conn.commit()
    conn.close()


def db_get_messages(chat_id):
    conn = chats_db()
    rows = conn.execute(
        "SELECT id, role, content, ts, meta FROM chat_messages WHERE chat_id = ? ORDER BY id",
        (chat_id,),
    ).fetchall()
    conn.close()
    results = []
    for r in rows:
        d = dict(r)
        meta_str = d.pop("meta", "{}")
        try:
            d["meta"] = json.loads(meta_str) if meta_str else {}
        except (json.JSONDecodeError, TypeError):
            d["meta"] = {}
        results.append(d)
    return results


def db_rename_chat(chat_id, title):
    conn = chats_db()
    conn.execute("UPDATE chats SET title = ? WHERE id = ?", (title, chat_id))
    conn.commit()
    conn.close()


def db_delete_chat(chat_id):
    conn = chats_db()
    conn.execute("DELETE FROM chat_messages WHERE chat_id = ?", (chat_id,))
    conn.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
    conn.commit()
    conn.close()


def db_clear_messages(chat_id):
    conn = chats_db()
    conn.execute("DELETE FROM chat_messages WHERE chat_id = ?", (chat_id,))
    conn.execute("UPDATE chats SET title = 'New Chat' WHERE id = ?", (chat_id,))
    conn.commit()
    conn.close()


def db_update_message_meta(message_id, meta):
    """Update the meta JSON column for a specific chat message."""
    conn = chats_db()
    conn.execute(
        "UPDATE chat_messages SET meta = ? WHERE id = ?",
        (json.dumps(meta), message_id),
    )
    conn.commit()
    conn.close()


def ensure_active_chat(uid=""):
    """Return the active chat_id for the user, creating one if needed."""
    with _chats_lock:
        with _user_active_chat_lock:
            cid = _user_active_chat.get(uid)
            if cid and db_chat_exists(cid) and (not uid or db_chat_belongs_to(cid, uid)):
                return cid
            if uid:
                conn = chats_db()
                row = conn.execute(
                    "SELECT id FROM chats WHERE uid = ? ORDER BY created DESC LIMIT 1", (uid,)
                ).fetchone()
                conn.close()
                if row and db_chat_belongs_to(row["id"], uid):
                    _user_active_chat[uid] = row["id"]
                    return row["id"]
            cid = new_chat_id()
            db_create_chat(cid, uid=uid)
            _user_active_chat[uid] = cid
            return cid


def load_langchain_messages(chat_id):
    """Load messages from DB as LangChain message objects."""
    from langchain_core.messages import AIMessage, HumanMessage

    rows = db_get_messages(chat_id)
    msgs = []
    for r in rows:
        if r["role"] == "user":
            msgs.append(HumanMessage(content=r["content"]))
        elif r["role"] == "assistant":
            msgs.append(AIMessage(content=r["content"]))
    return msgs


# ── Agent singleton ──────────────────────────────────────────────────────────

_relief_agent = None
_agent_lock = threading.Lock()


def get_agent():
    """Lazy-load the LangGraph agent singleton."""
    global _relief_agent
    if _relief_agent is None:
        with _agent_lock:
            if _relief_agent is None:
                from agent.relief_agent import relief_agent

                _relief_agent = relief_agent
    return _relief_agent


def generate_chat_title(chat_id: str, user_msg: str, ai_reply: str, credential=None):
    """Generate a short chat title using the LLM in a background thread.

    ``credential`` (agent/credentials.py CredentialContext, BYOK) routes this
    small call through the user's own key when their provider can serve the
    title model; None keeps the legacy server-key behavior (cron, server tier).
    """

    def _do():
        try:
            from agent.model import build_chat_model
            from config import config as _cfg

            mini = build_chat_model(
                _cfg.LLM_MODEL,
                temperature=0.3,
                max_tokens=30,
                timeout=30,
                credential=credential,
            )
            prompt = (
                "Generate a very short title (max 6 words, no quotes) "
                "for this chat conversation:\n"
                f"User: {user_msg[:200]}\n"
                f"Assistant: {ai_reply[:200]}"
            )
            resp = mini.invoke(prompt)
            title = resp.content.strip().strip("\"'").strip()[:60]
            if title:
                db_rename_chat(chat_id, title)
                logger.info("Chat title generated: chat_id=%s title=%s", chat_id, title)
            else:
                logger.warning("Chat title generation returned empty for chat_id=%s", chat_id)
        except Exception as exc:
            logger.warning("Chat title generation failed for chat_id=%s: %s", chat_id, exc)

    threading.Thread(target=_do, daemon=True).start()


# ═══════════════════════════════════════════════════════════════════════════
# SITREP job runner
# ═══════════════════════════════════════════════════════════════════════════


def create_stream_nonce(uid: str, job_id: str = "") -> str:
    """Create a single-use nonce for SITREP stream access."""
    nonce = secrets.token_urlsafe(32)
    with _stream_nonces_lock:
        _stream_nonces[nonce] = {
            "uid": uid,
            "job_id": job_id,
            "expires": time.time() + _STREAM_NONCE_TTL,
            "used": False,
        }
    return nonce


def consume_stream_nonce(nonce: str, uid: str, job_id: str = "") -> bool:
    """Validate and consume a stream nonce. Returns True if valid."""
    with _stream_nonces_lock:
        entry = _stream_nonces.get(nonce)
        if entry is None:
            return False
        if entry["used"]:
            return False
        if time.time() > entry["expires"]:
            del _stream_nonces[nonce]
            return False
        if entry["uid"] != uid:
            return False
        if entry.get("job_id") and job_id and entry["job_id"] != job_id:
            return False
        entry["used"] = True
        return True


def cleanup_stream_nonces():
    """Remove expired nonces. Called periodically."""
    now = time.time()
    with _stream_nonces_lock:
        expired = [k for k, v in _stream_nonces.items() if now > v["expires"]]
        for k in expired:
            del _stream_nonces[k]


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from text."""
    return _ANSI_RE.sub("", text)


def is_gpu_noise(line: str) -> bool:
    """Check if a line is GPU/TensorRT noise that should be filtered."""
    lo = line.lower()
    return any(kw in lo for kw in _NOISE)


def run_job(job_id: str, cmd: list, base_dir: str = None):
    """Run a SITREP pipeline job as a subprocess, streaming output via queue."""
    from config import BASE_DIR as _BASE_DIR

    if base_dir is None:
        base_dir = str(_BASE_DIR)
    q = _jobs[job_id]["queue"]
    proc = None
    try:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=base_dir,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        with _jobs_lock:
            _jobs[job_id]["proc"] = proc

        deadline = time.time() + SITREP_JOB_TIMEOUT
        # Deadline-aware read loop: select() wakes on output OR every <=5s so
        # a silent-but-stalled subprocess (open pipe, no bytes) still hits the
        # deadline — a blocking readline() would hang the job thread forever.
        import select as _select

        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                q.put(f"[SERVER TIMEOUT] SITREP job exceeded {SITREP_JOB_TIMEOUT}s, terminating.")
                logger.warning("SITREP job %s exceeded %ds timeout, terminating", job_id, SITREP_JOB_TIMEOUT)
                try:
                    proc.terminate()
                    time.sleep(5)
                    if proc.poll() is None:
                        proc.kill()
                except Exception:
                    pass
                break
            ready, _r, _w = _select.select([proc.stdout], [], [], min(remaining, 5.0))
            if not ready:
                # No output in the window; process still running — keep waiting
                # until the deadline above fires.
                continue
            raw_line = proc.stdout.readline()
            if not raw_line:
                if proc.poll() is not None:
                    break
                # EOF while the process is still alive: brief backoff, the
                # deadline check above still bounds the wait.
                time.sleep(0.1)
                continue
            line = strip_ansi(raw_line.rstrip())
            if not line:
                continue
            if is_gpu_noise(line):
                q.put(f"[GPU_WARN] {line}")
            else:
                q.put(line)

        proc.wait()
        exit_code = proc.returncode
        with _jobs_lock:
            _jobs[job_id]["status"] = "done" if exit_code == 0 else "error"
            _jobs[job_id]["finished_at"] = time.time()
            _jobs[job_id]["exit_code"] = exit_code
    except Exception as exc:
        q.put(f"[SERVER ERROR] {exc}")
        with _jobs_lock:
            _jobs[job_id]["status"] = "error"
            _jobs[job_id]["finished_at"] = time.time()
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                time.sleep(1)
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
        q.put(None)  # sentinel


# ═══════════════════════════════════════════════════════════════════════════
# Proposal helpers
# ═══════════════════════════════════════════════════════════════════════════

PROPOSAL_SECTIONS = [
    "cover",
    "background",
    "needs_assessment",
    "toc",
    "logframe",
    "methodology",
    "budget",
    "mne_framework",
    "risk_matrix",
    "sustainability",
    "coordination",
    "final_review",
]

PROPOSAL_SECTION_LABELS = {
    "cover": "Cover Page",
    "background": "Context & Background",
    "needs_assessment": "Needs Assessment",
    "toc": "Theory of Change",
    "logframe": "Logical Framework",
    "methodology": "Methodology",
    "budget": "Budget Summary",
    "mne_framework": "Monitoring & Evaluation",
    "risk_matrix": "Risk Matrix",
    "sustainability": "Sustainability & Exit",
    "coordination": "Coordination",
    "final_review": "Final Review & Export",
}

SECTION_DB_FIELDS = {
    "cover": "cover_page",
    "background": "background",
    "needs_assessment": "needs_assessment",
    "toc": "toc",
    "logframe": "logframe",
    "methodology": "methodology",
    "budget": "budget",
    "mne_framework": "mne_framework",
    "risk_matrix": "risk_matrix",
    "sustainability": "sustainability",
    "coordination": "coordination",
    "final_review": "narrative",
}


# ═══════════════════════════════════════════════════════════════════════════
# Bulletin & ChromaDB helpers
# ═══════════════════════════════════════════════════════════════════════════


def trim_bulletin_for_preview(bulletin: dict) -> dict:
    """Trim a full bulletin for public preview."""
    trimmed = dict(bulletin)
    if "crises" in trimmed:
        trimmed_crises = []
        for c in trimmed["crises"]:
            tc = dict(c)
            tc.pop("sources", None)
            tc.pop("hdx_key_figures", None)
            trimmed_crises.append(tc)
        trimmed["crises"] = trimmed_crises
    return trimmed


_chroma_adapter = None
_chroma_adapter_lock = threading.Lock()


def get_chroma_adapter():
    """Lazy-load the ChromaDB adapter singleton."""
    global _chroma_adapter
    if _chroma_adapter is not None:
        return _chroma_adapter
    with _chroma_adapter_lock:
        if _chroma_adapter is not None:
            return _chroma_adapter
        from sitrep.chroma_adapter import ChromaAdapter

        _chroma_adapter = ChromaAdapter()
        return _chroma_adapter


# ── Backward-compatible aliases (server.py legacy names) ─────────────────────
# These allow existing `import server` references in blueprints to work
# during the transition period. Once all blueprints import from helpers,
# these can be removed from server.py.

_chats_db = chats_db
_db_conn = db_conn
_row_to_dict = row_to_dict
_parse_countries = parse_countries
_log_event = log_event
_log_audit = log_audit
_upsert_user = upsert_user
_new_chat_id = new_chat_id
_db_chat_exists = db_chat_exists
_db_create_chat = db_create_chat
_db_get_chats_by_uid = db_get_chats_by_uid
_db_chat_belongs_to = db_chat_belongs_to
_db_add_message = db_add_message
_db_get_messages = db_get_messages
_db_rename_chat = db_rename_chat
_db_delete_chat = db_delete_chat
_db_clear_messages = db_clear_messages
_db_update_message_meta = db_update_message_meta
_ensure_active_chat = ensure_active_chat
_load_langchain_messages = load_langchain_messages
_get_agent = get_agent
_generate_chat_title = generate_chat_title
_check_rate_limit = check_rate_limit
_check_and_increment_rate_limit = check_and_increment_rate_limit
_increment_rate_limit = increment_rate_limit
_init_chats_db = init_chats_db
_check_api_rate_limit = check_api_rate_limit
_create_stream_nonce = create_stream_nonce
_consume_stream_nonce = consume_stream_nonce
_cleanup_stream_nonces = cleanup_stream_nonces
_strip_ansi = strip_ansi
_is_gpu_noise = is_gpu_noise
_run_job = run_job
_get_chroma_adapter = get_chroma_adapter
_trim_bulletin_for_preview = trim_bulletin_for_preview

MANUAL_ID_BASE = 9_000_000_000  # manual TR-prefixed IDs start above this

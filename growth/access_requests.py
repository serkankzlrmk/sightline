"""Quota/access requests from assistant users ("I need more than 1 SITREP/day").

Stored in the growth DB next to leads so sales follow-up never mixes with user
data. Captures intent (organisation, role, need) and never stores draft content.
"""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

from config import GSC_DB_PATH

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS access_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL DEFAULT '',
    email       TEXT NOT NULL,
    organization TEXT NOT NULL DEFAULT '',
    role        TEXT NOT NULL DEFAULT '',
    use_case    TEXT NOT NULL DEFAULT '',
    requested   TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_access_created ON access_requests(created_at);
"""


def _connection() -> sqlite3.Connection:
    path = Path(GSC_DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def add_request(
    *,
    email: str,
    name: str = "",
    organization: str = "",
    role: str = "",
    use_case: str = "",
    requested: str = "",
    source: str = "",
) -> bool:
    """Store a request. Returns False on invalid input (email or missing use case)."""
    email = (email or "").strip().lower()
    use_case = (use_case or "").strip()
    if not _EMAIL_RE.match(email) or len(use_case) < 10:
        return False
    conn = _connection()
    try:
        with conn:
            conn.execute(
                "INSERT INTO access_requests "
                "(name, email, organization, role, use_case, requested, source, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    (name or "").strip()[:120],
                    email[:254],
                    (organization or "").strip()[:160],
                    (role or "").strip()[:120],
                    use_case[:2000],
                    (requested or "").strip()[:120],
                    (source or "").strip()[:120],
                    time.time(),
                ),
            )
        return True
    finally:
        conn.close()


def list_requests(limit: int = 100) -> list[dict]:
    conn = _connection()
    try:
        rows = conn.execute(
            "SELECT id, name, email, organization, role, use_case, requested, source, created_at "
            "FROM access_requests ORDER BY created_at DESC LIMIT ?",
            (max(1, min(int(limit or 100), 500)),),
        ).fetchall()
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "email": r["email"],
                "organization": r["organization"],
                "role": r["role"],
                "use_case": r["use_case"],
                "requested": r["requested"],
                "source": r["source"],
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["created_at"])),
            }
            for r in rows
        ]
    finally:
        conn.close()


def count() -> int:
    conn = _connection()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM access_requests").fetchone()[0])
    finally:
        conn.close()

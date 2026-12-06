"""
sql_tools.py — Read-only SQL query tool for the Sightline agent.

Provides a single @tool function that lets the agent run read-only SQL queries
against the reliefweb.db SQLite database with engine-level enforcement:
  - SQLite `set_authorizer` restricts operations to SELECT/READ/FUNCTION and
    masks sensitive columns at the engine level (defeating column-alias bypass).
  - SQLite `set_progress_handler` enforces a real wall-clock execution timeout
    (default 5.0s) so Cartesian joins or recursive CTE bombs are interrupted.

SECURITY: This tool only queries the reports database (reliefweb.db).
The chats database is NOT accessible to prevent user data leakage.
"""

import logging
import re
import sqlite3
import time
from pathlib import Path

from langchain.tools import tool

logger = logging.getLogger(__name__)

# Read-only SQL keywords that are ALLOWED (case-insensitive)
_SELECT_ONLY_PATTERN = re.compile(
    r"^\s*(SELECT|WITH)\s",
    re.IGNORECASE,
)

# Dangerous keywords checked as an early fast-fail layer (engine authorizer is authoritative)
_FORBIDDEN_KEYWORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX)\b",
    re.IGNORECASE,
)

# Columns that contain PII or sensitive data — blocked at the SQLite authorizer layer
_SENSITIVE_COLUMNS = frozenset({"uid", "email", "phone", "password", "token", "secret"})

# Real wall-clock query execution timeout (enforced via sqlite3 progress_handler)
_QUERY_TIMEOUT_SECONDS = 5.0
_PROGRESS_CHECK_INTERVAL = 1000

# SQLite authorizer actions permitted for read-only analytical queries
_ALLOWED_AUTH_ACTIONS = frozenset(
    a
    for a in (
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        getattr(sqlite3, "SQLITE_RECURSIVE", None),
    )
    if a is not None
)

# Default DB path — resolved lazily to avoid import-time config dependency
_DB_PATH = None


def _get_db_path():
    """Lazily resolve the DB path from config."""
    global _DB_PATH
    if _DB_PATH is None:
        try:
            from config import DB_PATH

            _DB_PATH = str(DB_PATH)
        except Exception:
            _DB_PATH = "reliefweb.db"
    return _DB_PATH


def _make_authorizer(masked_columns: set[str]):
    """Build a SQLite authorizer callback that enforces read-only access and
    masks sensitive columns at the engine level (even when aliased)."""

    def _authorize(action, arg1, arg2, db_name, trigger_name):
        if action not in _ALLOWED_AUTH_ACTIONS:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_READ:
            col = (arg2 or "").lower()
            if col in _SENSITIVE_COLUMNS:
                masked_columns.add(col)
                return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    return _authorize


@tool
def sql_query(query: str) -> str:
    """Run a read-only SQL query on the Sightline reports database.

    Useful for quantitative questions about the report database:
    - "How many reports per country?"
    - "What's the date range of Chad reports?"
    - "Which sources have the most reports?"

    Args:
        query: A SELECT or WITH SQL query. Only read-only queries are allowed.
               INSERT/UPDATE/DELETE/DROP/ALTER/CREATE will be rejected.

    Returns query results as a formatted table (first 50 rows max).
    """
    # Validate: only SELECT or WITH allowed
    if not _SELECT_ONLY_PATTERN.match(query):
        return "Error: Only SELECT or WITH queries are allowed. Read-only access only."

    # Early fast-fail check for forbidden keywords (SQLite authorizer also enforces)
    forbidden_match = _FORBIDDEN_KEYWORDS.search(query)
    if forbidden_match:
        return (
            f"Error: Forbidden keyword '{forbidden_match.group()}' detected. Only read-only SELECT queries are allowed."
        )

    db_path = _get_db_path()

    if not Path(db_path).exists():
        return f"Error: Database file not found: {db_path}"

    conn = None
    timed_out = False
    try:
        # Open in read-only mode (uri=True + mode=ro)
        conn = sqlite3.connect(
            f"file:{db_path}?mode=ro",
            uri=True,
            timeout=5,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")

        # Install engine-level read-only & PII authorizer AFTER busy_timeout PRAGMA
        masked_columns: set[str] = set()
        conn.set_authorizer(_make_authorizer(masked_columns))

        # Install real wall-clock query execution timeout via progress handler
        start = time.monotonic()
        deadline = start + _QUERY_TIMEOUT_SECONDS

        def _progress() -> int:
            nonlocal timed_out
            if time.monotonic() > deadline:
                timed_out = True
                return 1
            return 0

        conn.set_progress_handler(_progress, _PROGRESS_CHECK_INTERVAL)

        cursor = conn.execute(query)
        rows = cursor.fetchmany(50)
        columns = [desc[0] for desc in cursor.description] if cursor.description else []
        elapsed = time.monotonic() - start

        # Redact sensitive columns (defense-in-depth alongside authorizer SQLITE_IGNORE)
        redacted_indices = set()
        for i, col in enumerate(columns):
            if col.lower() in _SENSITIVE_COLUMNS:
                redacted_indices.add(i)

        if not rows:
            return "Query returned 0 rows."

        header = " | ".join(columns)
        separator = "-+-".join("-" * len(c) for c in columns)
        lines = [header, separator]
        for row in rows[:50]:
            cells = []
            for i, c in enumerate(columns):
                val = row[i]
                if i in redacted_indices or (val is None and masked_columns):
                    cells.append("[REDACTED]")
                else:
                    cells.append(str(val))
            lines.append(" | ".join(cells))

        result = "\n".join(lines)
        result += f"\n\n({len(rows)} row(s) shown, {elapsed:.2f}s)"
        if len(rows) == 50:
            result += " — result may be truncated to 50 rows"
        return result

    except sqlite3.OperationalError as e:
        if timed_out or "interrupted" in str(e).lower():
            return f"Error: Query timed out after {_QUERY_TIMEOUT_SECONDS:.1f}s."
        return f"SQL Error: {e}"
    except sqlite3.DatabaseError as e:
        return f"Database Error: {e}"
    except Exception as e:
        return f"Error: {e}"
    finally:
        if conn is not None:
            conn.close()


SQL_TOOLS = [sql_query]

"""
sql_tools.py — Read-only SQL query tool for the Sightline agent.

Provides a single @tool function that lets the agent run read-only SQL queries
against the reliefweb.db SQLite database with engine-level enforcement:
  - SQLite `set_authorizer` restricts operations to SELECT/READ/FUNCTION and
    masks sensitive columns at the engine level (defeating column-alias bypass).
  - SQLite `set_progress_handler` enforces a real wall-clock execution timeout
    (default 5.0s) so Cartesian joins or recursive CTE bombs are interrupted.

SCOPE: queries see only the curated views from `sightline_read.views`
(v_reports_dashboard, v_corpus_monthly, v_chunk_coverage, v_publisher_stats,
v_report_countries), never raw tables. Each call opens a private in-memory
database, attaches the corpus read-only under a random per-call schema name,
defines the curated views as TEMP views over that schema, and shadows every
corpus table name with an empty decoy in `main`. Unqualified table names
therefore resolve to the decoys, which the authorizer denies, and the attached
schema is only reachable through the view definitions.

SECURITY: This tool only queries the reports database (reliefweb.db).
The chats database is NOT accessible to prevent user data leakage.
"""

import logging
import re
import secrets
import sqlite3
import time
from pathlib import Path

from langchain.tools import tool

from sightline_read import views as _views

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


# Table-valued JSON functions used by v_report_countries (harmless on their own).
_ALLOWED_TABLE_FUNCTIONS = frozenset({"json_each", "json_tree"})


def curated_views() -> tuple[str, ...]:
    """The only relations the agent may name in a query."""
    return _views.view_names()


def _make_authorizer(masked_columns: set[str], corpus_alias: str | None = None):
    """Build a SQLite authorizer callback that enforces read-only access and
    masks sensitive columns at the engine level (even when aliased).

    With ``corpus_alias`` set, reads are also scoped: a read must target a
    curated TEMP view, the attached corpus schema (reachable only through the
    view definitions, since its name is random per call), or a JSON table
    function. Everything else, including the decoy tables in ``main`` and any
    ``sqlite_*`` catalogue, is denied.
    """
    allowed_views = frozenset(curated_views())

    def _authorize(action, arg1, arg2, db_name, trigger_name):
        if action not in _ALLOWED_AUTH_ACTIONS:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_READ:
            if corpus_alias is not None:
                table = (arg1 or "").lower()
                if table.startswith("sqlite_"):
                    return sqlite3.SQLITE_DENY
                in_scope = (
                    # db_name is None for the row-count read SQLite emits
                    # when an outer query counts a CTE built on a view.
                    (db_name in ("temp", None) and table in allowed_views)
                    or db_name == corpus_alias
                    or table in _ALLOWED_TABLE_FUNCTIONS
                )
                if not in_scope:
                    return sqlite3.SQLITE_DENY
            col = (arg2 or "").lower()
            if col in _SENSITIVE_COLUMNS:
                masked_columns.add(col)
                return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    return _authorize


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _open_scoped_connection(db_path: str) -> tuple[sqlite3.Connection, str]:
    """Private in-memory DB with the corpus attached read-only behind curated
    TEMP views and decoy tables. Returns (connection, corpus_alias)."""
    conn = sqlite3.connect("file::memory:", uri=True, timeout=5)
    try:
        alias = f"corpus_{secrets.token_hex(8)}"
        conn.execute(f"ATTACH DATABASE ? AS {alias}", (f"file:{db_path}?mode=ro",))
        conn.execute("PRAGMA busy_timeout=5000")
        tables = [
            r[0]
            for r in conn.execute(f"SELECT name FROM {alias}.sqlite_master WHERE type = 'table'").fetchall()
            if not r[0].lower().startswith("sqlite_")
        ]
        for name in tables:
            # Same column names as the real table, so a query naming raw columns
            # fails on the scope check (a clear message) not "no such column".
            cols = [r[1] for r in conn.execute(f"PRAGMA {alias}.table_info({_quote_ident(name)})").fetchall()]
            col_sql = ", ".join(_quote_ident(c) for c in cols) or "_decoy"
            conn.execute(f"CREATE TABLE main.{_quote_ident(name)} ({col_sql})")
        conn.executescript(_views.view_sql(f"{alias}.", temp=True))
        return conn, alias
    except Exception:
        conn.close()
        raise


def _scope_error() -> str:
    return (
        "Error: Only the curated views can be queried: "
        + ", ".join(curated_views())
        + ". Raw tables (reports, chunks, ...) and the schema catalogue are not available."
    )


@tool
def sql_query(query: str) -> str:
    """Run a read-only SQL query over curated views of the Sightline report corpus.

    Only these views exist (raw tables are not reachable):
    - v_reports_dashboard(report_id, title, published_at, publisher, url, format_type,
      language, has_content, has_pdf, total_chunks, ingested_at, missing_url,
      missing_date, missing_publisher)
    - v_report_countries(report_id, country, published_at, publisher), one row per country
    - v_corpus_monthly(month, publisher, reports)
    - v_chunk_coverage(report_id, title, publisher, chunks, characters)
    - v_publisher_stats(publisher, reports, first_report, latest_report, with_content)

    Useful for quantitative questions about the report database:
    - "How many reports per country?" (v_report_countries)
    - "What's the date range of Chad reports?" (v_report_countries)
    - "Which sources have the most reports?" (v_publisher_stats)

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
        # Corpus attached read-only (mode=ro) behind curated TEMP views
        conn, corpus_alias = _open_scoped_connection(db_path)
        conn.row_factory = sqlite3.Row

        # Install engine-level read-only, view-scope & PII authorizer AFTER setup
        masked_columns: set[str] = set()
        conn.set_authorizer(_make_authorizer(masked_columns, corpus_alias))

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
        msg = str(e).lower()
        if timed_out or "interrupted" in msg:
            return f"Error: Query timed out after {_QUERY_TIMEOUT_SECONDS:.1f}s."
        if "prohibited" in msg or "not authorized" in msg:
            return _scope_error()
        return f"SQL Error: {e}"
    except sqlite3.DatabaseError as e:
        msg = str(e).lower()
        if "prohibited" in msg or "not authorized" in msg:
            return _scope_error()
        return f"Database Error: {e}"
    except Exception as e:
        return f"Error: {e}"
    finally:
        if conn is not None:
            conn.close()


SQL_TOOLS = [sql_query]

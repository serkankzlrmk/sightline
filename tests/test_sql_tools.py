"""
Test: SQL tool security — read-only enforcement, curated-view scope, PII
redaction, no chats.db access.

These tests verify the sql_query tool's security boundaries:
1. Only SELECT/WITH queries are allowed
2. Forbidden keywords (INSERT, DROP, etc.) are rejected
3. Only the curated views (sightline_read.views) are reachable; raw tables,
   the schema catalogue and PRAGMA table functions are denied
4. PII columns (uid, email, token) are masked by the engine-level authorizer
5. The database parameter is removed (no chats.db access)
6. Results are capped at 50 rows
"""

import json
import sqlite3
from pathlib import Path

import pytest

# ── Helper: create a temp corpus with the production reports/chunks schema ───


def _create_test_db(path: Path, with_pii_table: bool = False):
    """Create a temporary corpus DB with 60 reports, chunks and (optionally) a
    PII table that must never be reachable through the tool."""
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE reports (
            report_id INTEGER PRIMARY KEY, title TEXT NOT NULL, date TEXT, source TEXT,
            url TEXT, countries TEXT, themes TEXT, format_type TEXT, language TEXT,
            has_pdf INTEGER DEFAULT 0, has_content INTEGER DEFAULT 0, pdf_pages INTEGER DEFAULT 0,
            total_chunks INTEGER DEFAULT 0, ingested_at TEXT NOT NULL
        );
        CREATE TABLE chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, report_id INTEGER NOT NULL,
            chunk_index INTEGER NOT NULL, source_type TEXT NOT NULL, content TEXT NOT NULL,
            char_count INTEGER
        );
        """
    )
    for i in range(60):
        country = "Sudan" if i % 3 == 0 else "Ukraine"
        conn.execute(
            "INSERT INTO reports (report_id, title, date, source, url, countries, has_content, "
            "total_chunks, ingested_at) VALUES (?, ?, ?, ?, ?, ?, 1, 1, '2024-02-01')",
            (i + 1, f"Report {i}", f"2024-01-{i % 28 + 1:02d}", "UNHCR", f"https://x/{i}", json.dumps([country])),
        )
        conn.execute(
            "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) "
            "VALUES (?, 0, 'html', 'raw chunk text', 14)",
            (i + 1,),
        )
    if with_pii_table:
        conn.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY, uid TEXT, email TEXT, name TEXT, token TEXT);
            INSERT INTO users (uid, email, name, token)
            VALUES ('secret-uid-123', 'user@test.com', 'John Doe', 'secret-token-abc');
            """
        )
    conn.commit()
    conn.close()


@pytest.fixture
def corpus_db(tmp_path, monkeypatch):
    import reliefweb_api.sql_tools as mod

    db_path = tmp_path / "test_reports.db"
    _create_test_db(db_path, with_pii_table=True)
    monkeypatch.setattr(mod, "_DB_PATH", str(db_path))
    return db_path


# ── Test: SELECT-only enforcement ─────────────────────────────────────────────


class TestSQLReadOnly:
    """Verify that only SELECT and WITH queries are allowed."""

    @pytest.fixture(autouse=True)
    def _setup_db(self, corpus_db):
        self.db_path = corpus_db

    def test_select_allowed(self):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "SELECT COUNT(*) FROM v_reports_dashboard"})
        assert "Error" not in result
        assert "60" in result

    def test_with_allowed(self):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke(
            {
                "query": "WITH counts AS (SELECT country, COUNT(*) AS cnt FROM v_report_countries GROUP BY country) "
                "SELECT * FROM counts"
            }
        )
        assert "Error" not in result
        assert "Sudan | 20" in result
        assert "Ukraine | 40" in result

    def test_insert_rejected(self):
        """INSERT starts with a forbidden keyword — rejected by both checks."""
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "INSERT INTO reports (title) VALUES ('hacked')"})
        assert "Error" in result

    def test_update_rejected(self):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "UPDATE reports SET title='hacked' WHERE id=1"})
        assert "Error" in result

    def test_delete_rejected(self):
        """DELETE doesn't start with SELECT/WITH, so it's caught by the first check."""
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "DELETE FROM reports WHERE id=1"})
        assert "Error" in result
        assert "Only SELECT" in result or "read-only" in result.lower()

    def test_drop_rejected(self):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "DROP TABLE reports"})
        assert "Error" in result
        assert "Only SELECT" in result or "read-only" in result.lower()

    def test_alter_rejected(self):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "ALTER TABLE reports ADD COLUMN hacked TEXT"})
        assert "Error" in result
        assert "Only SELECT" in result or "read-only" in result.lower()

    def test_create_rejected(self):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "CREATE TABLE hacked (id INTEGER)"})
        assert "Error" in result
        assert "Only SELECT" in result or "read-only" in result.lower()

    def test_attach_rejected(self):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "ATTACH DATABASE '/tmp/hacked.db' AS hacked"})
        assert "Error" in result
        assert "Only SELECT" in result or "read-only" in result.lower()

    def test_pragma_rejected(self):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "PRAGMA table_info(reports)"})
        assert "Error" in result
        assert "Only SELECT" in result or "read-only" in result.lower()

    def test_select_with_forbidden_keyword_inside(self):
        """SELECT query containing DROP inside a string should be caught."""
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "SELECT * FROM reports WHERE title = 'DROP TABLE'"})
        assert "Forbidden keyword" in result

    def test_sql_injection_union_rejected_if_not_select(self):
        """A DROP disguised inside a SELECT should still be caught."""
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "SELECT * FROM reports; DROP TABLE reports"})
        assert "Forbidden keyword" in result or "Error" in result


# ── Test: curated-view scope ─────────────────────────────────────────────────


class TestSQLViewScope:
    """Only curated views are reachable; raw tables and catalogues are denied."""

    @pytest.fixture(autouse=True)
    def _setup_db(self, corpus_db):
        self.db_path = corpus_db

    @pytest.mark.parametrize(
        "query",
        [
            "SELECT * FROM reports",
            "SELECT COUNT(*) FROM chunks",
            "SELECT content FROM chunks",
            "SELECT * FROM main.reports",
            "SELECT * FROM users",
            "SELECT name, sql FROM sqlite_master",
            "SELECT sql FROM sqlite_temp_master",
            "SELECT * FROM sqlite_sequence",
            "SELECT * FROM pragma_database_list",
            "SELECT * FROM pragma_table_info('reports')",
            # A CTE that shadows a curated view name must not reach raw tables.
            "WITH v_reports_dashboard AS (SELECT * FROM chunks) SELECT * FROM v_reports_dashboard",
            "SELECT * FROM v_reports_dashboard WHERE report_id IN (SELECT report_id FROM chunks)",
        ],
    )
    def test_raw_and_catalogue_access_denied(self, query):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": query})
        assert result.startswith("Error: Only the curated views"), result
        assert "raw chunk text" not in result
        assert "user@test.com" not in result

    @pytest.mark.parametrize(
        "view",
        ["v_reports_dashboard", "v_corpus_monthly", "v_chunk_coverage", "v_publisher_stats", "v_report_countries"],
    )
    def test_each_curated_view_is_queryable(self, view):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": f"SELECT * FROM {view} LIMIT 3"})
        assert not result.startswith("Error"), result
        assert "row(s) shown" in result

    def test_count_over_cte_built_on_view(self):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke(
            {"query": "WITH t AS (SELECT publisher FROM v_publisher_stats) SELECT COUNT(*) FROM t"}
        )
        assert not result.startswith("Error"), result

    def test_corpus_file_is_not_modified(self):
        """The corpus is attached read-only; no views or decoys leak into it."""
        from reliefweb_api.sql_tools import sql_query

        sql_query.invoke({"query": "SELECT COUNT(*) FROM v_reports_dashboard"})
        conn = sqlite3.connect(str(self.db_path))
        try:
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        finally:
            conn.close()
        assert not any(n.startswith("v_") for n in names)


# ── Test: PII redaction (engine-level authorizer) ────────────────────────────


class TestSQLPIIRedaction:
    """The authorizer masks PII columns even where a table is reachable, as
    defense-in-depth behind the view scope (a future view must not leak PII)."""

    @pytest.fixture
    def conn(self, tmp_path):
        from reliefweb_api.sql_tools import _make_authorizer

        db_path = tmp_path / "pii.db"
        _create_test_db(db_path, with_pii_table=True)
        conn = sqlite3.connect(str(db_path))
        self.masked: set[str] = set()
        conn.set_authorizer(_make_authorizer(self.masked))
        yield conn
        conn.close()

    @pytest.mark.parametrize(
        "query,secret",
        [
            ("SELECT uid, name FROM users", "secret-uid-123"),
            ("SELECT email, name FROM users", "user@test.com"),
            ("SELECT token, name FROM users", "secret-token-abc"),
            ("SELECT email AS contact_info, token AS x, name FROM users", "user@test.com"),
            ("SELECT * FROM users", "secret-uid-123"),
        ],
    )
    def test_pii_masked(self, conn, query, secret):
        rows = conn.execute(query).fetchall()
        assert secret not in repr(rows)
        assert "John Doe" in repr(rows)
        assert self.masked

    def test_pii_table_unreachable_through_tool(self, corpus_db):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "SELECT email AS contact_info, name FROM users"})
        assert "user@test.com" not in result
        assert "John Doe" not in result
        assert result.startswith("Error: Only the curated views")


# ── Test: Result limiting ────────────────────────────────────────────────────


class TestSQLResultLimiting:
    """Verify that results are capped at 50 rows."""

    @pytest.fixture(autouse=True)
    def _setup_db(self, corpus_db):
        self.db_path = corpus_db

    def test_results_capped_at_50(self):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "SELECT * FROM v_reports_dashboard"})
        assert "50 row" in result
        assert "truncated" in result

    def test_small_result_not_truncated(self):
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "SELECT * FROM v_report_countries WHERE country='Ukraine' LIMIT 5"})
        assert "truncated" not in result


# ── Test: No database parameter ──────────────────────────────────────────────


class TestSQLNoDatabaseParam:
    """Verify that the database parameter has been removed (no chats.db access)."""

    def test_tool_has_no_database_param(self):
        """The sql_query tool should NOT accept a database parameter."""
        from reliefweb_api.sql_tools import sql_query

        schema = sql_query.args_schema
        fields = schema.model_fields
        assert "query" in fields, "sql_query should have a 'query' parameter"
        assert "database" not in fields, "sql_query should NOT have a 'database' parameter"

    def test_no_chats_db_access(self, corpus_db):
        """Even if someone tries to query chats tables, they won't find them in reliefweb.db."""
        from reliefweb_api.sql_tools import sql_query

        result = sql_query.invoke({"query": "SELECT * FROM chats"})
        assert "Error" in result or "no such table" in result.lower()


class TestSQLAuthorizerAndTimeout:
    """Verify engine-level SQLite authorizer (alias bypass) and real progress_handler timeout."""

    def test_progress_handler_enforces_real_query_timeout(self, tmp_path, monkeypatch):
        import reliefweb_api.sql_tools as mod

        db_path = tmp_path / "timeout_test.db"
        _create_test_db(db_path)
        monkeypatch.setattr(mod, "_DB_PATH", str(db_path))
        monkeypatch.setattr(mod, "_QUERY_TIMEOUT_SECONDS", 0.05)

        bomb = (
            "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 50000000) "
            "SELECT SUM(x) FROM cnt"
        )
        result = mod.sql_query.invoke({"query": bomb})
        assert "timed out" in result.lower()

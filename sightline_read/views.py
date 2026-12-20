"""
sightline_read.views — curated, read-only views over the evidence corpus.

Roadmap Phase 1/2: consumers (admin panels, the MCP surface, future SQL-scoped
agents) should query **named views**, never raw tables. That keeps the schema an
implementation detail and makes it impossible to expose a column by accident.

`ensure_views(conn)` is idempotent and runs on an operator/write connection (the
MCP container mounts the corpus read-only, so views are created by the web
container or the prepare script).

Views:
    v_reports_dashboard   report metadata + derived flags, one row per report
    v_corpus_monthly      monthly volume by publisher (coverage/timeline checks)
    v_chunk_coverage      per-report chunk counts and character volume
    v_publisher_stats     publisher volume and recency (source-quality review)
    v_report_countries    one row per (report, country) from the JSON countries list
"""

from __future__ import annotations

import logging
import sqlite3

logger = logging.getLogger(__name__)

# View bodies use "{src}" in front of every base-table name. The persistent
# views (ensure_views) render it empty; the agent SQL tool renders it as a
# per-call schema alias so the same definitions run over an attached,
# read-only corpus (see reliefweb_api/sql_tools.py).
_VIEW_BODIES: dict[str, str] = {
    "v_reports_dashboard": """
SELECT
    r.report_id,
    r.title,
    r.date                                   AS published_at,
    r.source                                 AS publisher,
    r.url,
    r.format_type,
    r.language,
    r.has_content,
    r.has_pdf,
    r.total_chunks,
    r.ingested_at,
    CASE WHEN r.url IS NULL OR r.url = '' THEN 1 ELSE 0 END      AS missing_url,
    CASE WHEN r.date IS NULL OR r.date = '' THEN 1 ELSE 0 END    AS missing_date,
    CASE WHEN r.source IS NULL OR r.source = '' THEN 1 ELSE 0 END AS missing_publisher
FROM {src}reports r""",
    "v_corpus_monthly": """
SELECT
    substr(r.date, 1, 7) AS month,
    r.source             AS publisher,
    COUNT(*)             AS reports
FROM {src}reports r
WHERE r.date IS NOT NULL AND r.date <> ''
GROUP BY month, publisher""",
    "v_chunk_coverage": """
SELECT
    r.report_id,
    r.title,
    r.source                        AS publisher,
    COALESCE(c.n_chunks, 0)         AS chunks,
    COALESCE(c.chars, 0)            AS characters
FROM {src}reports r
LEFT JOIN (
    SELECT report_id, COUNT(*) AS n_chunks, SUM(COALESCE(char_count, 0)) AS chars
    FROM {src}chunks
    GROUP BY report_id
) c ON c.report_id = r.report_id""",
    "v_publisher_stats": """
SELECT
    r.source            AS publisher,
    COUNT(*)            AS reports,
    MIN(r.date)         AS first_report,
    MAX(r.date)         AS latest_report,
    SUM(CASE WHEN r.has_content = 1 THEN 1 ELSE 0 END) AS with_content
FROM {src}reports r
WHERE r.source IS NOT NULL AND r.source <> ''
GROUP BY publisher""",
    # One row per (report, country): `reports.countries` is a JSON array, so
    # "reports per country" questions need this instead of the raw column.
    "v_report_countries": """
SELECT
    r.report_id,
    j.value             AS country,
    r.date              AS published_at,
    r.source            AS publisher
FROM {src}reports r, json_each(r.countries) j
WHERE json_valid(r.countries)""",
}


def view_sql(src: str = "", *, temp: bool = False) -> str:
    """CREATE VIEW statements for every curated view.

    ``src`` is prefixed to base-table names (e.g. ``"corpus_ab12."``).
    ``temp=True`` emits TEMP views, which may read an attached database.
    """
    kind = "TEMP VIEW" if temp else "VIEW"
    return "\n".join(
        f"CREATE {kind} IF NOT EXISTS {name} AS{body.format(src=src)};\n" for name, body in _VIEW_BODIES.items()
    )


_VIEWS_SQL = view_sql()


def ensure_views(conn: sqlite3.Connection) -> list[str]:
    """Create the curated views if missing. Returns the view names."""
    conn.executescript(_VIEWS_SQL)
    conn.commit()
    return list_views(conn)


def list_views(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'view' AND name LIKE 'v_%' ORDER BY name"
    ).fetchall()
    return [r[0] if not hasattr(r, "keys") else r["name"] for r in rows]


def view_names() -> tuple[str, ...]:
    """The curated views the read layer expects to exist."""
    return tuple(_VIEW_BODIES)


def default_indexes(conn: sqlite3.Connection) -> list[str]:
    """Add the indexes justified by real query patterns; idempotent.

    `reports(date, source)` serves the publisher + date-range report listing used
    by the MCP catalogue and the admin views; the single-column indexes stay for
    the date-only and source-only paths.
    """
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_reports_date_source ON reports(date DESC, source);
        """
    )
    conn.commit()
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'idx_%' ORDER BY name"
    ).fetchall()
    return [r[0] if not hasattr(r, "keys") else r["name"] for r in rows]


def missing_objects(conn: sqlite3.Connection) -> dict:
    """What the prepare script still needs to create (used by quality/CI)."""
    existing_views = set(list_views(conn))
    existing_indexes = {
        (r[0] if not hasattr(r, "keys") else r["name"])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
    }
    return {
        "missing_views": [v for v in view_names() if v not in existing_views],
        "missing_indexes": [i for i in ("idx_reports_date_source",) if i not in existing_indexes],
    }


def prepare(conn: sqlite3.Connection) -> dict:
    """Create views + indexes in one call (operator path)."""
    views = ensure_views(conn)
    indexes = default_indexes(conn)
    return {"views": views, "indexes": indexes, **missing_objects(conn)}

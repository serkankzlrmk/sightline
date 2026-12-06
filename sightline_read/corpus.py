"""
sightline_read.corpus — deterministic evidence search over the report corpus.

The corpus DB (`reliefweb.db`) stores `reports` (metadata) and `chunks`
(passages). Retrieval inside the SITREP pipeline uses Chroma embeddings, which
costs model time; the MCP surface needs something cheap, deterministic and
citable, so this module adds an **SQLite FTS5** index over `chunks.content`.

Operational modes:
* FTS present  -> ranked BM25 search with filters pushed into SQL.
* FTS missing  -> exact LIKE fallback (slower, still correct) and a clear
  `index_status` so operators know the index needs building
  (`scripts/build_fts_index.py`).

Read-only by design: the search path never writes. Index creation/rebuild is an
explicit function (`ensure_fts` / `rebuild`) that operators and the ingest
pipeline call — the MCP container mounts the corpus DB read-only.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass

from sightline_read.response import citation

logger = logging.getLogger(__name__)

DEFAULT_MAX_CHARS = 24_000


_DB_OVERRIDE: str | None = None


def configure(path: str) -> None:
    """Bind the read layer to a specific corpus DB (called by the MCP app)."""
    global _DB_OVERRIDE
    _DB_OVERRIDE = str(path) if path else None


def db_path() -> str:
    # Env-only on purpose: the MCP service must not import the product config
    # (its production guards abort the process).
    return _DB_OVERRIDE or os.getenv("MCP_CORPUS_DB_PATH") or os.getenv("DB_PATH", "reliefweb.db")


def connect(readonly: bool = True) -> sqlite3.Connection:
    path = db_path()
    if readonly:
        uri = f"file:{path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10)
    else:
        conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


# ── FTS5 management ────────────────────────────────────────────────────────


def ensure_fts(conn: sqlite3.Connection) -> bool:
    """Create the FTS5 index + sync triggers when missing (write connection)."""
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chunks_fts'").fetchone()
    conn.executescript(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
        USING fts5(content, report_id UNINDEXED, chunk_index UNINDEXED, tokenize = 'porter');
        """
    )
    if not exists:
        conn.executescript(
            """
            CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
                INSERT INTO chunks_fts(rowid, content, report_id, chunk_index)
                VALUES (new.id, new.content, new.report_id, new.chunk_index);
            END;
            CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
                DELETE FROM chunks_fts WHERE rowid = old.id;
            END;
            CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
                DELETE FROM chunks_fts WHERE rowid = old.id;
                INSERT INTO chunks_fts(rowid, content, report_id, chunk_index)
                VALUES (new.id, new.content, new.report_id, new.chunk_index);
            END;
            """
        )
    return True


def rebuild(conn: sqlite3.Connection) -> dict:
    """Populate the FTS index from `chunks` (idempotent, safe to re-run)."""
    conn.row_factory = sqlite3.Row
    ensure_fts(conn)
    total = conn.execute("SELECT COUNT(*) AS c FROM chunks").fetchone()["c"]
    indexed = conn.execute("SELECT COUNT(*) AS c FROM chunks_fts").fetchone()["c"]
    if indexed != total:
        conn.executescript(
            """
            DELETE FROM chunks_fts;
            INSERT INTO chunks_fts(rowid, content, report_id, chunk_index)
            SELECT id, content, report_id, chunk_index FROM chunks;
            """
        )
        conn.commit()
        indexed = conn.execute("SELECT COUNT(*) AS c FROM chunks_fts").fetchone()["c"]
    return {"chunks": total, "indexed": indexed}


def index_status(conn: sqlite3.Connection) -> dict:
    conn.row_factory = sqlite3.Row
    try:
        chunks = conn.execute("SELECT COUNT(*) AS c FROM chunks").fetchone()["c"]
    except sqlite3.OperationalError:
        return {"available": False, "chunks": 0, "indexed": 0}
    try:
        indexed = conn.execute("SELECT COUNT(*) AS c FROM chunks_fts").fetchone()["c"]
        return {"available": True, "chunks": chunks, "indexed": indexed}
    except sqlite3.OperationalError:
        return {"available": False, "chunks": chunks, "indexed": 0}


# ── Search ─────────────────────────────────────────────────────────────────


@dataclass
class SearchFilters:
    countries: list[str] | None = None
    sources: list[str] | None = None
    date_from: str = ""
    date_to: str = ""


def _country_like_pattern(country: str) -> str:
    """LIKE pattern matching ONE JSON array element exactly (not a substring).

    ``reports.countries`` is a JSON array in TEXT. A plain ``LIKE '%Sudan%'``
    also matches ``"South Sudan"``; matching the quoted JSON token instead keeps
    the filter to a real country record. LIKE wildcard characters in the country
    name are escaped (the caller passes ESCAPE '\').
    """
    token = json.dumps(country, ensure_ascii=False)
    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _country_clause(countries: list[str]) -> tuple[str, list]:
    """Exact country record match on the JSON array (OR across requested countries)."""
    if not countries:
        return "", []
    clauses, params = [], []
    for country in countries:
        clauses.append("r.countries LIKE ? ESCAPE '\\'")
        params.append(_country_like_pattern(country))
    return " AND (" + " OR ".join(clauses) + ")", params


def search(
    query: str,
    *,
    filters: SearchFilters | None = None,
    limit: int = 5,
    offset: int = 0,
    max_snippet: int = 400,
) -> dict:
    """Return cited passages for a query.

    Returns {"items": [...], "total_estimate": n, "mode": "fts"|"like",
             "index": {...}}. Never raises for a missing/empty corpus.
    """
    query = (query or "").strip()
    filters = filters or SearchFilters()
    limit = max(1, min(int(limit or 5), 10))
    if not query:
        return {"items": [], "total_estimate": 0, "mode": "none", "index": {}}

    try:
        conn = connect(readonly=True)
    except sqlite3.OperationalError as exc:
        logger.warning("corpus unavailable: %s", exc)
        return {"items": [], "total_estimate": 0, "mode": "unavailable", "index": {}}

    try:
        status = index_status(conn)
        filters_sql, filter_params = _country_clause(filters.countries or [])
        if filters.date_from:
            filters_sql += " AND r.date >= ?"
            filter_params.append(filters.date_from[:10])
        if filters.date_to:
            filters_sql += " AND r.date <= ?"
            filter_params.append(filters.date_to[:10])
        if filters.sources:
            placeholders = ",".join("?" for _ in filters.sources)
            filters_sql += f" AND r.source IN ({placeholders})"
            filter_params.extend(filters.sources)

        mode = "fts"
        # Neutralise FTS5 MATCH syntax: user text must never reach the index as
        # query operators — bare quotes, NOT/NEAR/column filters raise
        # "fts5: syntax error", which used to silently drop the query to the
        # LIKE fallback (a full-table scan) and let the caller's text act as
        # query syntax. Every token is quoted as an FTS5 phrase, so operators
        # become inert text. Multi-word semantics are preserved: plain tokens
        # keep the implicit AND of a bare MATCH query, and an explicit OR
        # between tokens stays an OR branch (SITREP bundle section search
        # relies on OR queries so one unmatched word cannot empty a section).
        clauses: list[list[str]] = [[]]
        for tok in query.split():
            if tok.upper() == "OR" and clauses[-1]:
                clauses.append([])  # start a new OR branch
            elif tok and any(c.isalnum() for c in tok):  # punctuation-only -> empty phrase
                clauses[-1].append(tok)
        branches = [" AND ".join('"' + t.replace('"', '""') + '"' for t in toks) for toks in clauses if toks]
        fts_query = " OR ".join(f"({b})" for b in branches) or '""'
        try:
            rows = conn.execute(
                f"""
                SELECT c.id AS chunk_id, c.report_id, c.chunk_index, c.content,
                       r.title, r.date, r.source, r.url, r.countries, r.themes, r.ingested_at,
                       bm25(chunks_fts) AS rank
                FROM chunks_fts
                JOIN chunks c ON c.id = chunks_fts.rowid
                JOIN reports r ON r.report_id = c.report_id
                WHERE chunks_fts MATCH ? {filters_sql}
                ORDER BY rank
                LIMIT ? OFFSET ?
                """,
                [fts_query, *filter_params, limit, offset],
            ).fetchall()
        except sqlite3.OperationalError:
            mode = "like"
            rows = conn.execute(
                f"""
                SELECT c.id AS chunk_id, c.report_id, c.chunk_index, c.content,
                       r.title, r.date, r.source, r.url, r.countries, r.themes, r.ingested_at,
                       0 AS rank
                FROM chunks c
                JOIN reports r ON r.report_id = c.report_id
                WHERE c.content LIKE ? {filters_sql}
                ORDER BY r.date DESC
                LIMIT ? OFFSET ?
                """,
                [f"%{query}%", *filter_params, limit, offset],
            ).fetchall()

        items = []
        for row in rows:
            cite = citation(
                source_name=row["source"] or "",
                url=row["url"],
                published_at=row["date"],
                retrieved_at=row["ingested_at"],
                text=row["content"],
                max_snippet=max_snippet,
            )
            items.append(
                {
                    **cite,
                    "title": (row["title"] or "")[:300],
                    "report_id": row["report_id"],
                    "chunk_index": row["chunk_index"],
                    "countries": _json_list(row["countries"]),
                    "themes": _json_list(row["themes"]),
                }
            )
        return {"items": items, "total_estimate": len(items), "mode": mode, "index": status}
    finally:
        conn.close()


def _json_list(raw) -> list:
    if not raw:
        return []
    try:
        value = json.loads(raw)
        return value if isinstance(value, list) else [value]
    except (ValueError, TypeError):
        return []

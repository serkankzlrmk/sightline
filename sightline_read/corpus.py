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
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from functools import lru_cache

from sightline_read.response import citation

logger = logging.getLogger(__name__)

DEFAULT_MAX_CHARS = 24_000

# Ingest prefix of every chunk: "[REPORT: <title> | SOURCE: ... | DATE: ... ]\n".
CHUNK_HEADER_RE = re.compile(r"\A\[REPORT: [^\n]*\]\n")


def strip_chunk_header(text: str | None) -> str:
    """Return a chunk's body without its ingest header.

    The header (reliefweb_api.db_manager.build_chunk_with_header) repeats the
    title, source and date that search results already return as separate
    fields, so snippets and figure checks use the body only. The FTS index keeps
    the raw content, so the title stays searchable.
    """
    return CHUNK_HEADER_RE.sub("", str(text or ""), count=1)


# Function words that carry no evidence. A natural-language question ("what is the
# latest situation for displaced people in El Fasher?") would otherwise require
# every one of them to appear in the same 800-character chunk. Domain words
# ("displaced", "cholera", "funding") are never in this list.
_STOPWORDS = frozenset(
    """
    a about above after again against all also am an and any are as at be because been before being
    below between both but by can could did do does doing down during each few for from further
    had has have having he her here hers him his how i if in into is it its itself just latest
    me more most my no nor not now of off on once only or other our ours out over own please
    recent same she should so some such than that the their theirs them then there these they
    this those through to too under until up very was we were what when where which while who
    whom why will with would you your current currently situation update updates tell show give
    find
    """.split()
)


# Public name for the same list, used by sightline_read.claim_context.
STOPWORDS = _STOPWORDS


def _norm_token(tok: str) -> str:
    return "".join(ch for ch in tok.lower() if ch.isalnum())


def _phrase(tok: str) -> str:
    return '"' + tok.replace('"', '""') + '"'


_DB_OVERRIDE: str | None = None


def configure(path: str) -> None:
    """Bind the read layer to a specific corpus DB (called by the MCP app)."""
    global _DB_OVERRIDE
    _DB_OVERRIDE = str(path) if path else None
    reset_index_status_cache()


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
            """
        )
    ensure_fts_update_trigger(conn)
    return True


# Column-scoped update trigger: only edits to the indexed columns re-index a chunk.
# Page-only updates (page_start / page_end backfill) must not rewrite FTS rows.
_FTS_UPDATE_TRIGGER_SQL = """
CREATE TRIGGER chunks_au AFTER UPDATE OF content, report_id, chunk_index ON chunks BEGIN
    DELETE FROM chunks_fts WHERE rowid = old.id;
    INSERT INTO chunks_fts(rowid, content, report_id, chunk_index)
    VALUES (new.id, new.content, new.report_id, new.chunk_index);
END;
"""


def fts_update_trigger_scoped(conn: sqlite3.Connection) -> bool:
    """True when chunks_au exists and fires only on the indexed columns."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'chunks_au'").fetchone()
    return row is not None and "UPDATE OF" in (row[0] or "")


def ensure_fts_update_trigger(conn: sqlite3.Connection) -> bool:
    """Replace an unscoped chunks_au trigger with the column-scoped one.

    Returns True when the trigger is column-scoped afterwards, False when there is
    no FTS index (no trigger to maintain). Already-scoped triggers are left alone.
    """
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chunks_fts'").fetchone()
    if not exists:
        return False
    if fts_update_trigger_scoped(conn):
        return True
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DROP TRIGGER IF EXISTS chunks_au")
        conn.execute(_FTS_UPDATE_TRIGGER_SQL)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return fts_update_trigger_scoped(conn)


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


_status_cache: dict[str, tuple[float, dict]] = {}
_status_lock = threading.Lock()


def _status_ttl_s() -> float:
    try:
        return max(0.0, float(os.getenv("CORPUS_INDEX_STATUS_TTL_S", "300")))
    except ValueError:
        return 300.0


def cached_index_status(conn: sqlite3.Connection, *, clock=time.monotonic) -> dict:
    """index_status() for the search hot path, cached per DB file.

    The two COUNT(*) scans cost about as much as the search itself on a large
    corpus, and the counts only change when the ingest runs. A stale count for
    a few minutes is harmless; it is informational in search results.
    """
    ttl = _status_ttl_s()
    key = db_path()
    now = clock()
    with _status_lock:
        hit = _status_cache.get(key)
        if hit is not None and ttl and now - hit[0] < ttl:
            return dict(hit[1])
    status = index_status(conn)
    if status.get("available"):
        with _status_lock:
            _status_cache[key] = (now, dict(status))
    return status


def reset_index_status_cache() -> None:
    with _status_lock:
        _status_cache.clear()


# ── Search ─────────────────────────────────────────────────────────────────


@dataclass
class SearchFilters:
    countries: list[str] | None = None
    sources: list[str] | None = None
    date_from: str = ""
    date_to: str = ""
    # Keep only reports whose FIRST listed country is one of `countries` (needs countries).
    primary_only: bool = False
    # At most this many best-ranked chunks per report, applied before LIMIT/OFFSET (0 = no cap).
    per_report: int = 0
    # Soft cap: up to this many chunks per report come first; more only fill places other reports
    # leave in the same match stage (strict matches still come before partial ones).
    soft_per_report: int = 0
    # Rank chunks from the requested countries' own reports a little higher (needs countries).
    # Ignored when the query itself names another country.
    boost_primary: bool = False
    # Put reference lists and contents pages after the other matches of the same match stage.
    # First page only: with an offset the plain order is kept.
    defer_references: bool = False


# Extra chunks read per match stage, so that deferred reference lists can be replaced.
REFERENCE_SPARE = 10
# A contents line: dotted leaders, then a page number.
_CONTENTS_LINE_RE = re.compile(r"(?:(?<!\.)\.{4,}+|(?<!\. )(?:\. ){4,}+)\s*\d{1,3}(?![\d,.])")
_LINK_RE = re.compile(r"https?://[^\s<>]*")
_REFERENCE_PHRASE_RE = re.compile(
    r"\b(?:accessed(?:\s+on)?\s+\d|available\s+(?:at|from)\b|last\s+visited\b|retrieved\s+(?:on|from)\b)", re.IGNORECASE
)
_REFERENCE_LINK_SHARE = 0.2
# With a longer stretch of plain text than this, the links are footnotes to a passage, not a list.
_REFERENCE_MAX_STRETCH = 0.5


def _spread_out(marks: list[re.Match], length: int) -> bool:
    """True when no stretch between marks (or before the first, or after the last) is half of the text."""
    edges = [0, *(edge for mark in marks for edge in mark.span()), length]
    stretches = (edges[k + 1] - edges[k] for k in range(0, len(edges), 2))
    return max(stretches) < _REFERENCE_MAX_STRETCH * length


def is_reference_text(text: str) -> bool:
    """True for a chunk that is a contents page or a list of references from end to end.

    A passage with evidence can carry footnotes, contact links or a dotted table; its
    links or leaders then stand together beside a long stretch of text.
    """
    body = (text or "").strip()
    leaders = list(_CONTENTS_LINE_RE.finditer(body))
    if len(leaders) >= 3 and _spread_out(leaders, len(body)):
        return True
    links = list(_LINK_RE.finditer(body))
    if len(links) < 2 or not _spread_out(links, len(body)):
        return False
    if sum(len(link.group(0)) for link in links) >= _REFERENCE_LINK_SHARE * len(body):
        return True
    return len(_REFERENCE_PHRASE_RE.findall(body)) >= 2


# bm25 ranks are negative, so a factor above 1 ranks the chunk higher. Kept small so that a
# clearly better match from a neighbouring country's report stays first; it decides between close scores.
PRIMARY_BOOST = 1.2


def _json_token_sql(country: str) -> str:
    """The country as its quoted JSON token, with LIKE wildcards and the escape character escaped."""
    token = json.dumps(country, ensure_ascii=False)
    return token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _country_like_pattern(country: str) -> str:
    """LIKE pattern matching ONE JSON array element exactly (not a substring).

    ``reports.countries`` is a JSON array in TEXT. A plain ``LIKE '%Sudan%'``
    also matches ``"South Sudan"``; matching the quoted JSON token instead keeps
    the filter to a real country record. LIKE wildcard characters in the country
    name are escaped (the caller passes ESCAPE '\').
    """
    return f"%{_json_token_sql(country)}%"


def _country_primary_pattern(country: str) -> str:
    """LIKE pattern matching the FIRST element of the JSON array only.

    ``json.dumps`` of a list starts with ``["``, so anchoring on ``[`` plus the
    quoted token keeps reports where the country is listed first.
    """
    return f"[{_json_token_sql(country)}%"


def country_variants(country: str) -> list[str]:
    """Every spelling a country may carry in the corpus, the given one first.

    ReliefWeb stores official names ("Türkiye", "Syrian Arab Republic") while
    users and models often pass common names ("Turkey", "Syria") or an ISO3
    code ("TUR") or an abbreviation ("DRC"). The name resolves to one ISO3 code
    (code, then name in any case, then ``sitrep.countries`` abbreviations), and
    every name carrying that code is added, then the aliases expand in both
    directions, so a filter on any of them finds the same reports. The given
    name always comes first. Unknown names come back unchanged.
    """
    name = " ".join((country or "").split())
    if not name:
        return []
    try:
        from sitrep.countries import _COUNTRY_TO_ISO3, COUNTRY_ABBREVIATIONS, COUNTRY_ALIASES
    except Exception:  # noqa: BLE001 — never block a search on the alias table
        return [name]

    found: list[str] = [name]

    def _key(value: str) -> str:
        # SQLite LIKE ignores case for ASCII letters only: "CÔTE D'IVOIRE" must also add "Côte d'Ivoire".
        return value.lower() if value.isascii() else value

    seen = {_key(name)}

    def _add(value: str) -> None:
        if value and _key(value) not in seen:
            seen.add(_key(value))
            found.append(value)

    # Resolve the name to one ISO3 code: a code, then a name (any case), then an abbreviation.
    code = ""
    if len(name) == 3 and name.isalpha() and name.upper() in set(_COUNTRY_TO_ISO3.values()):
        code = name.upper()
    if not code:
        key = name.lower()
        code = next((iso for country_name, iso in _COUNTRY_TO_ISO3.items() if country_name.lower() == key), "")
    if not code:
        code = COUNTRY_ABBREVIATIONS.get(name.lower(), "")
    if code:
        for country_name, iso in _COUNTRY_TO_ISO3.items():
            if iso == code:
                _add(country_name)
    i = 0
    while i < len(found):
        key = found[i].lower()
        for official, common in COUNTRY_ALIASES.items():
            if official.lower() == key:
                _add(common)
            elif common.lower() == key:
                _add(official)
        i += 1
    return found


def _country_clause(countries: list[str], *, primary_only: bool = False) -> tuple[str, list]:
    """Exact country record match on the JSON array (OR across requested countries and their aliases)."""
    if not countries:
        return "", []
    pattern = _country_primary_pattern if primary_only else _country_like_pattern
    clauses, params = [], []
    for requested in countries:
        for country in country_variants(requested) or [requested]:
            clauses.append("r.countries LIKE ? ESCAPE '\\'")
            params.append(pattern(country))
    return " AND (" + " OR ".join(clauses) + ")", params


def primary_names(countries: list[str] | None) -> set[str]:
    """Lowercased spellings of every requested country (aliases included)."""
    names: set[str] = set()
    for country in countries or []:
        names.update(name.lower() for name in country_variants(country))
    return names


@lru_cache(maxsize=1)
def _country_name_re() -> re.Pattern[str]:
    """Any known country name as a whole word, longest first ("South Sudan" before "Sudan")."""
    from sitrep.countries import _COUNTRY_TO_ISO3, COUNTRY_ALIASES

    names = {*_COUNTRY_TO_ISO3, *COUNTRY_ALIASES, *COUNTRY_ALIASES.values()}
    ordered = sorted(names, key=lambda name: (-len(name), name))
    return re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, ordered))})(?!\w)", re.IGNORECASE)


def countries_named(text: str) -> list[str]:
    """The known country names that a text mentions, as written."""
    return _country_name_re().findall(text or "")


def known_country(country: str) -> bool:
    """True when the name, code or abbreviation stands for a country Sightline knows."""
    return any(_country_name_re().fullmatch(name) for name in country_variants(country))


def names_other_country(query: str, countries: list[str] | None) -> bool:
    """True when the query names a country outside `countries` ("Sudanese refugees in Chad" for Sudan).

    The best answers may then be in the other country's reports, so the
    requested country's own reports get no preference.
    """
    requested = primary_names(countries)
    return any(found.lower() not in requested for found in countries_named(query))


def soft_cap_for(limit: int) -> int:
    """Per-report soft cap for a page of `limit` items (clamped as search clamps it)."""
    clamped = max(1, min(int(limit or 5), 10))
    return 3 if clamped > 5 else 2


def _primary_sql(filters: SearchFilters, query: str) -> tuple[str, list]:
    """SQL expression that is true for a report whose first country is requested (boost only)."""
    if filters.boost_primary and filters.countries and not names_other_country(query, filters.countries):
        clause, params = _country_clause(filters.countries, primary_only=True)
        return clause.removeprefix(" AND "), params
    return "0", []


def _fts_sql(*, cap: str, route: str, filters_sql: str, primary_sql: str, pages: str) -> str:
    """SQL for one FTS match stage.

    `cap` is "none", "hard" (per_report) or "soft" (soft_per_report).
    `route` is "allowed" (country/source filter resolved on reports first), "plain" (no cap)
    or "join" (cap without a country/source filter). Bind order: allowed [primary, filters,
    MATCH, tail]; plain and join [MATCH, filters, tail].
    """
    if route == "plain":
        return f"""
            SELECT c.id AS chunk_id, c.report_id, c.chunk_index, c.content, {pages},
                   r.title, r.date, r.source, r.url, r.countries, r.themes, r.ingested_at,
                   bm25(chunks_fts) AS rank
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            JOIN reports r ON r.report_id = c.report_id
            WHERE chunks_fts MATCH ? {filters_sql}
            ORDER BY rank, c.id
            LIMIT ? OFFSET ?
            """
    if route == "allowed":
        # Resolve the country/source filters on reports first and read the chunk ids through
        # the (report_id) index. Joining chunks for every match read each row's full text
        # from disk just to learn its report; for date-only filters that was faster as a join.
        head = f"""
            WITH allowed AS MATERIALIZED (
                SELECT c.id AS chunk_id, r.report_id AS report_id, {primary_sql} AS is_primary
                FROM reports r
                CROSS JOIN chunks c ON c.report_id = r.report_id
                WHERE 1=1 {filters_sql}
            ),
            matches AS MATERIALIZED (
                SELECT rowid AS chunk_id, bm25(chunks_fts) AS rank
                FROM chunks_fts
                WHERE chunks_fts MATCH ?
            ),
            hits AS MATERIALIZED (
                SELECT m.chunk_id, a.report_id,
                       m.rank * CASE WHEN a.is_primary THEN {PRIMARY_BOOST} ELSE 1.0 END AS rank
                FROM matches m
                JOIN allowed a ON a.chunk_id = m.chunk_id
            ),
            """
    else:
        head = f"""
            WITH hits AS MATERIALIZED (
                SELECT chunks_fts.rowid AS chunk_id, c.report_id AS report_id, bm25(chunks_fts) AS rank
                FROM chunks_fts
                JOIN chunks c ON c.id = chunks_fts.rowid
                JOIN reports r ON r.report_id = c.report_id
                WHERE chunks_fts MATCH ? {filters_sql}
            ),
            """
    if cap == "soft":
        numbering = "ORDER BY (chunk_id IN (SELECT value FROM json_each(?))) DESC, rank, chunk_id"
        overflow = "report_rank > ?"
        excluded = "WHERE chunk_id NOT IN (SELECT value FROM json_each(?))"
    else:
        numbering = "ORDER BY rank, chunk_id"
        overflow = "0"
        excluded = "WHERE report_rank <= ?" if cap == "hard" else ""
    return f"""{head}
            ranked AS (
                SELECT chunk_id, report_id, rank,
                       ROW_NUMBER() OVER (PARTITION BY report_id {numbering}) AS report_rank
                FROM hits
            ),
            page AS (
                SELECT chunk_id, rank, {overflow} AS overflow FROM ranked
                {excluded}
                ORDER BY overflow, rank, chunk_id
                LIMIT ? OFFSET ?
            )
            SELECT c.id AS chunk_id, c.report_id, c.chunk_index, c.content, {pages},
                   r.title, r.date, r.source, r.url, r.countries, r.themes, r.ingested_at,
                   page.rank AS rank
            FROM page
            JOIN chunks c ON c.id = page.chunk_id
            JOIN reports r ON r.report_id = c.report_id
            ORDER BY page.overflow, page.rank, c.id
            """


def _tail_params(cap: str, seen: list[int], per_report: int, soft_per_report: int, limit: int, offset: int) -> list:
    """Bind values for the tail of _fts_sql, in text order."""
    if cap == "soft":
        seen_json = json.dumps(seen)
        return [seen_json, soft_per_report, seen_json, limit, offset]
    if cap == "hard":
        return [per_report, limit, offset]
    return [limit, offset]


def _fts_stages(query: str, *, widen: bool = True) -> list[tuple[str, str]]:
    """Ordered (stage, FTS5 MATCH expression) pairs for a user query.

    Neutralises FTS5 MATCH syntax: user text must never reach the index as
    query operators — bare quotes, NOT/NEAR/column filters raise
    "fts5: syntax error", which used to silently drop the query to the
    LIKE fallback (a full-table scan) and let the caller's text act as
    query syntax. Every token is quoted as an FTS5 phrase, so operators
    become inert text. Multi-word semantics are preserved: plain tokens
    keep the implicit AND of a bare MATCH query, and an explicit OR
    between tokens stays an OR branch (SITREP bundle section search
    relies on OR queries so one unmatched word cannot empty a section).
    """
    clauses: list[list[str]] = [[]]
    for tok in query.split():
        if tok.upper() == "OR" and clauses[-1]:
            clauses.append([])  # start a new OR branch
        elif tok and any(c.isalnum() for c in tok):  # punctuation-only -> empty phrase
            clauses[-1].append(tok)
    clauses = [toks for toks in clauses if toks]
    branches = [" AND ".join(_phrase(t) for t in toks) for toks in clauses]
    fts_query = " OR ".join(f"({b})" for b in branches) or '""'

    # Widening for natural-language queries: an all-words AND over one chunk
    # returns almost nothing for a long question. Only a plain query (one
    # branch, no explicit OR, first page) is widened, and strict matches
    # always come first: 1) every word, 2) every content word (stopwords
    # dropped), 3) any content word, ranked by BM25 so chunks matching more
    # words rank higher. Each item says which stage matched it.
    stages: list[tuple[str, str]] = [("all_terms", fts_query)]
    if widen and len(clauses) == 1:
        content: list[str] = []
        for tok in clauses[0]:
            norm = _norm_token(tok)
            if norm and norm not in _STOPWORDS and norm not in {_norm_token(c) for c in content}:
                content.append(tok)
        if content and len(content) < len(clauses[0]):
            stages.append(("content_terms", " AND ".join(_phrase(t) for t in content)))
        if len(content) > 1:
            stages.append(("any_term", " OR ".join(_phrase(t) for t in content)))
    return stages


def page_columns_sql(conn: sqlite3.Connection, alias: str = "") -> str:
    """Select list for chunks.page_start / page_end, NULL when the columns are missing.

    Corpus DBs built before the page columns existed (and the read-only MCP mount
    of such a DB) still work: the keys come back as null. Checked per call, so
    no cache can go stale after an ingest adds the columns.
    """
    prefix = f"{alias}." if alias else ""
    names = {row[1] for row in conn.execute("PRAGMA table_info(chunks)").fetchall()}
    if {"page_start", "page_end"} <= names:
        return f"{prefix}page_start, {prefix}page_end"
    return "NULL AS page_start, NULL AS page_end"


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
             "index": {...}} plus "widened" when fewer strict matches than `limit`
    existed and partial matches filled the page (each item carries "match":
    all_terms | content_terms | any_term | exact_text). Never raises for a
    missing/empty corpus.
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
        status = cached_index_status(conn)
        if not status.get("available") and not status.get("chunks"):
            # No chunks table (or an empty one): nothing to search.
            return {"items": [], "total_estimate": 0, "mode": "unavailable", "index": status}
        filters_sql, filter_params = _country_clause(filters.countries or [], primary_only=filters.primary_only)
        per_report = max(0, int(filters.per_report or 0))
        soft_per_report = max(0, int(filters.soft_per_report or 0))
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
        stages = _fts_stages(query, widen=(offset == 0))

        cap = "hard" if per_report else "soft" if soft_per_report else "none"
        if filters.countries or filters.sources:
            route = "allowed"
        elif cap != "none":
            route = "join"
        else:
            route = "plain"
        primary_sql, primary_params = _primary_sql(filters, query)
        pages = page_columns_sql(conn, "c")
        select_fts = _fts_sql(
            cap=cap,
            route=route,
            filters_sql=filters_sql,
            primary_sql=primary_sql,
            pages=pages,
        )
        rows: list = []
        matched: list[str] = []
        seen: set[int] = set()
        defer = filters.defer_references and offset == 0
        fetch = limit + REFERENCE_SPARE if defer else limit
        try:
            for stage, stage_query in stages:
                if len(rows) >= limit:
                    break
                tail = _tail_params(cap, sorted(seen), per_report, soft_per_report, fetch, offset)
                if route == "allowed":
                    args = [*primary_params, *filter_params, stage_query, *tail]
                else:
                    args = [stage_query, *filter_params, *tail]
                found = conn.execute(select_fts, args).fetchall()
                if defer:
                    found.sort(key=lambda row: is_reference_text(strip_chunk_header(row["content"])))
                for row in found:
                    if row["chunk_id"] in seen or len(rows) >= limit:
                        continue
                    seen.add(row["chunk_id"])
                    rows.append(row)
                    matched.append(stage)
        except sqlite3.OperationalError:
            mode = "like"
            rows = conn.execute(
                f"""
                SELECT c.id AS chunk_id, c.report_id, c.chunk_index, c.content, {pages},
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
            matched = ["exact_text"] * len(rows)

        primary = primary_names(filters.countries) if filters.countries else set()
        items = []
        for row, match in zip(rows, matched, strict=True):
            cite = citation(
                source_name=row["source"] or "",
                url=row["url"],
                published_at=row["date"],
                retrieved_at=row["ingested_at"],
                text=strip_chunk_header(row["content"]),
                max_snippet=max_snippet,
            )
            countries = _json_list(row["countries"])
            item = {
                **cite,
                "title": (row["title"] or "")[:300],
                "report_id": row["report_id"],
                "chunk_id": row["chunk_id"],
                "chunk_index": row["chunk_index"],
                "page_start": row["page_start"],
                "page_end": row["page_end"],
                "countries": countries,
                "themes": _json_list(row["themes"]),
                "match": match,
            }
            # Shown only with a country filter: the report's first listed country, when it is not one requested.
            first = str(countries[0] or "") if countries else ""
            if filters.countries and first and first.lower() not in primary:
                item["primary_country"] = first
            items.append(item)
        widened = sorted({m for m in matched if m not in ("all_terms", "exact_text")})
        result = {"items": items, "total_estimate": len(items), "mode": mode, "index": status}
        if widened:
            result["widened"] = widened
        return result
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

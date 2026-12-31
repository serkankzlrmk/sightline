"""
sightline_read.reports — corpus metadata (list/get) and SITREP artifacts.

Read-only helpers for the MCP catalogue. Everything degrades gracefully when the
corpus or the output directory is empty (fresh checkout, read-only mount).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sightline_read import corpus
from sightline_read.corpus import CHUNK_HEADER_RE, _country_clause, _fts_stages, _json_list, connect, page_columns_sql
from sightline_read.response import citation, sanitize_passage, snippet

logger = logging.getLogger(__name__)

CHUNK_OVERLAP_CHARS = 150  # must match reliefweb_api.db_manager.CHUNK_OVERLAP
MAX_PASSAGE_CHARS = 6_000
MAX_PASSAGES = 25
_CHUNK_HEADER = CHUNK_HEADER_RE
_QUERY_MAX_CHARS = 300
_QUERY_HITS_CAP = 100


def _row_to_item(row: sqlite3.Row) -> dict:
    return {
        "report_id": row["report_id"],
        "title": (row["title"] or "")[:300],
        "publisher": row["source"] or "",
        "published_at": (row["date"] or "")[:10],
        "retrieved_at": (row["ingested_at"] or "")[:19],
        "url": citation(
            source_name=row["source"] or "",
            url=row["url"],
            published_at=row["date"],
            retrieved_at=row["ingested_at"],
            text="",
        )["url"],
        "countries": _json_list(row["countries"]),
        "themes": _json_list(row["themes"]),
        "format": row["format_type"] or "",
        "language": row["language"] or "",
        "chunks": row["total_chunks"] or 0,
    }


def list_reports(
    *,
    country: str = "",
    publisher: str = "",
    date_from: str = "",
    date_to: str = "",
    limit: int = 10,
    offset: int = 0,
) -> dict:
    """Newest-first report metadata, optionally filtered."""
    limit = max(1, min(int(limit or 10), 25))
    offset = max(0, int(offset or 0))
    try:
        conn = connect(readonly=True)
    except sqlite3.OperationalError:
        return {"items": [], "total": 0}

    sql = "SELECT * FROM reports r WHERE 1=1"
    params: list = []
    if (country or "").strip():
        clause, clause_params = _country_clause([country])
        sql += clause
        params.extend(clause_params)
    if publisher:
        sql += " AND source LIKE ?"
        params.append(f"%{publisher}%")
    if date_from:
        sql += " AND date >= ?"
        params.append(date_from[:10])
    if date_to:
        sql += " AND date <= ?"
        params.append(date_to[:10])
    try:
        total = conn.execute(sql.replace("SELECT *", "SELECT COUNT(*) AS c"), params).fetchone()["c"]
        rows = conn.execute(
            sql + " ORDER BY date DESC, report_id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    except sqlite3.OperationalError:
        return {"items": [], "total": 0}
    finally:
        conn.close()
    return {"items": [_row_to_item(r) for r in rows], "total": int(total)}


def browse_corpus(
    *,
    country: str = "",
    publisher: str = "",
    theme: str = "",
    date_from: str = "",
    date_to: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """Full-corpus read access: every indexed report, newest first, with stats.

    Read-only by construction (the connection is opened readonly). Returns the
    page of reports plus corpus aggregates so a model can see the whole dataset
    deliberately before it writes.
    """
    limit = max(1, min(int(limit or 50), 100))
    offset = max(0, int(offset or 0))
    try:
        conn = connect(readonly=True)
    except sqlite3.OperationalError:
        return {"items": [], "total": 0, "stats": {}}
    try:
        where = " WHERE 1=1"
        params: list = []
        if (country or "").strip():
            clause, clause_params = _country_clause([country])
            where += clause
            params.extend(clause_params)
        if publisher:
            where += " AND source = ?"
            params.append(publisher)
        if theme:
            where += " AND themes LIKE ?"
            params.append(f"%{theme}%")
        if date_from:
            where += " AND date >= ?"
            params.append(date_from)
        if date_to:
            where += " AND date <= ?"
            params.append(date_to)

        try:
            total = conn.execute(f"SELECT COUNT(*) FROM reports r{where}", params).fetchone()[0]
        except sqlite3.Error:
            return {"items": [], "total": 0, "stats": {}}
        rows = conn.execute(
            f"SELECT * FROM reports r{where} ORDER BY date DESC, report_id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        items = [
            {
                "report_id": r["report_id"],
                "title": (r["title"] or "")[:250],
                "date": (r["date"] or "")[:10],
                "source": r["source"] or "",
                "url": r["url"] or "",
                "countries": _json_list(r["countries"]),
                "themes": _json_list(r["themes"])[:8],
                "format_type": r["format_type"] or "",
                "total_chunks": r["total_chunks"] or 0,
                "has_content": bool(r["has_content"]),
            }
            for r in rows
        ]
        stats = {
            "reports": total,
            "publishers": [
                {"publisher": r[0], "reports": r[1]}
                for r in conn.execute(
                    f"SELECT source, COUNT(*) FROM reports r{where} GROUP BY source ORDER BY 2 DESC LIMIT 15",
                    params,
                ).fetchall()
            ],
            "date_range": dict(
                zip(
                    ("min", "max"),
                    conn.execute(f"SELECT MIN(date), MAX(date) FROM reports r{where}", params).fetchone(),
                    strict=False,
                )
            ),
        }
        return {"items": items, "total": total, "stats": stats}
    finally:
        conn.close()


def _similar_country_names(name: str, limit: int = 5) -> list[str]:
    """Country names stored in the corpus that contain `name`, alphabetically."""
    if len(name) < 3:
        return []
    try:
        conn = connect(readonly=True)
    except sqlite3.OperationalError:
        return []
    try:
        rows = conn.execute("SELECT DISTINCT countries FROM reports").fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    needle = name.casefold()
    stored = {country for row in rows for country in _json_list(row["countries"]) if isinstance(country, str)}
    matches = sorted(country for country in stored if needle in country.casefold())[:limit]
    # Stored names come from the upstream feed: neutralise and cap them before they enter a server note.
    return [snippet(country, 80) for country in matches]


def country_note(country: str) -> str:
    """Explain an unmatched country filter, or return "" when the filter is fine.

    Empty when the country is blank, resolves to an ISO3 code, or matches at
    least one report. Otherwise names the country that was not recognised and
    lists the corpus names that contain it ("Mayotte" -> "Mayotte (France)").
    """
    name = " ".join((country or "").split())
    if not name:
        return ""
    from sightline_read.briefs import resolve_country

    _, error = resolve_country(name)
    if not error:
        return ""
    if list_reports(country=name, limit=1)["total"] > 0:
        return ""
    similar = _similar_country_names(name)
    if similar:
        return (
            f"No report carries the exact country name '{name[:80]}'. "
            f"Similar names in the corpus: {'; '.join(similar)}. Pass one of them as the country."
        )
    return (
        f"Country '{name[:80]}' was not recognised, so no report matched. "
        "Pass an ISO3 code (e.g. SDN) or a full English country name (e.g. Sudan)."
    )


def get_report(report_id: int) -> dict | None:
    try:
        conn = connect(readonly=True)
    except sqlite3.OperationalError:
        return None
    try:
        row = conn.execute("SELECT * FROM reports WHERE report_id = ?", (int(report_id),)).fetchone()
    except (sqlite3.OperationalError, ValueError):
        return None
    finally:
        conn.close()
    return _row_to_item(row) if row else None


# ── Report passages ────────────────────────────────────────────────────────


def _passage(row: sqlite3.Row, url: str, *, matched: bool | None = None) -> dict:
    """One chunk of a report as readable text: chunk header removed, markup neutralised, capped."""
    content = sanitize_passage(_CHUNK_HEADER.sub("", str(row["content"] or ""), count=1))
    item: dict = {
        "report_id": row["report_id"],
        "chunk_id": row["chunk_id"],
        "chunk_index": row["chunk_index"],
        "source_type": row["source_type"] or "",
        "content": content[:MAX_PASSAGE_CHARS],
        "char_count": min(len(content), MAX_PASSAGE_CHARS),
        "url": url,
        "page_start": row["page_start"],
        "page_end": row["page_end"],
    }
    if len(content) > MAX_PASSAGE_CHARS:
        item["content_truncated"] = True
    if matched is not None:
        item["matched"] = matched
    return item


def report_passages(
    report_id: int,
    *,
    query: str = "",
    offset: int = 0,
    limit: int = 20,
) -> dict | None:
    """Read the passages of one report, in order or around query hits.

    Without a query: chunks in `chunk_index` order, paged by offset/limit.
    With a query: the report's chunks matching the query (strict stages first,
    widened like `search`), each hit plus its same-source neighbours for context.
    `offset` is not applied in query mode. Returns None when the corpus is
    unavailable, the report is unknown, or it is a manual upload without an
    http(s) url (manual uploads are never served).
    """
    limit = max(1, min(int(limit or 20), MAX_PASSAGES))
    offset = max(0, int(offset or 0))
    try:
        rid = int(report_id)
    except (TypeError, ValueError):
        return None
    try:
        conn = connect(readonly=True)
    except sqlite3.OperationalError:
        return None
    try:
        row = conn.execute("SELECT * FROM reports WHERE report_id = ? AND url LIKE 'http%'", (rid,)).fetchone()
        if row is None:
            return None
        total = int(conn.execute("SELECT COUNT(*) FROM chunks WHERE report_id = ?", (rid,)).fetchone()[0])
        header = _row_to_item(row)
        header.pop("chunks", None)
        header["total_chunks"] = total
        url = header["url"]
        select = (
            "SELECT id AS chunk_id, report_id, chunk_index, source_type, content, "
            f"{page_columns_sql(conn)} FROM chunks WHERE report_id = ?"
        )
        query = (query or "").strip()[:_QUERY_MAX_CHARS]

        if not query:
            rows = conn.execute(
                select + " ORDER BY chunk_index LIMIT ? OFFSET ?",
                (rid, limit, offset),
            ).fetchall()
            return {
                "report": header,
                "items": [_passage(r, url) for r in rows],
                "total_chunks": total,
                "mode": "sequential",
                "match": "",
                "matched_chunks": 0,
                "more_matches": False,
            }

        # Source type per chunk_index: neighbours must come from the same kind of text.
        meta = {
            r["chunk_index"]: (r["chunk_id"], r["source_type"])
            for r in conn.execute(
                "SELECT id AS chunk_id, chunk_index, source_type FROM chunks WHERE report_id = ?",
                (rid,),
            ).fetchall()
        }
        mode = "query"
        match = ""
        hits: list[int] = []
        try:
            for stage, stage_query in _fts_stages(query, widen=True):
                found = conn.execute(
                    """
                    SELECT c.chunk_index
                    FROM chunks_fts
                    JOIN chunks c ON c.id = chunks_fts.rowid
                    WHERE chunks_fts MATCH ? AND c.report_id = ?
                    ORDER BY bm25(chunks_fts)
                    LIMIT ?
                    """,
                    (stage_query, rid, _QUERY_HITS_CAP),
                ).fetchall()
                if found:
                    hits = [r[0] for r in found]
                    match = stage
                    break
        except sqlite3.OperationalError:
            mode = "like"
            hits = [
                r[0]
                for r in conn.execute(
                    "SELECT chunk_index FROM chunks WHERE report_id = ? AND content LIKE ? "
                    "ORDER BY chunk_index LIMIT ?",
                    (rid, f"%{query}%", _QUERY_HITS_CAP),
                ).fetchall()
            ]
            match = "exact_text" if hits else ""

        # Hits first (BM25 order), then same-source neighbours while room remains.
        selected: dict[int, bool] = {}
        for idx in hits:
            if len(selected) >= limit:
                break
            selected[idx] = True
        for idx in hits:
            for neighbour in (idx - 1, idx + 1):
                if len(selected) >= limit:
                    break
                if neighbour in selected or neighbour not in meta or meta[neighbour][1] != meta[idx][1]:
                    continue
                selected[neighbour] = False

        items: list[dict] = []
        if selected:
            placeholders = ",".join("?" for _ in selected)
            rows = conn.execute(
                select + f" AND chunk_index IN ({placeholders}) ORDER BY chunk_index",
                (rid, *selected),
            ).fetchall()
            items = [_passage(r, url, matched=selected[r["chunk_index"]]) for r in rows]
        return {
            "report": header,
            "items": items,
            "total_chunks": total,
            "mode": mode,
            "match": match,
            "matched_chunks": len(hits),
            "more_matches": any(idx not in selected for idx in hits),
        }
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()


# ── SITREP artifacts ───────────────────────────────────────────────────────


def _output_dir() -> Path:
    return Path(os.getenv("MCP_OUTPUT_DIR", os.getenv("OUTPUT_DIR", "output")))


def _sitrep_reports_dir() -> Path:
    return _output_dir() / "reports"


def _insight_report_files() -> list[Path]:
    """Generated SITREP artifacts only.

    `output/reports/` also contains `*_chunks_raw.json` files (multi-megabyte raw
    retrieval dumps, JSON arrays). Reading those crashed `list_sitreps` with an
    AttributeError, so the listing only considers the report artifacts and skips
    oversized files defensively.
    """
    directory = _sitrep_reports_dir()
    if not directory.exists():
        return []
    # Report artifacts are `*_report.json`; other .json files are accepted too
    # (legacy/section-based artifacts), except the raw retrieval dumps.
    files = [p for p in directory.glob("*.json") if p.is_file() and "_chunks_raw" not in p.name]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def _report_entry(path: Path, data: dict) -> dict:
    """Map a production report artifact (and a section-based one) to list fields."""
    hdx = data.get("hdx_data") or {}
    country = (
        data.get("country")
        or (hdx.get("country") if isinstance(hdx, dict) else "")
        or (data.get("title") or "")
        or path.stem.replace("_report", "").split("_")[0]
    )
    sources = data.get("narrative_sources")
    source_count = 0
    if isinstance(sources, dict):
        source_count = sum(1 for k, v in sources.items() if str(k).isdigit() and isinstance(v, dict))
    elif isinstance(data.get("citations"), list):
        source_count = len(data["citations"])
    sections = data.get("sections")
    section_count = len(sections) if isinstance(sections, list) else (1 if data.get("summary") else 0)
    try:
        generated = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(timespec="seconds")
    except OSError:
        generated = ""
    return {
        "sitrep_id": path.stem,
        "title": (data.get("title") or data.get("file_name") or f"{country} SITREP")[:300],
        "country": str(country)[:120],
        "generated_at": generated,
        "sections": section_count,
        "citations": source_count,
        "has_summary": bool(data.get("summary")),
    }


def _country_matcher(country: str) -> Callable[[str], bool]:
    """A test for the country text of a stored SITREP: a country name, an ISO3 code or a title.

    A known country matches by name, in any spelling, so "Sudan" does not match "South Sudan".
    Text that is no known country (a region, for example) matches as part of the text.
    """
    wanted = corpus.primary_names([country])
    if not corpus.known_country(country):
        return lambda text: country.strip().lower() in text.lower()

    # A code or abbreviation ("SDN", "DRC") also counts as a word of a title.
    asked = country.strip()
    code = None if corpus.countries_named(asked) else re.compile(rf"(?<!\w){re.escape(asked)}(?!\w)", re.IGNORECASE)

    def matches(text: str) -> bool:
        names = [text, *corpus.countries_named(text)]
        return bool(wanted & corpus.primary_names(names)) or bool(code and code.search(text))

    return matches


def sitrep_files_for(country: str, directory: Path) -> list[str]:
    """Names of the "{country}_{event}_report.json" files of one country, newest first.

    The country is matched as a whole name in any known spelling, so "Sudan" does not
    find "South Sudan". Files that write the spaces of the country as "_" also match.
    """
    wanted = {unicodedata.normalize("NFC", name) for name in corpus.primary_names([country])}
    if not wanted or not directory.is_dir():
        return []

    def names_country(path: Path) -> bool:
        words = unicodedata.normalize("NFC", path.name).lower().split("_")
        return any(" ".join(words[:end]) in wanted for end in range(1, len(words)))

    files = [path for path in directory.glob("*_report.json") if names_country(path)]
    files.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return [path.name for path in files]


def list_sitreps(*, country: str = "", limit: int = 10) -> dict:
    """List generated SITREP reports (newest first) with country/source counts."""
    limit = max(1, min(int(limit or 10), 25))
    items: list[dict] = []
    skipped = 0
    matches = _country_matcher(country) if (country or "").strip() else None
    for path in _insight_report_files():
        try:
            if path.stat().st_size > 8_000_000:  # defensive: never parse giant dumps
                skipped += 1
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            skipped += 1
            continue
        if not isinstance(data, dict):
            skipped += 1
            continue
        entry = _report_entry(path, data)
        if matches is not None and not matches(entry["country"]):
            continue
        items.append(entry)
        if len(items) >= limit:
            break
    return {"items": items, "total": len(items), "skipped": skipped}


def _sitrep_path(sitrep_id: str) -> Path | None:
    """The stored SITREP with this id, with or without its "_report" ending.

    The id is compared with the names of the listed files and never becomes part of a
    path, so names with spaces or accents work and "../" finds nothing.
    """
    wanted = unicodedata.normalize("NFC", str(sitrep_id or "").strip())
    if not wanted:
        return None
    by_stem = {unicodedata.normalize("NFC", path.stem): path for path in _insight_report_files()}
    return by_stem.get(f"{wanted}_report") or by_stem.get(wanted)


def get_sitrep(sitrep_id: str) -> dict | None:
    """Return one SITREP report (bounded body, citations preserved)."""
    path = _sitrep_path(sitrep_id)
    if path is None:
        return None
    try:
        if path.stat().st_size > 8_000_000:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    sections = []
    for section in (data.get("sections") or [])[:20]:
        if isinstance(section, dict):
            sections.append(
                {
                    "title": (section.get("title") or "")[:200],
                    "body": (section.get("body") or section.get("content") or "")[:4000],
                }
            )
        elif isinstance(section, str):
            sections.append({"title": "", "body": section[:4000]})
    if not sections and data.get("summary"):
        sections.append({"title": "Situation summary", "body": str(data["summary"])[:6000]})

    citations = []
    sources = data.get("narrative_sources")
    if isinstance(sources, dict):
        for key, value in sources.items():
            if str(key).isdigit() and isinstance(value, dict) and value.get("url"):
                citations.append({"id": str(key), "title": value.get("title", ""), "url": value["url"]})
    elif isinstance(data.get("citations"), list):
        citations = data["citations"][:50]

    hdx = data.get("hdx_data") or {}
    country = data.get("country") or (hdx.get("country") if isinstance(hdx, dict) else "") or ""
    try:
        generated = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(timespec="seconds")
    except OSError:
        generated = ""
    return {
        "sitrep_id": path.stem,
        "title": (data.get("title") or data.get("file_name") or f"{country} SITREP")[:300],
        "country": str(country)[:120],
        "generated_at": (data.get("generated_at") or generated)[:19],
        "sections": sections,
        "citations": citations[:50],
    }

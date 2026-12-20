"""
sightline_read.reports — corpus metadata (list/get) and SITREP artifacts.

Read-only helpers for the MCP catalogue. Everything degrades gracefully when the
corpus or the output directory is empty (fresh checkout, read-only mount).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from sightline_read.corpus import _json_list, connect
from sightline_read.corpus import country_variants as _country_variants
from sightline_read.response import citation

logger = logging.getLogger(__name__)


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
    try:
        conn = connect(readonly=True)
    except sqlite3.OperationalError:
        return {"items": [], "total": 0}

    sql = "SELECT * FROM reports WHERE 1=1"
    params: list = []
    if country:
        variants = _country_variants(country)
        sql += " AND (" + " OR ".join("countries LIKE ?" for _ in variants) + ")"
        params.extend(f"%{v}%" for v in variants)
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
    try:
        conn = connect(readonly=True)
    except sqlite3.OperationalError:
        return {"items": [], "total": 0, "stats": {}, "next_offset": None}
    try:
        where = " WHERE 1=1"
        params: list = []
        if country:
            variants = _country_variants(country)
            where += " AND (" + " OR ".join("countries LIKE ? OR countries LIKE ?" for _ in variants) + ")"
            for v in variants:
                params.extend([f"%{v}%", f"%{v.upper()}%"])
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
            total = conn.execute(f"SELECT COUNT(*) FROM reports{where}", params).fetchone()[0]
        except sqlite3.Error:
            return {"items": [], "total": 0, "stats": {}, "next_offset": None}
        rows = conn.execute(
            f"SELECT * FROM reports{where} ORDER BY date DESC, report_id DESC LIMIT ? OFFSET ?",
            [*params, limit, max(0, int(offset or 0))],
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
                    f"SELECT source, COUNT(*) FROM reports{where} GROUP BY source ORDER BY 2 DESC LIMIT 15",
                    params,
                ).fetchall()
            ],
            "date_range": dict(
                zip(
                    ("min", "max"),
                    conn.execute(f"SELECT MIN(date), MAX(date) FROM reports{where}", params).fetchone(),
                    strict=False,
                )
            ),
        }
        next_offset = offset + limit if offset + limit < total else None
        return {"items": items, "total": total, "stats": stats, "next_offset": next_offset}
    finally:
        conn.close()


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


def list_sitreps(*, country: str = "", limit: int = 10) -> dict:
    """List generated SITREP reports (newest first) with country/source counts."""
    limit = max(1, min(int(limit or 10), 25))
    items: list[dict] = []
    skipped = 0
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
        if country and country.lower() not in entry["country"].lower():
            continue
        items.append(entry)
        if len(items) >= limit:
            break
    return {"items": items, "total": len(items), "skipped": skipped}


def get_sitrep(sitrep_id: str) -> dict | None:
    """Return one SITREP report (bounded body, citations preserved)."""
    safe = "".join(ch for ch in str(sitrep_id) if ch.isalnum() or ch in "-_")
    if not safe:
        return None
    stem = safe if safe.endswith("_report") else f"{safe}_report"
    path = _sitrep_reports_dir() / f"{stem}.json"
    if not path.exists():
        path = _sitrep_reports_dir() / f"{safe}.json"
    if not path.exists():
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

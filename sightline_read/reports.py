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
from pathlib import Path

from sightline_read.corpus import _json_list, connect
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
        sql += " AND countries LIKE ?"
        params.append(f"%{country}%")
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


def list_sitreps(*, country: str = "", limit: int = 10) -> dict:
    """List generated SITREP files (JSON metadata) newest-first."""
    limit = max(1, min(int(limit or 10), 25))
    directory = _sitrep_reports_dir()
    if not directory.exists():
        return {"items": [], "total": 0}
    items = []
    for path in sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        meta = data.get("metadata") or {}
        entry = {
            "sitrep_id": path.stem,
            "title": (data.get("title") or meta.get("country") or path.stem)[:300],
            "country": (meta.get("country") or data.get("country") or "")[:120],
            "generated_at": (meta.get("generated_at") or "")[:19],
            "sections": len(data.get("sections") or []),
            "citations": len(data.get("citations") or []),
        }
        if country and country.lower() not in entry["country"].lower():
            continue
        items.append(entry)
        if len(items) >= limit:
            break
    return {"items": items, "total": len(items)}


def get_sitrep(sitrep_id: str) -> dict | None:
    """Return one SITREP artifact (bounded size, citations preserved)."""
    safe = "".join(ch for ch in str(sitrep_id) if ch.isalnum() or ch in "-_")
    if not safe:
        return None
    path = _sitrep_reports_dir() / f"{safe}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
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
    return {
        "sitrep_id": safe,
        "title": (data.get("title") or "")[:300],
        "country": (data.get("country") or "")[:120],
        "generated_at": (data.get("generated_at") or "")[:19],
        "sections": sections,
        "citations": (data.get("citations") or [])[:50],
    }

#!/usr/bin/env python
"""
scripts/prepare_corpus.py — bring the corpus DB into its servicing shape.

Idempotent operator task, run after ingest or before exposing a new consumer:

    1. curated read-only views (sightline_read/views.py) — consumers query
       v_* views instead of raw tables;
    2. justified indexes (reports(date, source));
    3. FTS5 search index over chunks (what the MCP search_evidence path uses).

    python scripts/prepare_corpus.py             # apply
    python scripts/prepare_corpus.py --check     # report only; exit 1 if incomplete
    python scripts/prepare_corpus.py --index-only
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sightline_read import corpus, views  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="report state, change nothing")
    parser.add_argument("--index-only", action="store_true", help="only refresh the FTS index")
    parser.add_argument("--db", default="", help="corpus DB path override")
    args = parser.parse_args(argv)

    path = args.db or corpus.db_path()
    if not Path(path).exists():
        print(json.dumps({"ok": False, "error": f"database not found: {path}"}))
        return 2
    conn = sqlite3.connect(path, timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        if args.check:
            state = views.missing_objects(conn) if not args.index_only else {"missing_views": [], "missing_indexes": []}
            status = corpus.index_status(conn)
            ok = (
                not state["missing_views"]
                and not state["missing_indexes"]
                and (status["available"] and status["indexed"] >= status["chunks"])
            )
            print(json.dumps({"ok": ok, "views_indexes": state, "fts": status}, indent=2))
            return 0 if ok else 1

        result: dict = {}
        if not args.index_only:
            result["views_indexes"] = views.prepare(conn)
        result["fts"] = corpus.rebuild(conn)
        result["missing_after"] = views.missing_objects(conn) if not args.index_only else {}
        ok = not result["missing_after"].get("missing_views") and not result["missing_after"].get("missing_indexes")
        result["ok"] = ok and result["fts"]["indexed"] >= result["fts"]["chunks"]
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

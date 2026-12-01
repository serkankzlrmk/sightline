#!/usr/bin/env python
"""
scripts/build_fts_index.py — build/refresh the FTS5 index over corpus chunks.

NOTE: `scripts/prepare_corpus.py` is the broader operator task (views + indexes +
index); this script stays for the index-only path and for existing runbooks.

The MCP evidence search (`search_evidence`) is fastest and most precise when
`chunks_fts` exists; without it the read layer falls back to LIKE scans. This
script creates the virtual table, its sync triggers and backfills it.

Usage:
    python scripts/build_fts_index.py                 # default DB_PATH
    DB_PATH=/data/reliefweb.db python scripts/build_fts_index.py --check

Exit code 0 when the index is complete, 1 when a rebuild was needed but could
not complete (e.g. read-only DB).
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from pathlib import Path

# Allow running as a plain script from anywhere (repo root on sys.path).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sightline_read import corpus  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("build_fts_index")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="report status only")
    args = parser.parse_args(argv)

    path = corpus.db_path()
    try:
        conn = sqlite3.connect(path, timeout=60)
        conn.row_factory = sqlite3.Row
    except sqlite3.OperationalError as exc:
        log.error("cannot open corpus DB %s: %s", path, exc)
        return 1

    try:
        status = corpus.index_status(conn)
        log.info("before: %s", status)
        if args.check:
            return 0 if status["available"] and status["indexed"] >= status["chunks"] else 1
        try:
            result = corpus.rebuild(conn)
        except sqlite3.OperationalError as exc:
            log.error("rebuild failed (read-only DB?): %s", exc)
            return 1
        log.info("after:  %s", result)
        return 0 if result["indexed"] >= result["chunks"] else 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())

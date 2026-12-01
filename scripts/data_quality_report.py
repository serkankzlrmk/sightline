#!/usr/bin/env python
"""
scripts/data_quality_report.py — corpus/indicator quality gates.

Runs the checks in datasources/quality.py and exits non-zero when a gate fails,
so it can guard the ingest pipeline or a deploy:

    python scripts/data_quality_report.py            # human summary
    python scripts/data_quality_report.py --json     # machine output
    python scripts/data_quality_report.py --write    # persist to output/data_quality/
    python scripts/data_quality_report.py --strict   # WARN gates become failures

Thresholds are env-tunable (DQ_MAX_STALE_DAYS, DQ_MIN_PUBLISHERS, ...).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from datasources import quality  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print the full JSON report")
    parser.add_argument("--write", action="store_true", help="persist to output/data_quality/")
    parser.add_argument("--db", default="", help="corpus DB path override")
    parser.add_argument("--quiet", action="store_true", help="only print failures")
    args = parser.parse_args(argv)

    payload = quality.report(db_path=args.db or None)
    if args.write:
        path = quality.write_report(payload)
        print(f"report written: {path}")
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        corpus = payload["corpus"]
        print(
            f"corpus: {corpus.get('reports', 0)} reports · "
            f"{corpus.get('publishers', 0)} publishers · "
            f"latest {corpus.get('latest_date') or 'n/a'} · "
            f"chunks {corpus.get('chunks', 0)} (indexed {corpus.get('fts_indexed', 0)})"
        )
        for check in payload["checks"]:
            if check["ok"]:
                if not args.quiet:
                    print(f"  PASS  {check['name']}: {check['detail']}")
            else:
                print(f"  FAIL  {check['name']}: {check['detail']}")
        print(payload["summary"])
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

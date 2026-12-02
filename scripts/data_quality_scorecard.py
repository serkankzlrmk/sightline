#!/usr/bin/env python
"""
scripts/data_quality_scorecard.py — per-source data quality scorecard.

    python scripts/data_quality_scorecard.py            # human summary
    python scripts/data_quality_scorecard.py --json     # machine readable
    python scripts/data_quality_scorecard.py --write --out data/quality/scorecard.json

Exit code 1 when the overall grade falls below B (score < 70): a source has
degraded coverage, freshness, validity or duplication and needs attention.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from datasources.scorecard import build_scorecard, format_scorecard, write_report  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--write", action="store_true", help="persist the scorecard")
    parser.add_argument("--out", default="data/quality/scorecard.json", help="output path with --write")
    parser.add_argument("--min-score", type=float, default=70.0, help="exit 1 below this overall score")
    args = parser.parse_args(argv)

    card = build_scorecard()
    if args.write:
        path = write_report(args.out, card)
        print(f"scorecard written: {path}", file=sys.stderr)
    if args.json:
        print(json.dumps(card, indent=2))
    else:
        print(format_scorecard(card))

    score = card.get("overall", {}).get("score", 0.0)
    return 0 if score >= args.min_score else 1


if __name__ == "__main__":
    raise SystemExit(main())

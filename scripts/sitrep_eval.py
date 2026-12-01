#!/usr/bin/env python
"""
scripts/sitrep_eval.py — deterministic SITREP quality scoring (regression gate).

    python scripts/sitrep_eval.py --file output/reports/Sudan_report.json
    python scripts/sitrep_eval.py --dir output/reports --json
    python scripts/sitrep_eval.py --file x.json --min-score 80
    python scripts/sitrep_eval.py --dir output/reports --write

Exit code 0 when every scored artifact passes the threshold, 1 otherwise
(usable in CI or as a post-generation check).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sitrep_eval import harness  # noqa: E402


def _print_report(name: str, data: dict) -> None:
    if "error" in data:
        print(f"  {name}: ERROR {data['error']}")
        return
    status = "PASS" if data["passed"] else "FAIL"
    print(f"  [{status}] {name}: {data['score']}/100  ({data['stats']['words']} words)")
    for check in data["checks"]:
        mark = "ok  " if check["ok"] else "FAIL"
        print(f"      {mark} {check['name']}: {check['detail']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", help="one SITREP JSON artifact")
    group.add_argument("--dir", help="directory of *_report.json artifacts")
    parser.add_argument("--pattern", default="*_report.json")
    parser.add_argument("--min-score", type=float, default=harness.PASS_SCORE)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--write", action="store_true", help="persist to output/eval/sitrep/")
    parser.add_argument("--quiet", action="store_true", help="failures only")
    args = parser.parse_args(argv)

    if args.file:
        payload = harness.evaluate_file(args.file).as_dict()
        failed = not payload["passed"]
        if args.json:
            print(json.dumps(payload, indent=2))
        elif not args.quiet or failed:
            _print_report(Path(args.file).name, payload)
        score = payload["score"]
    else:
        payload = harness.evaluate_dir(args.dir, args.pattern)
        failed = any((not v.get("passed", False)) for v in payload["files"].values() if "error" not in v) or any(
            "error" in v for v in payload["files"].values()
        )
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for name, data in payload["files"].items():
                if args.quiet and data.get("passed"):
                    continue
                _print_report(name, data)
            print(
                f"\nmean score {payload['mean_score']}/100 · "
                f"{payload['passed']}/{payload['count']} pass (threshold {payload['threshold']})"
            )
        score = payload["mean_score"]

    if args.write:
        out = Path("output") / "eval" / "sitrep"
        out.mkdir(parents=True, exist_ok=True)
        target = out / (f"{Path(args.file).stem}.json" if args.file else "latest.json")
        target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"written: {target}")

    ok = score >= args.min_score and not (args.dir and failed)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

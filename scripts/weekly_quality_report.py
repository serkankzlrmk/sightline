#!/usr/bin/env python
"""
scripts/weekly_quality_report.py — one weekly quality artefact.

Combines the four quality signals into a single JSON + Markdown report:

  * corpus/data-quality gates       (scripts/data_quality_report.py logic)
  * per-source scorecard            (datasources/scorecard.py)
  * SITREP draft scores submitted by assistants (mcp_server/quality_log.py)
  * quota-increase requests         (growth/access_requests.py)

    python scripts/weekly_quality_report.py              # print summary
    python scripts/weekly_quality_report.py --write      # write data/quality/weekly_<date>.{json,md}

Exit code 1 when a corpus gate fails or the scorecard grade is D, so a cron job
can alert on silence.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def build_weekly_report() -> dict:
    today = datetime.now(UTC).date().isoformat()
    report: dict = {"generated_at": datetime.now(UTC).isoformat(timespec="seconds"), "date": today}

    try:
        from datasources import quality

        gates = quality.report()
        report["gates"] = {
            "ok": gates.get("ok"),
            "passed": sum(1 for c in gates.get("checks", []) if c.get("ok")),
            "total": len(gates.get("checks", [])),
            "failed": [c["name"] for c in gates.get("checks", []) if not c.get("ok")],
            # quality.report() embeds the raw facts under "corpus" and
            # "indicators" (there is no "snapshot" key); carry both so the
            # weekly artefact holds a real snapshot of what the gates judged.
            "snapshot": {"corpus": gates.get("corpus", {}), "indicators": gates.get("indicators", {})},
        }
    except Exception as exc:  # noqa: BLE001
        report["gates"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    try:
        from datasources.scorecard import build_scorecard

        card = build_scorecard()
        report["scorecard"] = {
            "overall": card.get("overall", {}),
            "sources": [
                {k: s.get(k) for k in ("source", "grade", "score", "priority_coverage_pct", "fresh", "duplicates")}
                for s in card.get("sources", [])
            ],
            "gaps": card.get("gaps", []),
        }
    except Exception as exc:  # noqa: BLE001
        report["scorecard"] = {"error": f"{type(exc).__name__}: {exc}"}

    try:
        import os

        from mcp_server import quality_log

        quality_log.configure(os.getenv("MCP_EVENTS_DB_PATH", "mcp_events.db"))
        report["sitrep_quality"] = quality_log.summary(days=7)
    except Exception as exc:  # noqa: BLE001
        report["sitrep_quality"] = {"error": f"{type(exc).__name__}: {exc}"}

    try:
        from growth import access_requests

        report["access_requests"] = {"count": access_requests.count()}
    except Exception as exc:  # noqa: BLE001
        report["access_requests"] = {"error": f"{type(exc).__name__}: {exc}"}

    failures = 0
    if report["gates"].get("ok") is False:
        failures += 1
    if report["scorecard"].get("overall", {}).get("grade") == "D":
        failures += 1
    report["failures"] = failures
    return report


def format_markdown(report: dict) -> str:
    lines = [f"# Sightline weekly quality report — {report['date']}", ""]
    gates = report.get("gates", {})
    lines += [
        "## Data quality gates",
        f"- {'PASS' if gates.get('ok') else 'FAIL'} — {gates.get('passed', 0)}/{gates.get('total', 0)} passed",
    ]
    if gates.get("failed"):
        lines.append(f"- Failed: {', '.join(gates['failed'])}")
    card = report.get("scorecard", {})
    overall = card.get("overall", {})
    lines += [
        "",
        "## Source scorecard",
        f"- Overall: **{overall.get('score', 0)} ({overall.get('grade', '?')})** across {overall.get('sources', 0)} sources",
    ]
    for s in card.get("sources", []):
        dup_txt = "n/a" if s.get("duplicates") is None else s["duplicates"]
        lines.append(
            f"- `{s['source']}` {s['grade']} {s['score']} · coverage {s['priority_coverage_pct']}% · "
            f"fresh {'yes' if s['fresh'] else 'NO'} · dup {dup_txt}"
        )
    for gap in card.get("gaps", []):
        lines.append(f"- gap: {gap}")
    sq = report.get("sitrep_quality", {})
    lines += [
        "",
        "## SITREP drafts (7 days)",
        f"- Submissions: {sq.get('submissions', 0)} · average {sq.get('average_score', 0)} · "
        f"pass rate {round((sq.get('pass_rate') or 0) * 100)}% · uncited sentences {sq.get('uncited_sentences', 0)}",
        "",
        "## Access requests",
        f"- Quota-increase requests: {report.get('access_requests', {}).get('count', 0)}",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="persist JSON + Markdown")
    parser.add_argument("--out-dir", default=str(ROOT / "data" / "quality"))
    parser.add_argument("--json", action="store_true", help="print JSON instead of the summary")
    args = parser.parse_args(argv)

    report = build_weekly_report()
    markdown = format_markdown(report)
    if args.write:
        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"weekly_{report['date']}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        (out / f"weekly_{report['date']}.md").write_text(markdown, encoding="utf-8")
        print(f"report written: {out}/weekly_{report['date']}.{{json,md}}", file=sys.stderr)
    print(json.dumps(report, indent=2) if args.json else markdown)
    return 1 if report.get("failures") else 0


if __name__ == "__main__":
    raise SystemExit(main())

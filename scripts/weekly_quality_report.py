#!/usr/bin/env python
"""
scripts/weekly_quality_report.py — one weekly quality artefact.

Combines the four quality signals into a single JSON + Markdown report:

  * corpus/data-quality gates       (scripts/data_quality_report.py logic)
  * per-source scorecard            (datasources/scorecard.py)
  * SITREP draft scores submitted by assistants (mcp_server/quality_log.py)
  * quota-increase requests         (growth/access_requests.py)

A04 adds a fifth section: instrumented **source download outcomes** from the
ingest run ledger (``datasources/source_runs.py``). It is deliberately separate
from the freshness gates (a stale observation is not a broken download); a
failed/partial/missing/interrupted/fetch_stale source is listed explicitly and
counted as a failure, while the artefact is still written.

    python scripts/weekly_quality_report.py              # print summary
    python scripts/weekly_quality_report.py --write      # write data/quality/weekly_<date>.{json,md}

Exit code 1 when a corpus gate fails, the scorecard grade is D, or an
instrumented source download is unhealthy, so a cron job can alert on silence.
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


# Fields kept per run in the weekly artefact's compact run history.
_RUN_HISTORY_FIELDS = (
    "run_key",
    "attempt",
    "source",
    "scope",
    "window",
    "status",
    "started_at",
    "finished_at",
    "accepted",
    "rejected",
    "duplicates",
    "corrected",
    "error_class",
)


def _failed_fetch_sources(source_runs: dict) -> list[str]:
    """Names whose run-ledger label means the download/run was not healthy."""
    if not isinstance(source_runs, dict):
        return []
    if "failing_sources" in source_runs:
        value = source_runs.get("failing_sources") or []
        return [str(name) for name in value] if isinstance(value, list) else []
    try:
        from datasources.quality import source_fetch_status

        return list(source_fetch_status(source_runs).get("failing") or [])
    except Exception:  # noqa: BLE001 — classification must never break the artefact
        return []


def _compact_source_runs(source_runs: dict) -> dict:
    """Shrink the run-ledger section for the persisted weekly JSON."""
    section = source_runs if isinstance(source_runs, dict) else {}
    raw_sources = section.get("sources")
    sources_raw = raw_sources if isinstance(raw_sources, dict) else {}
    sources: dict = {}
    for name in sorted(sources_raw):
        state = sources_raw.get(name) if isinstance(sources_raw.get(name), dict) else {}
        observation = state.get("observation") if isinstance(state.get("observation"), dict) else {}
        sources[name] = {
            "status_label": state.get("status_label") or "missing",
            "fetch_status": state.get("fetch_status") or "missing",
            "last_attempt_at": state.get("last_attempt_at") or "",
            "last_attempt_age_hours": state.get("last_attempt_age_hours"),
            "last_success_at": state.get("last_success_at") or "",
            "last_success_age_hours": state.get("last_success_age_hours"),
            "last_error_class": state.get("last_error_class") or "",
            "observation": {
                "latest": observation.get("latest") or "",
                "age_days": observation.get("age_days"),
                "count": observation.get("count", 0),
            },
        }
    raw_history = section.get("run_history")
    history = [
        {key: run.get(key) for key in _RUN_HISTORY_FIELDS}
        for run in (raw_history if isinstance(raw_history, list) else [])[:20]
        if isinstance(run, dict)
    ]
    payload = {
        "available": section.get("available", bool(sources)),
        "generated_at": section.get("generated_at") or "",
        "instrumented_sources": list(section.get("instrumented_sources") or sorted(sources)),
        "sources": sources,
        "run_history": history,
    }
    if section.get("error"):
        payload["error"] = str(section["error"])
    return payload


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
        source_runs = gates.get("source_runs") or {}
    except Exception as exc:  # noqa: BLE001
        report["gates"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        source_runs = {}

    if not (isinstance(source_runs, dict) and source_runs.get("sources")):
        # quality.report() failed (or predates the ledger section): read the run
        # ledger directly so source outcomes are never silently absent from the
        # weekly artefact.
        try:
            from datasources.source_runs import summary as source_run_summary

            source_runs = source_run_summary()
            source_runs.setdefault("available", True)
        except Exception as exc:  # noqa: BLE001
            source_runs = {"available": False, "error": f"{type(exc).__name__}: {exc}", "sources": {}}
    source_run_payload = _compact_source_runs(source_runs)
    source_run_payload["failing_sources"] = _failed_fetch_sources(source_runs)
    report["source_runs"] = source_run_payload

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
    if report["source_runs"].get("failing_sources") and report["gates"].get("ok") is not False:
        # Explicit fetch-failure count: when the quality report's own gate is
        # unavailable (the report failed to build, or an older payload lacks
        # source_fetch_health) the ledger verdict still makes the weekly report
        # exit non-zero. When the gate *is* in the gates payload it was already
        # counted above — never double-count the same condition.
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
    source_runs = report.get("source_runs") or {}
    sources = source_runs.get("sources") or {}
    lines += ["", "## Source downloads (run ledger)"]
    if not sources:
        lines.append(f"- not evaluated: {source_runs.get('error') or 'no run-ledger data available'}")
    else:
        failing = source_runs.get("failing_sources") or []
        lines.append(
            f"- {'FAIL' if failing else 'PASS'} — {len(sources)} instrumented source(s)"
            + (f"; unhealthy: {', '.join(sorted(failing))}" if failing else "")
        )
        instrumented = source_runs.get("instrumented_sources") or sorted(sources)
        for name in instrumented:
            state = sources.get(name) or {}
            label = state.get("status_label") or "missing"
            error_class = state.get("last_error_class") or "none"
            last_success = state.get("last_success_at") or "never"
            age = state.get("last_success_age_hours")
            age_txt = f"{age}h ago" if isinstance(age, (int, float)) else "unknown"
            observation = state.get("observation") or {}
            obs_age = observation.get("age_days")
            obs_txt = (
                f"{observation.get('latest')} ({obs_age}d old)"
                if observation.get("latest") and obs_age is not None
                else "none"
            )
            lines.append(
                f"- `{name}`: **{label}** · last success {last_success} ({age_txt}) · "
                f"error class {error_class} · observation {obs_txt}"
            )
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

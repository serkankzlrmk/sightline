#!/usr/bin/env python3
"""scripts/tool_usage_report.py — before/after usage report for local-first tools.

Reads ``tool_calls`` from obs.db (read-only) and summarises, per tool, the call
count, error rate, p50/p95 latency and the share of calls served from the local
store (``result_preview`` starts with ``{"served_from":"local`` — this covers
``local_stale`` too). Use it to compare live vs. local traffic with
``LOCAL_FIRST_TOOLS`` off and on.

Usage:
    python scripts/tool_usage_report.py                       # last 7 days, text table
    python scripts/tool_usage_report.py --days 1 --tools hdx_get_idps,unhcr_population
    python scripts/tool_usage_report.py --json                # machine-readable
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402

LOCAL_PREFIX = '{"served_from":"local'


def _percentile(sorted_values: list[int], q: float) -> int | None:
    """Nearest-rank percentile: ``sorted[ceil(q*n) - 1]``; None for an empty list."""
    if not sorted_values:
        return None
    return sorted_values[math.ceil(q * len(sorted_values)) - 1]


def report(
    db_path: str,
    *,
    days: float = 7.0,
    tools: tuple[str, ...] = (),
    now: float | None = None,
) -> dict:
    """Summarise tool calls in the last ``days`` days. Never raises.

    A missing DB or table returns ``{"window_days", "tools": [], "error": <class>}``.
    """
    since = (time.time() if now is None else now) - days * 86400.0
    try:
        uri = Path(db_path).absolute().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            sql = "SELECT tool, status, duration_ms, result_preview FROM tool_calls WHERE created_at >= ?"
            params: list = [since]
            if tools:
                sql += f" AND tool IN ({','.join('?' * len(tools))})"
                params.extend(tools)
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    except Exception as exc:  # missing file, missing table, unreadable DB: report, don't raise
        return {"window_days": days, "tools": [], "error": type(exc).__name__}

    grouped: dict[str, dict] = {}
    for tool, status, duration_ms, preview in rows:
        g = grouped.setdefault(tool, {"durations": [], "errors": 0, "local": 0})
        g["durations"].append(int(duration_ms or 0))
        if status != "ok":
            g["errors"] += 1
        if (preview or "").startswith(LOCAL_PREFIX):
            g["local"] += 1

    summary = []
    for tool, g in grouped.items():
        calls = len(g["durations"])
        durations = sorted(g["durations"])
        summary.append(
            {
                "tool": tool,
                "calls": calls,
                "errors": g["errors"],
                "error_rate": round(g["errors"] / calls, 3),
                "p50_ms": _percentile(durations, 0.50),
                "p95_ms": _percentile(durations, 0.95),
                "local_calls": g["local"],
                "local_share": round(g["local"] / calls, 3),
            }
        )
    summary.sort(key=lambda row: (-row["calls"], row["tool"]))
    return {"window_days": days, "tools": summary}


_COLUMNS = ("tool", "calls", "errors", "error_rate", "p50_ms", "p95_ms", "local_calls", "local_share")


def _format_table(result: dict) -> str:
    header = result.get("error")
    lines = [f"window: last {result['window_days']:g} d"]
    if header:
        lines.append(f"error: {header}")
    if not result["tools"]:
        lines.append("no tool calls in window")
        return "\n".join(lines)
    cells = [[("-" if row[c] is None else str(row[c])) for c in _COLUMNS] for row in result["tools"]]
    widths = [max(len(c), *(len(r[i]) for r in cells)) for i, c in enumerate(_COLUMNS)]
    lines.append("  ".join(c.ljust(widths[i]) for i, c in enumerate(_COLUMNS)).rstrip())
    lines.extend("  ".join(v.ljust(widths[i]) for i, v in enumerate(r)).rstrip() for r in cells)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Local-first tool usage report from obs.db (read-only)")
    ap.add_argument("--db", default=str(config.OBS_DB_PATH), help="obs.db path (default: OBS_DB_PATH)")
    ap.add_argument("--days", type=float, default=7.0, help="window in days (default 7)")
    ap.add_argument("--tools", default="", help="comma-separated tool names to include")
    ap.add_argument("--json", action="store_true", help="print the raw report as JSON")
    args = ap.parse_args(argv)

    tools = tuple(t.strip() for t in args.tools.split(",") if t.strip())
    result = report(args.db, days=args.days, tools=tools)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(_format_table(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""
datasources/scorecard.py — per-source data quality scorecard.

Answers the question the tools and reports actually depend on: *how usable is
each source right now?* For every source it reports coverage, freshness,
validity and tier discipline (duplicates are not applicable — the store's
UNIQUE key makes them impossible), then grades it A-D.

The scorecard is a read-only view over the indicator store; nothing here mutates
data. It is exposed by `scripts/data_quality_scorecard.py` and the admin API.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, date, datetime
from typing import Any

# Countries an indicator source is expected to cover for Sightline's core use
# (the humanitarian caseload set). Coverage is judged against this list.
PRIORITY_COUNTRIES = (
    "AFG",
    "SDN",
    "SSD",
    "UKR",
    "SYR",
    "YEM",
    "COD",
    "ETH",
    "NGA",
    "SOM",
    "PAK",
    "PSE",
    "MMR",
    "HTI",
    "MLI",
    "NER",
    "TCD",
    "KEN",
    "IRQ",
    "JOR",
    "LBN",
    "TUR",
    "POL",
    "DEU",
    "UGA",
    "MOZ",
    "ZWE",
    "LBY",
    "COL",
    "VEN",
)

GRADE_A = 85.0
GRADE_B = 70.0
GRADE_C = 50.0


def _connect(db_path: str | None = None) -> sqlite3.Connection:
    from datasources import indicators as _ind

    path = db_path or _ind.db_path()
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?", (name,)).fetchone()
    return row is not None


def _stale_days() -> dict[str, int]:
    from datasources.indicators import source_stale_thresholds

    return source_stale_thresholds()


def _grade(score: float) -> str:
    if score >= GRADE_A:
        return "A"
    if score >= GRADE_B:
        return "B"
    if score >= GRADE_C:
        return "C"
    return "D"


def build_scorecard(db_path: str | None = None, *, priority_countries: tuple[str, ...] | None = None) -> dict:
    """Compute the per-source scorecard and an overall verdict."""
    priority = priority_countries or PRIORITY_COUNTRIES
    thresholds = _stale_days()
    today = date.today()

    conn = _connect(db_path)
    try:
        if not _table_exists(conn, "indicator_points"):
            return {
                "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "available": False,
                "overall": {"score": 0.0, "grade": "D", "sources": 0, "points": 0},
                "sources": [],
                "gaps": ["indicator store is empty or missing"],
            }

        points = conn.execute("SELECT COUNT(*) AS n FROM indicator_points").fetchone()["n"]
        sources: list[dict[str, Any]] = []
        by_source = conn.execute(
            "SELECT source, COUNT(*) AS rows, COUNT(DISTINCT country_iso3) AS countries, "
            "COUNT(DISTINCT indicator) AS indicators, "
            "SUM(CASE WHEN value IS NULL THEN 1 ELSE 0 END) AS nulls, "
            "MAX(as_of_date) AS latest, MIN(as_of_date) AS earliest, "
            "COUNT(DISTINCT source_tier) AS tiers "
            "FROM indicator_points GROUP BY source ORDER BY source"
        ).fetchall()

        # NOTE: a "duplicates" component is deliberately absent — the indicator
        # store enforces UNIQUE (source, indicator, country_iso3, admin_pcode,
        # round, as_of_date), so duplicate key groups are impossible and the
        # metric is always 0 (not applicable). It is excluded from the weighted
        # score; the remaining weights below are renormalized over 0.90.
        # Cross-source tier conflicts (visible only when grouping across
        # sources, never per source alone) are attributed to every source that
        # participates in a conflicting (indicator, country, as_of) group.
        conflict_rows: dict[str, int] = {}
        conflict_groups = 0
        for r in conn.execute(
            "SELECT GROUP_CONCAT(DISTINCT source) AS sources FROM indicator_points GROUP BY "
            "indicator, country_iso3, as_of_date HAVING COUNT(DISTINCT source_tier) > 1"
        ).fetchall():
            conflict_groups += 1
            for src in str(r["sources"] or "").split(","):
                if src:
                    conflict_rows[src] = conflict_rows.get(src, 0) + 1

        for row in by_source:
            source = row["source"]
            countries = int(row["countries"] or 0)
            rows = int(row["rows"] or 0)
            nulls = int(row["nulls"] or 0)
            covered = conn.execute(
                "SELECT COUNT(DISTINCT country_iso3) AS n FROM indicator_points "
                "WHERE source = ? AND country_iso3 IN (" + ",".join("?" for _ in priority) + ")",
                (source, *priority),
            ).fetchone()["n"]
            coverage = round(100.0 * covered / len(priority), 1) if priority else 0.0
            validity = round(100.0 * (rows - nulls) / rows, 1) if rows else 0.0
            tiers = int(row["tiers"] or 0)
            tier_discipline = 100.0 if tiers == 1 else 60.0

            latest = str(row["latest"] or "")[:10]
            try:
                age = (today - date.fromisoformat(latest)).days
            except ValueError:
                age = None
            limit = int(thresholds.get(source, 420))
            # A missing/unparseable as_of_date must FAIL freshness, not pass:
            # without a date there is no evidence the data is current, so it
            # must not look fresh (age is None -> 0.0, fresh=False).
            if age is None:
                freshness = 0.0
            elif age <= limit:
                freshness = 100.0
            else:
                freshness = max(0.0, 100.0 - (age - limit) * 0.5)

            # Duplicates are impossible under the store's UNIQUE key (see
            # above): excluded, weights renormalized over 0.90.
            score = round(
                (0.35 * coverage + 0.25 * freshness + 0.20 * validity + 0.10 * tier_discipline) / 0.90,
                1,
            )
            sources.append(
                {
                    "source": source,
                    "grade": _grade(score),
                    "score": score,
                    "rows": rows,
                    "countries": countries,
                    "priority_covered": int(covered),
                    "priority_coverage_pct": coverage,
                    "indicators": int(row["indicators"] or 0),
                    "validity_pct": validity,
                    "duplicates": None,  # not applicable (UNIQUE key)
                    "tier_conflicts": int(conflict_rows.get(source, 0)),
                    "tier_conflict_groups": conflict_groups,
                    "latest_as_of": latest,
                    "age_days": age,
                    "freshness_window_days": limit,
                    "fresh": age is not None and age <= limit,
                }
            )

        overall_score = round(sum(s["score"] for s in sources) / len(sources), 1) if sources else 0.0
        gaps: list[str] = []
        for s in sources:
            if s["priority_coverage_pct"] < 50:
                gaps.append(f"{s['source']}: covers {s['priority_covered']}/{len(priority)} priority countries")
            if not s["fresh"]:
                gaps.append(
                    f"{s['source']}: newest row {s['age_days']} days old"
                    if s["age_days"] is not None
                    else f"{s['source']}: no parseable as_of_date (freshness unknown, treated as stale)"
                )
            if s["validity_pct"] < 100:
                gaps.append(f"{s['source']}: {100 - s['validity_pct']:.1f}% null values")

        multi = conn.execute(
            "SELECT COUNT(*) AS n FROM (SELECT country_iso3 FROM indicator_points "
            "GROUP BY country_iso3 HAVING COUNT(DISTINCT source) >= 2)"
        ).fetchone()["n"]
        total_countries = conn.execute("SELECT COUNT(DISTINCT country_iso3) FROM indicator_points").fetchone()[0]
        if total_countries and multi / total_countries < 0.5:
            gaps.append(
                f"only {multi}/{total_countries} countries have 2+ independent sources (cross-checking is limited)"
            )

        return {
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "available": True,
            "overall": {
                "score": overall_score,
                "grade": _grade(overall_score),
                "sources": len(sources),
                "points": int(points),
                "countries": int(total_countries),
                "multi_source_countries": int(multi),
            },
            "priority_countries": len(priority),
            "sources": sources,
            "gaps": gaps,
        }
    finally:
        conn.close()


def write_report(path: str, scorecard: dict | None = None) -> str:
    data = scorecard or build_scorecard()
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    return path


def format_scorecard(scorecard: dict) -> str:
    if not scorecard.get("available"):
        return "indicator scorecard: store unavailable"
    overall = scorecard.get("overall", {})
    lines = [
        f"DATA QUALITY SCORECARD · overall {overall.get('score', 0)} ({overall.get('grade', '?')}) "
        f"· {overall.get('sources', 0)} sources · {overall.get('points', 0)} points"
    ]
    for s in scorecard["sources"]:
        dup_txt = "n/a" if s.get("duplicates") is None else str(s["duplicates"])
        lines.append(
            f"  {s['source']:<10} {s['grade']} {s['score']:>5.1f}  "
            f"coverage {s['priority_covered']:>2}/{scorecard['priority_countries']} "
            f"({s['priority_coverage_pct']:>5.1f}%)  fresh {'yes' if s['fresh'] else 'NO'}  "
            f"valid {s['validity_pct']:>5.1f}%  dup {dup_txt:>3}  "
            f"tier-conflicts {s['tier_conflicts']:>2}"
        )
    for gap in scorecard.get("gaps", []):
        lines.append(f"  gap: {gap}")
    return "\n".join(lines)

"""Tests for the per-source data quality scorecard."""

import sqlite3


def _make_db(tmp_path, rows):
    db = tmp_path / "indicators.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE indicator_points (
                id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, indicator TEXT,
                country_iso3 TEXT, admin_pcode TEXT DEFAULT '', measure_type TEXT,
                value REAL, unit TEXT, source_tier TEXT, as_of_date TEXT,
                round TEXT DEFAULT '', value_text TEXT DEFAULT '', meta TEXT DEFAULT '{}'
            );
            """
        )
        for row in rows:
            conn.execute(
                "INSERT INTO indicator_points (source, indicator, country_iso3, measure_type, "
                "value, unit, source_tier, as_of_date, round) VALUES (?,?,?,?,?,?,?,?,?)",
                row,
            )
    return db


def test_scorecard_grades_sources_and_reports_gaps(tmp_path):
    from datasources.scorecard import build_scorecard

    db = _make_db(
        tmp_path,
        [
            # Good source: 3 priority countries, fresh, valid.
            ("fts", "funding", "AFG", "flow", 1.0, "USD", "tier_1_core", "2026-12-01", "1"),
            ("fts", "funding", "SDN", "flow", 2.0, "USD", "tier_1_core", "2026-12-01", "2"),
            ("fts", "funding", "SSD", "flow", 3.0, "USD", "tier_1_core", "2026-12-01", "3"),
            # Weak source: one country, old date, null value, duplicate key.
            ("hdx", "idps", "AFG", "stock", None, "", "tier_1_core", "2023-01-01", ""),
            ("hdx", "idps", "AFG", "stock", 10.0, "", "tier_1_core", "2023-01-01", ""),
        ],
    )
    card = build_scorecard(str(db), priority_countries=("AFG", "SDN", "SSD", "UKR"))
    assert card["available"] is True
    by_source = {s["source"]: s for s in card["sources"]}

    fts = by_source["fts"]
    assert fts["priority_covered"] == 3
    assert fts["priority_coverage_pct"] == 75.0
    assert fts["duplicates"] is None  # not applicable: the store's UNIQUE key
    assert fts["grade"] in ("A", "B")

    hdx = by_source["hdx"]
    assert hdx["priority_coverage_pct"] == 25.0
    assert hdx["duplicates"] is None  # not applicable (was a dead always-0 metric)
    assert hdx["validity_pct"] == 50.0
    assert hdx["fresh"] is False
    assert hdx["grade"] in ("C", "D")

    assert card["overall"]["sources"] == 2
    assert card["overall"]["multi_source_countries"] == 1
    assert any("hdx" in gap for gap in card["gaps"])
    assert any("2+ independent sources" in gap for gap in card["gaps"])


def test_scorecard_tier_conflicts_are_cross_source(tmp_path):
    """Conflicts must be found across sources, not within one source."""
    from datasources.scorecard import build_scorecard

    db = _make_db(
        tmp_path,
        [
            # Same (indicator, country, as_of) from two sources in different
            # tiers: a real cross-source conflict, invisible to a per-source
            # grouping (both rows here are single-source groups).
            ("idmc", "idps", "UKR", "stock", 1.0, "ind", "tier_1_core", "2026-01-31", ""),
            ("hdx", "idps", "UKR", "stock", 2.0, "ind", "tier_2_context", "2026-01-31", ""),
            # Untiered conflicting country for a third source (must stay 0).
            ("fts", "funding", "SDN", "flow", 9.0, "USD", "tier_1_core", "2026-02-28", ""),
        ],
    )
    card = build_scorecard(str(db), priority_countries=("UKR", "SDN"))
    by_source = {s["source"]: s for s in card["sources"]}
    assert by_source["idmc"]["tier_conflicts"] == 1
    assert by_source["hdx"]["tier_conflicts"] == 1  # both sides are attributed
    assert by_source["fts"]["tier_conflicts"] == 0


def test_scorecard_missing_date_fails_freshness(tmp_path):
    """Rows with no parseable as_of_date must not look fresh (100%)."""
    from datasources.scorecard import build_scorecard

    db = _make_db(
        tmp_path,
        [("hdx", "idps", "AFG", "stock", 10.0, "", "tier_1_core", "", "")],
    )
    card = build_scorecard(str(db), priority_countries=("AFG",))
    hdx = card["sources"][0]
    assert hdx["age_days"] is None
    assert hdx["fresh"] is False
    assert any("no parseable as_of_date" in gap for gap in card["gaps"])


def test_scorecard_handles_empty_store(tmp_path):
    from datasources.scorecard import build_scorecard

    db = tmp_path / "empty.db"
    db.write_text("")
    card = build_scorecard(str(db))
    assert card["available"] is False
    assert card["overall"]["grade"] == "D"


def test_scorecard_cli_exit_code(tmp_path, monkeypatch, capsys):
    import scripts.data_quality_scorecard as cli

    monkeypatch.setattr(
        cli, "build_scorecard", lambda: {"available": True, "overall": {"score": 40.0}, "sources": [], "gaps": []}
    )
    assert cli.main([]) == 1
    out = capsys.readouterr().out
    assert "DATA QUALITY" in out

    monkeypatch.setattr(
        cli, "build_scorecard", lambda: {"available": True, "overall": {"score": 90.0}, "sources": [], "gaps": []}
    )
    assert cli.main([]) == 0

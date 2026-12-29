"""
Tests for sightline_read.external_context: local coverage gaps and the
"Context from outside Sightline" SITREP slot.

Every test runs against a temporary SQLite corpus and a fixed `now`, so the
result never depends on the real clock or on the real reliefweb.db.
"""

import datetime as dt
import json
import sqlite3

import pytest

from sightline_read import corpus, external_context
from sightline_read.external_context import SECTION_NOTICE, SECTION_TITLE, build_slot, coverage_gaps

NOW = dt.date(2026, 12, 21)


def _report(title, date, source="OCHA", countries=("Sudan",), themes=("Health",)):
    return {"title": title, "date": date, "source": source, "countries": list(countries), "themes": list(themes)}


def _write_corpus(path, reports):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE reports (report_id INTEGER PRIMARY KEY, title TEXT, date TEXT, source TEXT, "
        "countries TEXT, themes TEXT)"
    )
    for idx, rep in enumerate(reports, start=1):
        conn.execute(
            "INSERT INTO reports (report_id, title, date, source, countries, themes) VALUES (?,?,?,?,?,?)",
            (idx, rep["title"], rep["date"], rep["source"], json.dumps(rep["countries"]), json.dumps(rep["themes"])),
        )
    conn.commit()
    conn.close()


@pytest.fixture()
def use_corpus(tmp_path, monkeypatch):
    """Point the read layer at a temporary corpus built from a list of reports."""

    def _use(reports, name="reliefweb.db"):
        path = tmp_path / name
        _write_corpus(path, reports)
        monkeypatch.setattr(corpus, "_DB_OVERRIDE", str(path))
        return path

    return _use


def _gap(gaps, topic):
    matches = [g for g in gaps if g["topic"] == topic]
    assert len(matches) == 1, (topic, gaps)
    return matches[0]


def _covered_sudan_reports():
    """Enough recent reports for every topic and for the last-72-hours check."""
    reports = []
    reports += [_report("Ceasefire talks resume", "2026-12-18T09:00:00", source="UN SG") for _ in range(5)]
    reports += [_report("Clashes near El Fasher", "2026-12-19", source="ACLED") for _ in range(5)]
    reports += [_report("Civilian casualties reported", "2026-12-19", source="OHCHR") for _ in range(5)]
    reports += [_report("Response dashboard: people reached", "2026-12-19") for _ in range(5)]
    return reports


def test_well_covered_country_has_no_gaps(use_corpus):
    use_corpus(_covered_sudan_reports())
    assert coverage_gaps(["Sudan"], country_name="Sudan", now=NOW) == []


def test_no_indexed_source_when_no_topic_matches(use_corpus):
    use_corpus([_report("Maternal health clinic opens", "2026-12-19") for _ in range(6)])
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    for topic in ("political_developments", "front_lines", "civilian_harm", "people_reached"):
        gap = _gap(gaps, topic)
        assert gap["reason"] == "no_indexed_source"
        assert gap["matching_reports"] == 0
        assert gap["newest_date"] is None
    assert not [g for g in gaps if g["topic"] == "last_72_hours"]


def test_stale_when_newest_match_is_older_than_30_days(use_corpus):
    use_corpus([_report("Ceasefire talks resume", "2026-09-01", source="UN SG") for _ in range(5)])
    gap = _gap(coverage_gaps(["Sudan"], country_name="Sudan", now=NOW), "political_developments")
    assert gap["reason"] == "stale"
    assert gap["matching_reports"] == 5
    assert gap["newest_date"] == "2026-09-01"


def test_thin_coverage_when_fewer_than_five_recent_matches(use_corpus):
    use_corpus([_report("Ceasefire talks resume", "2026-12-10", source="UN SG") for _ in range(4)])
    gap = _gap(coverage_gaps(["Sudan"], country_name="Sudan", now=NOW), "political_developments")
    assert gap["reason"] == "thin_coverage"
    assert gap["matching_reports"] == 4
    assert gap["newest_date"] == "2026-12-10"


def test_day_30_still_counts_as_recent(use_corpus):
    use_corpus([_report("Ceasefire talks resume", "2026-11-21", source="UN SG") for _ in range(5)])
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert not [g for g in gaps if g["topic"] == "political_developments"]


def test_undated_matches_count_as_matching_but_not_as_recent(use_corpus):
    use_corpus([_report("Ceasefire talks resume", "", source="UN SG")])
    gap = _gap(coverage_gaps(["Sudan"], country_name="Sudan", now=NOW), "political_developments")
    assert gap["reason"] == "thin_coverage"
    assert gap["matching_reports"] == 1
    assert gap["newest_date"] is None


def test_last_72_hours_thin_and_absent(use_corpus):
    use_corpus([_report("Maternal health clinic opens", "2026-12-19") for _ in range(2)])
    gap = _gap(coverage_gaps(["Sudan"], country_name="Sudan", now=NOW), "last_72_hours")
    assert gap["reason"] == "thin_coverage"
    assert gap["matching_reports"] == 2
    assert gap["newest_date"] == "2026-12-19"

    use_corpus([], name="empty.db")
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert _gap(gaps, "last_72_hours")["reason"] == "no_indexed_source"


def test_word_prefix_matches_political_topic(use_corpus):
    use_corpus([_report("Politically sensitive access talks", "2026-12-19", source="Other") for _ in range(5)])
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert not [g for g in gaps if g["topic"] == "political_developments"]


def test_apolitical_titles_do_not_match_political_topic(use_corpus):
    use_corpus([_report("Apolitical aid guidance", "2026-12-19", source="Other") for _ in range(5)])
    gap = _gap(coverage_gaps(["Sudan"], country_name="Sudan", now=NOW), "political_developments")
    assert gap["reason"] == "no_indexed_source"
    assert gap["matching_reports"] == 0


def test_publisher_matches_source_case_insensitively(use_corpus):
    use_corpus([_report("Maternal health clinic opens", "2026-12-19", source="acled") for _ in range(5)])
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert not [g for g in gaps if g["topic"] == "front_lines"]


def test_south_sudan_does_not_count_for_sudan(use_corpus):
    use_corpus(
        [_report("Ceasefire talks resume", "2026-12-18", source="UN SG", countries=("South Sudan",)) for _ in range(5)]
    )
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert _gap(gaps, "political_developments")["reason"] == "no_indexed_source"


def test_safety_and_security_theme_does_not_close_the_gap(use_corpus):
    use_corpus(
        [
            _report("Staff safety update", "2026-12-19", source="INGO Forum", themes=("Safety and Security",))
            for _ in range(5)
        ]
    )
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert _gap(gaps, "political_developments")["reason"] == "no_indexed_source"
    assert _gap(gaps, "front_lines")["reason"] == "no_indexed_source"


def test_drone_survey_does_not_count_as_front_line_coverage(use_corpus):
    use_corpus([_report("Drone survey of flood damage", "2026-12-19", source="OCHA") for _ in range(6)])
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert _gap(gaps, "front_lines")["reason"] == "no_indexed_source"


@pytest.mark.parametrize("title", ["Drone strike hits market", "Drone attack on convoy"])
def test_drone_strike_and_attack_count_as_front_line_coverage(use_corpus, title):
    use_corpus([_report(title, "2026-12-19", source="OCHA") for _ in range(5)])
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert not [g for g in gaps if g["topic"] == "front_lines"]


def test_unresolved_country_name_is_reported_as_such(use_corpus):
    use_corpus([_report("Sudan cholera update", "2026-12-19", countries=("Sudan",))])
    gaps = coverage_gaps(["XYZ"], country_name="", now=NOW)
    assert [g["topic"] for g in gaps] == [
        "political_developments",
        "front_lines",
        "civilian_harm",
        "people_reached",
        "last_72_hours",
    ]
    assert all(g["reason"] == "country_name_unresolved" for g in gaps)
    assert gaps[0]["suggested_queries"] == ["XYZ politics ceasefire negotiations sanctions December 2026"]


def test_unresolved_country_name_with_reports_uses_normal_reasons(use_corpus):
    use_corpus([_report("Maternal health clinic opens", "2026-12-19", countries=("Sudan",)) for _ in range(3)])
    gaps = coverage_gaps(["Sudan"], country_name="", now=NOW)
    assert _gap(gaps, "political_developments")["reason"] == "no_indexed_source"


def test_empty_sections_become_gaps(use_corpus):
    use_corpus(_covered_sudan_reports())
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW, empty_sections=("Hospital capacity",))
    gap = _gap(gaps, "Hospital capacity")
    assert gap["reason"] == "no_matching_passages"
    assert gap["matching_reports"] == 0
    assert gap["suggested_queries"] == ["Sudan Hospital capacity December 2026"]


def test_missing_database_file_is_corpus_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(corpus, "_DB_OVERRIDE", str(tmp_path / "missing.db"))
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert len(gaps) == 5
    for gap in gaps:
        assert gap["reason"] == "corpus_unavailable"
        assert gap["matching_reports"] is None
        assert gap["newest_date"] is None
    assert not (tmp_path / "missing.db").exists()


def test_missing_reports_table_is_corpus_unavailable(tmp_path, monkeypatch):
    path = tmp_path / "chunks_only.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE chunks (id INTEGER PRIMARY KEY, content TEXT)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(corpus, "_DB_OVERRIDE", str(path))
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert all(g["reason"] == "corpus_unavailable" and g["matching_reports"] is None for g in gaps)


def test_passed_connection_stays_open(use_corpus):
    path = use_corpus(_covered_sudan_reports())
    conn = sqlite3.connect(path)
    try:
        assert coverage_gaps(["Sudan"], country_name="Sudan", now=NOW, conn=conn) == []
        assert conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 20
    finally:
        conn.close()


def test_connection_opened_here_is_closed(use_corpus, monkeypatch):
    use_corpus(_covered_sudan_reports())
    opened = []
    real_connect = corpus.connect

    def spy(readonly=True):
        conn = real_connect(readonly=readonly)
        opened.append(conn)
        return conn

    monkeypatch.setattr(corpus, "connect", spy)
    coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


def test_gap_shape(use_corpus):
    use_corpus([_report("Maternal health clinic opens", "2026-12-19") for _ in range(6)])
    gap = _gap(coverage_gaps(["Sudan"], country_name="Sudan", now=NOW), "front_lines")
    assert set(gap) == {"topic", "reason", "matching_reports", "newest_date", "suggested_queries"}
    assert gap["suggested_queries"] == ["Sudan front lines fighting control December 2026"]


def test_build_slot_shape_with_gaps(use_corpus):
    use_corpus([_report("Maternal health clinic opens", "2026-12-19") for _ in range(6)])
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW, empty_sections=("Hospital capacity",))
    slot = build_slot(gaps)
    assert slot == {
        "required": True,
        "title": SECTION_TITLE,
        "notice": SECTION_NOTICE,
        "status": "not_searched",
        "status_line": "Search status: not_searched",
        "item_format": "- Claim [n]. | Publisher: NAME | Published: YYYY-MM-DD | URL: https://...",
        "allowed_statuses": ["searched", "searched_no_results", "not_searched"],
        "topics": [
            "political_developments",
            "front_lines",
            "civilian_harm",
            "people_reached",
            "Hospital capacity",
        ],
        "items": [],
    }


def test_build_slot_is_required_even_without_gaps():
    slot = build_slot([])
    assert slot["required"] is True
    assert slot["topics"] == []
    assert slot["items"] == []


def test_topic_rules_are_frozen_and_complete():
    keys = [rule.key for rule in external_context.TOPICS]
    assert keys == ["political_developments", "front_lines", "civilian_harm", "people_reached"]
    with pytest.raises(AttributeError):
        external_context.TOPICS[0].query = "changed"


def test_load_reports_returns_countries_and_themes(use_corpus):
    use_corpus([_report("Ceasefire talks resume", "2026-12-18", source="UN SG", themes=("Health", "Food"))])
    [report] = external_context.load_reports(["Sudan"], None)
    assert report.title == "Ceasefire talks resume"
    assert report.source == "UN SG"
    assert report.day == dt.date(2026, 12, 18)
    assert report.countries == ("Sudan",)
    assert report.themes == ("Health", "Food")


def test_load_reports_malformed_json_gives_empty_tuples(tmp_path, monkeypatch):
    path = tmp_path / "broken_fields.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE reports (report_id INTEGER PRIMARY KEY, title TEXT, date TEXT, source TEXT, "
        "countries TEXT, themes TEXT)"
    )
    conn.execute(
        "INSERT INTO reports (title, date, source, countries, themes) VALUES (?,?,?,?,?)",
        ("Clashes near El Fasher", "2026-12-19", "ACLED", '["Sudan"]', "{not json"),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(corpus, "_DB_OVERRIDE", str(path))
    [report] = external_context.load_reports(["Sudan"], None)
    assert report.themes == ()
    assert report.countries == ("Sudan",)


def test_malformed_themes_do_not_raise_in_coverage_gaps(tmp_path, monkeypatch):
    path = tmp_path / "bad_themes.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE reports (report_id INTEGER PRIMARY KEY, title TEXT, date TEXT, source TEXT, "
        "countries TEXT, themes TEXT)"
    )
    for _ in range(6):
        conn.execute(
            "INSERT INTO reports (title, date, source, countries, themes) VALUES (?,?,?,?,?)",
            ("Maternal health clinic opens", "2026-12-19", "OCHA", '["Sudan"]', "[oops"),
        )
    conn.commit()
    conn.close()
    monkeypatch.setattr(corpus, "_DB_OVERRIDE", str(path))
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert _gap(gaps, "front_lines")["reason"] == "no_indexed_source"


def test_passed_reports_give_identical_gaps_without_opening_a_connection(use_corpus, monkeypatch):
    use_corpus([_report("Maternal health clinic opens", "2026-12-19") for _ in range(6)])
    expected = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW)
    assert expected

    reports = external_context.load_reports(["Sudan"], None)

    def no_connect(readonly=True):
        raise AssertionError("coverage_gaps opened a connection although reports were passed")

    monkeypatch.setattr(corpus, "connect", no_connect)
    assert coverage_gaps(["Sudan"], country_name="Sudan", now=NOW, reports=reports) == expected


def test_passed_none_reports_mean_corpus_unavailable(use_corpus):
    use_corpus(_covered_sudan_reports())
    gaps = coverage_gaps(["Sudan"], country_name="Sudan", now=NOW, reports=None)
    assert len(gaps) == 5
    assert all(g["reason"] == "corpus_unavailable" and g["matching_reports"] is None for g in gaps)

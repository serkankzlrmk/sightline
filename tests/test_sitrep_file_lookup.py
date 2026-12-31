"""Bulletins and country summaries find the SITREP file of the right country."""

from __future__ import annotations

import json
import os
import sys
import types

import pytest

from sightline_read.reports import sitrep_files_for
from sitrep import country_summary, weekly_bulletin

FILES = [
    "Sudan_Sudan_report.json",
    "South Sudan_South Sudan_report.json",
    "Syria_Syria_report.json",
    "DR Congo_Goma_report.json",
    "Côte d'Ivoire_Floods_report.json",
    "Central_African_Republic_Bangui_report.json",
    "Sudan_Sudan_chunks_raw.json",
]


@pytest.fixture
def reports_dir(tmp_path):
    directory = tmp_path / "reports"
    directory.mkdir()
    for age, name in enumerate(FILES):
        (directory / name).write_text("{}", encoding="utf-8")
        os.utime(directory / name, (1_000_000 - age, 1_000_000 - age))
    return directory


@pytest.mark.parametrize(
    ("country", "expected"),
    [
        ("South Sudan", ["South Sudan_South Sudan_report.json"]),
        ("Sudan", ["Sudan_Sudan_report.json"]),
        ("Syrian Arab Republic", ["Syria_Syria_report.json"]),
        ("Democratic Republic of the Congo", ["DR Congo_Goma_report.json"]),
        ("Congo", []),
        ("Côte d'Ivoire", ["Côte d'Ivoire_Floods_report.json"]),
        ("Central African Republic", ["Central_African_Republic_Bangui_report.json"]),
        ("Goma", []),
        ("", []),
    ],
)
def test_files_match_the_whole_country_name(reports_dir, country, expected):
    assert sitrep_files_for(country, reports_dir) == expected


def test_newest_file_comes_first_and_a_missing_folder_is_empty(reports_dir):
    (reports_dir / "South Sudan_Floods_report.json").write_text("{}", encoding="utf-8")
    assert sitrep_files_for("South Sudan", reports_dir) == [
        "South Sudan_Floods_report.json",
        "South Sudan_South Sudan_report.json",
    ]
    assert sitrep_files_for("South Sudan", reports_dir / "missing") == []


def test_bulletin_links_the_sitrep_of_each_country(reports_dir, tmp_path, monkeypatch):
    report = {"title": "T", "url": "https://example.org/r", "date": "2026-12-20", "source": "S", "themes": "Health"}
    fetched = {
        "grouped": {name: [report] for name in ("South Sudan", "Sudan", "Chad")},
        "actual_date_from": "2026-12-15",
        "actual_date_to": "2026-12-21",
        "date_fallback": False,
    }
    hdx = types.SimpleNamespace(fetch_hdx_context=lambda country: None, format_hdx_for_bulletin=dict)
    monkeypatch.setitem(sys.modules, "hdx_enrichment", hdx)
    monkeypatch.setattr(weekly_bulletin, "fetch_reports_by_date_range", lambda *a: fetched)
    monkeypatch.setattr(weekly_bulletin, "OUTPUT_REPORTS_DIR", reports_dir)
    monkeypatch.setattr(weekly_bulletin, "BULLETINS_DIR", tmp_path)

    path = weekly_bulletin.generate_weekly_bulletin("2026-12-15", "2026-12-21", skip_llm=True)
    crises = json.loads(path.read_text(encoding="utf-8"))["crises"]
    assert {c["country"]: (c["has_sitrep"], c["sitrep_file"]) for c in crises} == {
        "South Sudan": (True, "South Sudan_South Sudan_report.json"),
        "Sudan": (True, "Sudan_Sudan_report.json"),
        "Chad": (False, None),
    }


def test_country_summary_lists_only_its_own_sitreps(reports_dir, tmp_path, monkeypatch):
    from tests.test_country_summary_local_only import _StubDB

    monkeypatch.setattr(country_summary, "_get_db", lambda: _StubDB())
    monkeypatch.setattr(country_summary, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(country_summary, "COUNTRY_SUMMARY_DIR", tmp_path / "summaries")
    monkeypatch.setattr("sightline_read.indicators.current_funding", lambda *a, **k: [])
    monkeypatch.setattr("datasources.hazards.get_active_hazards", lambda **k: [])

    for country, expected in (
        ("Sudan", ["Sudan_Sudan_report.json"]),
        ("South Sudan", ["South Sudan_South Sudan_report.json"]),
    ):
        summary = country_summary.generate_country_summary(country, local_only=True)
        assert (summary["has_sitrep"], summary["sitrep_reports"]) == (True, expected)

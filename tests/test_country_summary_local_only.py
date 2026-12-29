"""Local-only country summaries: no upstream calls, no artifact write."""

from __future__ import annotations

import json
import time

import pytest

from sitrep import country_summary as cs


class _StubDB:
    def get_date_range(self, country):
        return {"min_date": "2026-11-01", "max_date": "2026-12-19", "count": 12}

    def get_reports_by_country(self, country, limit=100):
        return [
            {"report_id": i, "title": f"Report {i}", "source": "OCHA", "date": "2026-12-01", "theme": "Food"}
            for i in range(12)
        ]


@pytest.fixture
def summary_env(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "_get_db", lambda: _StubDB())
    monkeypatch.setattr(cs, "COUNTRY_SUMMARY_DIR", tmp_path)

    def _boom(*a, **k):
        raise AssertionError("upstream call in local-only mode")

    monkeypatch.setattr(cs, "_fetch_hdx_data", _boom)
    monkeypatch.setattr("sightline_read.indicators.current_funding", lambda *a, **k: [])
    monkeypatch.setattr(cs, "_fetch_gdacs_alerts", _boom)
    monkeypatch.setattr(cs, "_fetch_worldbank_profile", _boom)
    monkeypatch.setattr(
        "datasources.hazards.get_active_hazards",
        lambda **k: [
            {
                "hazard_type": "FL",
                "severity": "Orange",
                "title": "Flood in Sudan",
                "event_date": "2026-12-18",
                "expires_at": "",
            }
        ],
    )
    return tmp_path


def test_local_only_reads_hazard_store_and_skips_upstream(summary_env):
    out = cs.generate_country_summary("Sudan", local_only=True)
    assert out is not None
    assert out["gdacs_alerts"] == [
        {
            "event_type": "FL",
            "alert_level": "Orange",
            "title": "Flood in Sudan",
            "severity": "Orange",
            "from_date": "2026-12-18",
            "to_date": "",
        }
    ]
    assert out["hdx_data"] == {} and out["worldbank_indicators"] == {}
    assert not list(summary_env.iterdir()), "local-only mode must not write the artifact"


def test_local_only_reuses_fresh_cached_figures(summary_env):
    now = time.time()
    (summary_env / f"{cs.safe_filename('Sudan')}.json").write_text(
        json.dumps(
            {
                "hdx_data": {"key_figures": [{"label": "IDPs", "value": "9M"}]},
                "hdx_fetched_at": now - 60,
                "worldbank_indicators": {"population": {"value": 1}},
                "worldbank_fetched_at": now - cs.EXTERNAL_DATA_TTL - 60,
            }
        ),
        encoding="utf-8",
    )
    out = cs.generate_country_summary("Sudan", local_only=True)
    assert out["hdx_key_figures"] == [{"label": "IDPs", "value": "9M"}]
    assert out["worldbank_indicators"] == {}, "expired World Bank cache must not be reused"

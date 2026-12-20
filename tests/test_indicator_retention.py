"""Rolling retention for indicator_points (datasources.indicators.purge_old_points)."""

from __future__ import annotations

from datetime import date

import pytest

from datasources import indicators as ind

TODAY = date(2026, 12, 13)


@pytest.fixture
def store(tmp_path):
    ind.configure(str(tmp_path / "indicators.db"))
    yield
    ind.configure("")


def _point(as_of: str, indicator: str = "unhcr_idps", country: str = "SDN", value: float = 1.0):
    return ind.IndicatorPoint(source="unhcr", indicator=indicator, country_iso3=country, value=value, as_of_date=as_of)


def _dates() -> list[str]:
    conn = ind.connect()
    try:
        rows = conn.execute(
            "SELECT indicator, country_iso3, as_of_date FROM indicator_points ORDER BY 1, 2, 3"
        ).fetchall()
    finally:
        conn.close()
    return [f"{r[0]}|{r[1]}|{r[2]}" for r in rows]


def test_old_points_with_a_newer_reading_are_deleted(store):
    ind.store_points([_point("2025-01-01"), _point("2025-06-01"), _point("2026-11-01")])
    result = ind.purge_old_points(days=365, today=TODAY)
    assert result["deleted"] == 2
    assert result["cutoff"] == "2025-12-13"
    assert _dates() == ["unhcr_idps|SDN|2026-11-01"]


def test_latest_reading_is_kept_even_when_older_than_cutoff(store):
    ind.store_points([_point("2023-12-31"), _point("2024-12-31"), _point("2024-12-31", indicator="unhcr_stateless")])
    result = ind.purge_old_points(days=365, today=TODAY)
    assert result["deleted"] == 1
    assert result["kept_latest_older_than_cutoff"] == 2
    assert _dates() == ["unhcr_idps|SDN|2024-12-31", "unhcr_stateless|SDN|2024-12-31"]


def test_series_are_independent_per_country(store):
    ind.store_points([_point("2025-01-01", country="SDN"), _point("2026-11-01", country="YEM")])
    assert ind.purge_old_points(days=365, today=TODAY)["deleted"] == 0
    assert len(_dates()) == 2


def test_dry_run_changes_nothing(store):
    ind.store_points([_point("2025-01-01"), _point("2026-11-01")])
    result = ind.purge_old_points(days=365, today=TODAY, dry_run=True)
    assert result["deleted"] == 1
    assert result["kept_latest_older_than_cutoff"] == 0
    assert len(_dates()) == 2


def test_zero_days_disables_purge(store, monkeypatch):
    ind.store_points([_point("2020-01-01"), _point("2026-11-01")])
    monkeypatch.setenv("INDICATOR_RETENTION_DAYS", "0")
    assert ind.purge_old_points(today=TODAY)["enabled"] is False
    assert len(_dates()) == 2


def test_retention_days_env(monkeypatch):
    monkeypatch.delenv("INDICATOR_RETENTION_DAYS", raising=False)
    assert ind.retention_days() == 365
    monkeypatch.setenv("INDICATOR_RETENTION_DAYS", "200")
    assert ind.retention_days() == 200
    monkeypatch.setenv("INDICATOR_RETENTION_DAYS", "abc")
    assert ind.retention_days() == 365


def test_cli_purge(store, capsys):
    ind.store_points([_point("2020-01-01"), _point("2026-11-01")])
    assert ind.main(["--purge", "--days", "365"]) == 0
    assert '"deleted": 1' in capsys.readouterr().out


def test_scheduler_runs_indicator_purge_after_sources():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "scripts" / "daily_scheduler.sh").read_text()
    purge = text.index("python -m datasources.indicators --purge || indicator_purge_rc=$?")
    assert purge > text.index("python -m datasources.scheduler run-due --wait")
    assert purge < text.index("if python scripts/daily_ingest.py --no-purge; then")

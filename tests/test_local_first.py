"""Local-first resolver (sightline_read/local_first.py)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from datasources import indicators
from sightline_read import local_first

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path):
    indicators.configure(str(tmp_path / "ind.db"))
    yield
    indicators.configure("")


def _seed(indicator, age, *, source="hdx", country="SDN", value=1000.0):
    indicators.store_points(
        [
            indicators.IndicatorPoint(
                source=source,
                indicator=indicator,
                country_iso3=country,
                value=value,
                unit="persons",
                as_of_date="2026-11-30",
            )
        ]
    )
    conn = indicators.connect()
    try:
        conn.execute(
            "UPDATE indicator_points SET fetched_at=? WHERE indicator=? AND country_iso3=?",
            ((NOW - age).isoformat(timespec="seconds"), indicator, country),
        )
        conn.commit()
    finally:
        conn.close()


def test_enabled_parsing(monkeypatch):
    for raw, tool, expected in [
        ("", "hdx_get_idps", False),
        ("off", "hdx_get_idps", False),
        ("0", "hdx_get_idps", False),
        ("ALL", "idmc_displacement", True),
        ("1", "hdx_get_refugees", True),
        ("hdx_get_idps, idmc_displacement", "idmc_displacement", True),
        ("hdx_get_idps, idmc_displacement", "hdx_get_refugees", False),
    ]:
        monkeypatch.setenv("LOCAL_FIRST_TOOLS", raw)
        assert local_first.enabled(tool) is expected


def test_enabled_unset(monkeypatch):
    monkeypatch.delenv("LOCAL_FIRST_TOOLS", raising=False)
    assert local_first.enabled("hdx_get_idps") is False


def test_resolve_local_fresh(store):
    _seed("hdx_idps_total", timedelta(days=1))
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert r["served_from"] == "local" and r["freshness"]["age_s"] == 86400
    (p,) = r["points"]
    assert p["indicator"] == "hdx_idps_total" and p["source_url"].startswith("https://")
    assert set(p["reference_period"]) == {"start", "end"}


def test_resolve_local_stale_warns(store):
    _seed("hdx_idps_total", timedelta(days=8))
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert r["served_from"] == "local_stale" and "168 h freshness target" in r["warnings"][0]


def test_resolve_past_hard_max_is_none(store):
    _seed("hdx_idps_total", timedelta(days=31))
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert r["served_from"] == "none" and r["points"] == []


def test_resolve_no_points_is_none(store):
    _seed("hdx_idps_total", timedelta(days=1))
    assert local_first.resolve("ipc.phase3plus", "SDN", now=NOW)["served_from"] == "none"


def test_resolve_normalises_and_rejects_bad_codes(store):
    _seed("hdx_idps_total", timedelta(days=1))
    assert local_first.resolve("hdx.idps", " sdn ", now=NOW)["country_iso3"] == "SDN"
    assert local_first.resolve("hdx.idps", "XX", now=NOW)["served_from"] == "none"


def test_age_uses_newest_fetch(store):
    _seed("hdx_idps_total", timedelta(hours=1))
    _seed("hdx_returnees_total", timedelta(days=40))
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert r["served_from"] == "local" and r["freshness"]["age_s"] == 3600
    assert len({p["fetched_at"] for p in r["points"]}) == 2


def test_other_datasets_and_countries_excluded(store):
    _seed("hdx_idps_total", timedelta(days=1))
    _seed("hdx_refugees_hosted", timedelta(days=1))
    _seed("hdx_idps_total", timedelta(days=1), country="TCD")
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert [p["indicator"] for p in r["points"]] == ["hdx_idps_total"]


def test_unknown_dataset_raises():
    with pytest.raises(ValueError):
        local_first.resolve("nope", "SDN")


def test_local_payload_shape(store):
    _seed("hdx_idps_total", timedelta(days=1))
    body = local_first.local_payload(
        local_first.resolve("hdx.idps", "SDN", now=NOW), tool="hdx_get_idps", detail_hint=True
    )
    assert body.startswith('{"served_from":') and "detail=true" in body
    assert list(json.loads(body)) == [
        "served_from",
        "tool",
        "scope",
        "country_iso3",
        "dataset",
        "points",
        "freshness",
        "warnings",
        "note",
    ]
    no_hint = local_first.local_payload(
        local_first.resolve("hdx.idps", "SDN", now=NOW), tool="hdx_get_idps", detail_hint=False
    )
    assert "detail=true" not in no_hint

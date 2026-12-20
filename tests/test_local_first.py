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


def _seed(indicator, age, *, source="hdx", country="SDN", value=1000.0, as_of="2026-11-30", round_=""):
    indicators.store_points(
        [
            indicators.IndicatorPoint(
                source=source,
                indicator=indicator,
                country_iso3=country,
                value=value,
                unit="persons",
                as_of_date=as_of,
                round=round_,
            )
        ]
    )
    conn = indicators.connect()
    try:
        conn.execute(
            "UPDATE indicator_points SET fetched_at=? WHERE indicator=? AND country_iso3=? AND as_of_date=?",
            ((NOW - age).isoformat(timespec="seconds"), indicator, country, as_of),
        )
        conn.commit()
    finally:
        conn.close()


def test_enabled_parsing(monkeypatch):
    for raw, tool, expected in [
        ("", "hdx_get_idps", True),
        ("false", "hdx_get_idps", False),
        ("off", "hdx_get_idps", False),
        ("0", "hdx_get_idps", False),
        ("ALL", "idmc_displacement", True),
        ("1", "hdx_get_refugees", True),
        ("hdx_get_idps, idmc_displacement", "idmc_displacement", True),
        ("hdx_get_idps, idmc_displacement", "hdx_get_refugees", False),
    ]:
        monkeypatch.setenv("LOCAL_FIRST_TOOLS", raw)
        assert local_first.enabled(tool) is expected


def test_enabled_unset_defaults_on(monkeypatch):
    monkeypatch.delenv("LOCAL_FIRST_TOOLS", raising=False)
    assert local_first.enabled("hdx_get_idps") is True
    assert local_first.enabled("search_sitreps") is False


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
    _seed("hdx_returnees_total", timedelta(days=5))
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert r["served_from"] == "local" and r["freshness"]["age_s"] == 3600
    assert len({p["fetched_at"] for p in r["points"]}) == 2


def test_point_past_its_hard_max_is_dropped_with_warning(store):
    # An indicator that stopped updating (e.g. zero values skipped at ingest) must not ride along
    # with a fresh sibling: past the source's hard max (30 d for HDX) it is dropped and named.
    _seed("hdx_idps_total", timedelta(hours=1))
    _seed("hdx_returnees_total", timedelta(days=40))
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert r["served_from"] == "local"
    assert [p["indicator"] for p in r["points"]] == ["hdx_idps_total"]
    assert any("hdx_returnees_total" in w for w in r["warnings"])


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


def test_superseded_rounds_collapse_to_newest_as_of(store):
    _seed("ipc_phase3_plus_population", timedelta(days=1), source="ipc_hapi", value=1.0, as_of="2024-06-30", round_="a")
    _seed("ipc_phase3_plus_population", timedelta(days=2), source="ipc_hapi", value=2.0, as_of="2026-02-28", round_="b")
    r = local_first.resolve("ipc.phase3plus", "SDN", now=NOW)
    (p,) = r["points"]
    assert p["value"] == 2.0 and p["as_of_date"] == "2026-02-28"
    assert r["freshness"]["age_s"] == 2 * 86400


def test_unknown_point_source_is_none(store, monkeypatch):
    _seed("hdx_idps_total", timedelta(days=1))
    real = local_first.get_source
    calls = []

    def fake(key):
        calls.append(key)
        return real(key) if len(calls) == 1 else None  # first call: dataset fallback; then the point source

    monkeypatch.setattr(local_first, "get_source", fake)
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert r["served_from"] == "none" and r["points"] == []


def test_naive_now_is_utc(store):
    _seed("hdx_idps_total", timedelta(days=1))
    r = local_first.resolve("hdx.idps", "SDN", now=NOW.replace(tzinfo=None))
    assert r["freshness"]["age_s"] == 86400


def test_resolve_idmc_dataset(store):
    _seed("idmc_idps_conflict", timedelta(days=1), source="idmc")
    _seed("idmc_idps_disaster", timedelta(days=1), source="idmc")
    r = local_first.resolve("idmc.displacement", "SDN", now=NOW)
    assert r["served_from"] == "local" and len(r["points"]) == 2


class _FrozenDatetime(datetime):
    """Pins ``datetime.now`` in local_first to NOW (try_local takes no clock)."""

    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


def test_try_local_serves_and_respects_flag(store, monkeypatch):
    monkeypatch.setattr(local_first, "datetime", _FrozenDatetime)
    _seed("hdx_idps_total", timedelta(minutes=1), as_of="2026-12-08")
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "0")
    assert local_first.try_local("hdx_get_idps", "hdx.idps", "SDN", detail_hint=True) is None
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "hdx_get_idps")
    out = json.loads(local_first.try_local("hdx_get_idps", "hdx.idps", "sdn", detail_hint=True))
    assert out["served_from"] == "local" and out["tool"] == "hdx_get_idps"
    assert local_first.try_local("hdx_get_refugees", "hdx.refugees", "SDN", detail_hint=True) is None
    assert local_first.try_local("hdx_get_idps", "hdx.idps", "", detail_hint=True) is None
    assert local_first.try_local("hdx_get_idps", "hdx.idps", "SDN", detail_hint=True, accept=lambda r: False) is None


def test_try_local_swallows_errors(store, monkeypatch):
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    monkeypatch.setattr(local_first, "resolve", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))
    assert local_first.try_local("hdx_get_idps", "hdx.idps", "SDN", detail_hint=True) is None


def test_enabled_warns_once_on_unknown_values(monkeypatch, caplog):
    monkeypatch.setattr(local_first, "_warned_values", set())
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "hdx_get_idp")
    with caplog.at_level("WARNING", logger="sightline_read.local_first"):
        assert local_first.enabled("hdx_get_idps") is False
        assert local_first.enabled("hdx_get_idps") is False
    warnings = [r for r in caplog.records if "unrecognised" in r.getMessage()]
    assert len(warnings) == 1 and "hdx_get_idp" in warnings[0].getMessage()


def test_known_values_do_not_warn(monkeypatch, caplog):
    monkeypatch.setattr(local_first, "_warned_values", set())
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "hdx_get_idps,idmc_displacement")
    with caplog.at_level("WARNING", logger="sightline_read.local_first"):
        assert local_first.enabled("hdx_get_idps") is True
    assert not [r for r in caplog.records if "unrecognised" in r.getMessage()]


def test_unavailable_fallback_serves_stored_totals_even_with_flag_off(store, monkeypatch):
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "0")
    _seed("hdx_idps_total", timedelta(minutes=1), as_of="2026-12-08")
    out = json.loads(local_first.unavailable_fallback("hdx_get_idps", {"country_code": "SDN"}))
    assert out["served_from"] in ("local", "local_stale") and out["points"]
    assert "temporarily unavailable" in out["note"]
    assert local_first.unavailable_fallback("hdx_get_idps", {"country_code": "YEM"}) is None
    assert local_first.unavailable_fallback("search_sitreps", {"query": "x"}) is None

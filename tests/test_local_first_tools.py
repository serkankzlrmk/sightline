"""Chat tools served local-first behind LOCAL_FIRST_TOOLS (no network, isolated indicators DB)."""

import json
from datetime import UTC, datetime

import pytest

from datasources import indicators
from reliefweb_api import hdx_tools, idmc_tools, unhcr_population_tools
from sightline_read import local_first


@pytest.fixture
def store(tmp_path):
    indicators.configure(str(tmp_path / "ind.db"))
    yield
    indicators.configure("")


def _seed(indicator, source, as_of, country="SDN"):
    indicators.store_points(
        [
            indicators.IndicatorPoint(
                source=source,
                indicator=indicator,
                country_iso3=country,
                value=1000.0,
                unit="persons",
                as_of_date=as_of,
            )
        ]
    )
    conn = indicators.connect()
    try:  # fresh on the sync clock regardless of when the test runs
        conn.execute("UPDATE indicator_points SET fetched_at=?", (datetime.now(UTC).isoformat(timespec="seconds"),))
        conn.commit()
    finally:
        conn.close()


class _Result:
    def to_dict(self):
        return {"live": True}


class _HdxStub:
    def __init__(self):
        self.calls = []

    def get_idps_sync(self, **kw):
        self.calls.append("idps")
        return _Result()

    def get_refugees_sync(self, **kw):
        self.calls.append("refugees")
        return _Result()

    def get_food_security_sync(self, **kw):
        self.calls.append("food_security")
        return _Result()


class _LiveClient:
    def __init__(self):
        self.calls = []

    def population(self, **kw):
        self.calls.append(kw)
        return {
            "ok": True,
            "items": [{"coo_iso": "SDN", "year": kw["year"], "refugees": 5}],
            "source": "s",
            "tier": "tier_1_core",
            "note": "n",
        }

    def fetch_rows(self):
        self.calls.append("rows")
        return {"ok": True, "rows": []}


@pytest.fixture
def hdx_stub(monkeypatch):
    stub = _HdxStub()
    monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: stub)
    return stub


@pytest.fixture
def unhcr_stub(monkeypatch):
    stub = _LiveClient()
    monkeypatch.setattr(unhcr_population_tools, "get_unhcr_population_client", lambda: stub)
    return stub


@pytest.fixture
def idmc_stub(monkeypatch):
    stub = _LiveClient()
    monkeypatch.setattr(idmc_tools, "get_idmc_client", lambda: stub)
    return stub


def test_flag_off_keeps_live_path(store, monkeypatch, hdx_stub):
    _seed("hdx_idps_total", "hdx", "2026-11-30")
    monkeypatch.delenv("LOCAL_FIRST_TOOLS", raising=False)
    out = hdx_tools.hdx_get_idps.invoke({"country_code": "SDN"})
    assert hdx_stub.calls == ["idps"] and "served_from" not in out


def test_flag_on_serves_local_without_live_call(store, monkeypatch, hdx_stub):
    _seed("hdx_idps_total", "hdx", "2026-11-30")
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "hdx_get_idps")
    raw = hdx_tools.hdx_get_idps.invoke({"country_code": "sdn"})
    out = json.loads(raw)
    assert out["served_from"] == "local" and hdx_stub.calls == []
    assert raw.startswith('{"served_from"') and "detail=true" in out["note"]


def test_flag_lists_only_named_tools(store, monkeypatch, hdx_stub):
    _seed("hdx_idps_total", "hdx", "2026-11-30")
    _seed("hdx_refugees_hosted", "hdx", "2026-11-30")
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "hdx_get_idps")
    hdx_tools.hdx_get_refugees.invoke({"country_code": "SDN"})
    assert hdx_stub.calls == ["refugees"]


def test_detail_true_goes_live(store, monkeypatch, hdx_stub):
    _seed("hdx_idps_total", "hdx", "2026-11-30")
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    hdx_tools.hdx_get_idps.invoke({"country_code": "SDN", "detail": True})
    assert hdx_stub.calls == ["idps"]


def test_no_local_data_goes_live(store, monkeypatch, hdx_stub):
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    hdx_tools.hdx_get_ipc_phases.invoke({"country_code": "SDN"})
    assert hdx_stub.calls == ["food_security"]


def test_ipc_and_refugees_serve_local(store, monkeypatch, hdx_stub):
    _seed("ipc_phase3_plus_population", "ipc_hapi", "2026-11-30")
    _seed("hdx_refugees_hosted", "hdx", "2026-11-30")
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    assert json.loads(hdx_tools.hdx_get_ipc_phases.invoke({"country_code": "SDN"}))["served_from"] == "local"
    assert json.loads(hdx_tools.hdx_get_refugees.invoke({"country_code": "SDN"}))["served_from"] == "local"
    assert hdx_stub.calls == []


def test_resolver_error_falls_back_to_live(store, monkeypatch, hdx_stub):
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    monkeypatch.setattr(local_first, "resolve", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))
    hdx_tools.hdx_get_idps.invoke({"country_code": "SDN"})
    assert hdx_stub.calls == ["idps"]


def test_unhcr_year_rule(store, monkeypatch, unhcr_stub):
    _seed("unhcr_refugees_origin", "unhcr_population", "2025-12-31")
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    assert json.loads(unhcr_population_tools.unhcr_population.invoke({"iso3": "SDN"}))["served_from"] == "local"
    assert (
        json.loads(unhcr_population_tools.unhcr_population.invoke({"iso3": "SDN", "year": 2025}))["served_from"]
        == "local"
    )
    assert unhcr_stub.calls == []
    unhcr_population_tools.unhcr_population.invoke({"iso3": "SDN", "year": 2023})
    assert unhcr_stub.calls  # older year -> live


def test_unhcr_empty_iso3_stays_live(store, monkeypatch, unhcr_stub):
    _seed("unhcr_refugees_origin", "unhcr_population", "2025-12-31")
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    unhcr_population_tools.unhcr_population.invoke({"iso3": ""})
    assert unhcr_stub.calls


def test_idmc_serves_local_and_global_stays_live(store, monkeypatch, idmc_stub):
    _seed("idmc_idps_conflict", "idmc", "2025-12-31")
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    out = json.loads(idmc_tools.idmc_displacement.invoke({"iso3": "SDN"}))
    assert out["served_from"] == "local" and idmc_stub.calls == []
    idmc_tools.idmc_displacement.invoke({"iso3": ""})
    assert idmc_stub.calls

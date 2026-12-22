"""WFP prices served from our own DB: bounded HAPI reads, local store, per-tool timing."""

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from datasources import indicators, wfp_markets
from reliefweb_api import hdx_tools, wfp_prices


@pytest.fixture()
def store(tmp_path):
    indicators.configure(str(tmp_path / "indicators.db"))
    yield
    indicators.configure("")


def _row(market, price, end, commodity="Wheat flour"):
    return {
        "market_name": market,
        "commodity_name": commodity,
        "commodity_category": "cereals and tubers",
        "currency_code": "SYP",
        "unit": "KG",
        "price_type": "Retail",
        "price_flag": "actual",
        "price": price,
        "reference_period_start": end[:8] + "01",
        "reference_period_end": end,
    }


# ── Bounded HAPI reads ──────────────────────────────────────────────────────


def test_fetch_page_sends_the_date_window():
    seen = {}

    class Client:
        def get_food_prices_sync(self, **params):
            seen.update(params)
            return SimpleNamespace(success=True, data={"data": []})

    wfp_prices.fetch_page(Client(), "SYR", 0, start_date="2026-06-16")
    assert seen == {"location_code": "SYR", "limit": wfp_prices.PAGE_SIZE, "start_date": "2026-06-16"}


def test_window_start_counts_back_from_today():
    assert wfp_prices.window_start(180, today=date(2026, 12, 13)) == "2026-06-16"


def test_all_rows_stops_at_the_page_cap(monkeypatch):
    monkeypatch.setattr(wfp_prices, "PAGE_SIZE", 2)
    calls = []

    def read_page(offset):
        calls.append(offset)
        return {"ok": True, "data": [_row("M", 1, "2026-11-30")] * 2, "status_code": "200"}

    result = wfp_prices.all_rows(read_page, max_pages=3)
    assert calls == [0, 2, 4]
    assert result["ok"] is False and result["error_class"] == "too_large"


def test_latest_rows_keeps_newest_period_and_commodity_filter():
    rows = [_row("A", 1, "2026-10-31"), _row("A", 2, "2026-11-30"), _row("B", 3, "2026-11-30", "Rice")]
    assert [r["price"] for r in wfp_prices.latest_rows(rows)] == [2, 3]
    assert [r["price"] for r in wfp_prices.latest_rows(rows, "rice")] == [3]


# ── Local store ─────────────────────────────────────────────────────────────


def test_replace_country_stores_and_reads_back(store):
    stored = wfp_markets.replace_country("syr", [_row("Aleppo", 9500, "2026-11-30"), {"price": None}])
    assert stored == 1
    got = wfp_markets.country_rows("SYR")
    assert got and [r["market_name"] for r in got["rows"]] == ["Aleppo"]


def test_empty_fetch_keeps_last_good_rows(store):
    wfp_markets.replace_country("SYR", [_row("Aleppo", 9500, "2026-11-30")])
    assert wfp_markets.replace_country("SYR", []) == 0
    assert wfp_markets.country_rows("SYR")["rows"][0]["price"] == 9500


def test_stale_store_is_ignored(store):
    old = (datetime.now(UTC) - timedelta(days=30)).isoformat(timespec="seconds")
    wfp_markets.replace_country("SYR", [_row("Aleppo", 9500, "2026-11-30")], fetched_at=old)
    assert wfp_markets.country_rows("SYR", max_age_days=14) is None


def test_purge_drops_rows_older_than_twelve_months(store):
    wfp_markets.replace_country("SYR", [_row("Aleppo", 1, "2025-10-31"), _row("Aleppo", 2, "2026-11-30")])
    assert wfp_markets.purge(today=date(2026, 12, 13)) == 1
    assert [r["price"] for r in wfp_markets.country_rows("SYR")["rows"]] == [2]


def test_chat_tool_answers_from_local_store_without_calling_hdx(store, monkeypatch):
    wfp_markets.replace_country(
        "SYR", [_row("Aleppo", 9000, "2026-11-30"), _row("Homs", 11000, "2026-11-30"), _row("Homs", 1, "2026-10-31")]
    )

    def no_hdx():
        raise AssertionError("HDX must not be called when the local store is fresh")

    monkeypatch.setattr(hdx_tools, "get_hdx_client", no_hdx)
    out = json.loads(hdx_tools.hdx_get_wfp_food_prices.invoke({"country_code": "syr"}))
    assert out["served_from"] == "local"
    assert out["latest_period_end"] == "2026-11-30"
    assert out["series_summary"][0]["median_price"] == 10000
    assert out["series_summary"][0]["markets_reporting"] == 2


def test_chat_tool_live_fallback_is_windowed_and_capped(store, monkeypatch):
    seen = []

    class Client:
        def get_food_prices_sync(self, **params):
            seen.append(params)
            return SimpleNamespace(success=True, data={"data": [_row("Aleppo", 9000, "2026-11-30")]})

    monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: Client())
    out = json.loads(hdx_tools.hdx_get_wfp_food_prices.invoke({"country_code": "SYR"}))
    assert out["served_from"] == "live"
    assert len(seen) == 1 and seen[0]["start_date"] == wfp_prices.window_start(wfp_prices.LIVE_WINDOW_DAYS)


# ── Ingest isolates per-country failures ────────────────────────────────────


def test_ingest_skips_a_failing_country_and_keeps_the_others(store):
    from datasources import freshness, ingest, source_runs

    class Client:
        def get_food_prices_sync(self, location_code=None, **_kw):
            if location_code == "TCD":
                return SimpleNamespace(success=False, status_code=500, error="HTTP 500: Internal Server Error")
            return SimpleNamespace(success=True, data={"data": [_row(f"{location_code}-M", 100, "2026-11-30")]})

    run = ingest.run_wfp_prices_source(
        countries=("SYR", "TCD", "YEM"), scheduled_for="2026-12-13", client=Client(), max_attempts=1
    )
    assert run["status"] == source_runs.STATUS_PARTIAL
    assert run["failed_countries"] == ["TCD"]
    assert run["accepted"] == 2
    assert wfp_markets.country_rows("SYR") and wfp_markets.country_rows("YEM")
    assert wfp_markets.country_rows("TCD") is None
    saved = {p["country_iso3"] for p in indicators.latest(source="wfp_vam")}
    assert saved == {"SYR", "YEM"}

    failing, error_class = freshness._ledger_overlay("wfp_vam")
    assert error_class == "country_skipped" and failing is False


def test_ingest_still_fails_when_every_country_fails(store):
    from datasources import ingest, source_runs

    class Client:
        def get_food_prices_sync(self, **_kw):
            return SimpleNamespace(success=False, status_code=500, error="HTTP 500: Internal Server Error")

    run = ingest.run_wfp_prices_source(
        countries=("SYR", "TCD"), scheduled_for="2026-12-13", client=Client(), max_attempts=1
    )
    assert run["status"] == source_runs.STATUS_FAILED


# ── Series on different reporting schedules ─────────────────────────────────


def test_latest_rows_keeps_each_series_newest_period():
    rows = [
        _row("A", 100, "2026-10-31", "Wheat flour"),
        _row("A", 110, "2026-11-30", "Wheat flour"),
        _row("A", 9000, "2026-12-14", "Fuel (diesel)"),
    ]
    got = wfp_prices.latest_rows(rows)
    assert sorted((r["commodity_name"], r["price"]) for r in got) == [("Fuel (diesel)", 9000), ("Wheat flour", 110)]


def test_latest_rows_drops_discontinued_series():
    rows = [_row("A", 5, "2026-03-31", "Lentils"), _row("A", 9000, "2026-12-14", "Fuel (diesel)")]
    assert [r["commodity_name"] for r in wfp_prices.latest_rows(rows)] == ["Fuel (diesel)"]


def test_chat_tool_reports_food_next_to_weekly_fuel(store, monkeypatch):
    wfp_markets.replace_country(
        "SYR",
        [
            _row("Aleppo", 9000, "2026-11-30"),
            _row("Homs", 11000, "2026-11-30"),
            _row("Aleppo", 15000, "2026-12-14", "Fuel (diesel)"),
        ],
    )
    monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: None)
    out = json.loads(hdx_tools.hdx_get_wfp_food_prices.invoke({"country_code": "SYR"}))
    by_commodity = {s["commodity"]: s for s in out["series_summary"]}
    assert set(by_commodity) == {"Wheat flour", "Fuel (diesel)"}
    assert by_commodity["Wheat flour"]["period_end"] == "2026-11-30"
    assert by_commodity["Fuel (diesel)"]["period_end"] == "2026-12-14"
    assert out["latest_period_end"] == "2026-12-14"


def test_indicator_points_carry_each_series_own_period():
    from datasources import ingest

    rows = wfp_prices.latest_rows(
        [_row("Aleppo", 9000, "2026-11-30"), _row("Aleppo", 15000, "2026-12-14", "Fuel (diesel)")]
    )
    points = {p.meta["commodity"]: p for p in ingest._wfp_period_points("SYR", rows, max_commodities=10)}
    assert points["Wheat flour"].as_of_date == "2026-11-30"
    assert points["Fuel (diesel)"].as_of_date == "2026-12-14"


def test_chat_tool_raw_rows_cover_every_series(store, monkeypatch):
    rows = [_row(f"M{i}", 100 + i, "2026-11-30") for i in range(5)]
    rows.append(_row("Aleppo", 15000, "2026-12-14", "Fuel (diesel)"))
    wfp_markets.replace_country("SYR", rows)
    monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: None)
    out = json.loads(hdx_tools.hdx_get_wfp_food_prices.invoke({"country_code": "SYR", "limit": 2}))
    assert {r["commodity_name"] for r in out["data"]} == {"Wheat flour", "Fuel (diesel)"}


# ── Which series become indicators ──────────────────────────────────────────


def _priced(name, category, currency="SYP", unit="KG"):
    return {
        **_row("Aleppo", 10, "2026-10-14", name),
        "commodity_category": category,
        "currency_code": currency,
        "unit": unit,
    }


SYRIA_LIKE = [
    _priced("Apples", "vegetables and fruits"),
    _priced("Bananas", "vegetables and fruits"),
    _priced("Tomatoes", "vegetables and fruits"),
    _priced("Beans (white)", "pulses and nuts"),
    _priced("Lentils", "pulses and nuts"),
    _priced("Bleach (chlorine)", "non-food", unit="L"),
    _priced("Fuel (diesel)", "non-food", unit="L"),
    _priced("Fuel (gas)", "non-food", unit="25 KG"),
    _priced("Bread (bakery)", "cereals and tubers", unit="1.1 KG"),
    _priced("Bread (shop)", "cereals and tubers", unit="1.1 KG"),
    _priced("Bulgur", "cereals and tubers"),
    _priced("Rice", "cereals and tubers"),
    _priced("Wheat flour", "cereals and tubers"),
    _priced("Oil (vegetable)", "oil and fats", unit="L"),
    _priced("Sugar", "miscellaneous food"),
    _priced("Eggs", "meat, fish and eggs", unit="30 pcs"),
    _priced("Milk", "milk and dairy", unit="L"),
]


def test_select_series_covers_a_basket_instead_of_the_alphabet():
    chosen = {key[0] for key in wfp_prices.select_series(SYRIA_LIKE, 10)}
    assert {"Rice", "Wheat flour", "Oil (vegetable)", "Sugar", "Fuel (diesel)", "Eggs", "Milk", "Tomatoes"} <= chosen
    assert len(chosen & {"Bread (bakery)", "Bread (shop)"}) == 1
    assert len(chosen) == 10 and not chosen & {"Apples", "Bleach (chlorine)"}


def test_select_series_does_not_depend_on_row_order():
    assert wfp_prices.select_series(SYRIA_LIKE, 10) == wfp_prices.select_series(SYRIA_LIKE[::-1], 10)


def test_select_series_returns_everything_within_the_limit():
    rows = [
        _priced("Sorghum", "cereals and tubers", "SDG"),
        _priced("Sorghum", "cereals and tubers", "USD"),
        _priced("Gum arabic", "something new"),
        _priced("Charcoal", ""),
    ]
    chosen = wfp_prices.select_series(rows, 10)
    assert sorted(chosen) == sorted({wfp_prices.series_key(r) for r in rows})
    assert wfp_prices.select_series(rows, 2) == chosen[:2]
    assert wfp_prices.select_series([], 10) == []


def test_select_series_prefers_fuel_over_milling_costs():
    rows = [_priced("Milling cost (sorghum)", "non-food")] * 3 + [_priced("Fuel (diesel)", "non-food", unit="L")]
    assert [key[0] for key in wfp_prices.select_series(rows, 1)] == ["Fuel (diesel)"]
    assert wfp_prices.select_series(rows, 0) == []

"""Tests for keyless live_hazards SQLite store (GDACS + NASA EONET + USGS) and /api/map/hazards."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from datasources import hazards as _hazards


@pytest.fixture()
def isolated_hazards_db(tmp_path):
    import datasources.indicators as ind

    db_file = tmp_path / "indicators_hazards.db"
    ind.configure(str(db_file))
    ind.reset_schema_cache()
    return db_file


def test_store_hazards_idempotent_severity_order_and_expiry_purge(isolated_hazards_db):
    from datasources.hazards import get_active_hazards, hazards_by_country, hazards_meta, store_hazards

    now = datetime.now(UTC)
    future = (now + timedelta(days=5)).isoformat()
    past = (now - timedelta(days=2)).isoformat()
    fetched = now.isoformat()

    rows = [
        {
            "event_key": "gdacs:flood:101",
            "source": "gdacs",
            "source_tier": "tier_3_telemetry",
            "hazard_type": "flood",
            "severity": "Red",
            "country_iso3": "SDN",
            "country_name": "Sudan",
            "lat": 15.5,
            "lng": 32.5,
            "title": "Red flood alert in Sudan",
            "url": "https://gdacs.org/report/101",
            "event_date": "2026-12-05",
            "expires_at": future,
            "fetched_at": fetched,
        },
        {
            "event_key": "nasa_eonet:EONET_999",
            "source": "nasa_eonet",
            "source_tier": "tier_3_telemetry",
            "hazard_type": "drought",
            "severity": "Orange",
            "country_iso3": "SOM",
            "country_name": "Somalia",
            "lat": 5.1,
            "lng": 46.2,
            "title": "Horn of Africa Drought Anomaly",
            "url": "https://eonet.gsfc.nasa.gov/api/v3/events/EONET_999",
            "event_date": "2026-12-04",
            "expires_at": future,
            "fetched_at": fetched,
        },
        {
            "event_key": "usgs:us7000expired",
            "source": "usgs",
            "source_tier": "tier_3_telemetry",
            "hazard_type": "earthquake",
            "severity": "Green",
            "country_iso3": "TUR",
            "country_name": "Turkey",
            "lat": 38.0,
            "lng": 37.0,
            "title": "Expired M5.1 quake",
            "url": "https://earthquake.usgs.gov/earthquakes/eventpage/us7000expired",
            "event_date": "2026-11-01",
            "expires_at": past,
            "fetched_at": fetched,
        },
    ]

    stats = store_hazards(rows, purge_expired=True)
    assert stats["written"] == 3
    assert stats["purged"] == 1

    # Idempotent re-store of active rows does not duplicate
    store_hazards(rows[:2], purge_expired=True)
    active = get_active_hazards()
    assert len(active) == 2
    assert active[0]["severity"] == "Red"
    assert active[1]["severity"] == "Orange"

    grouped = hazards_by_country()
    assert "SDN" in grouped and "sudan" in grouped
    assert grouped["SDN"][0]["event_key"] == "gdacs:flood:101"

    meta = hazards_meta()
    assert meta["active_total"] == 2
    assert meta["by_source"] == {"gdacs": 1, "nasa_eonet": 1}
    assert meta["source_tier"] == "tier_3_telemetry"


def test_map_hazards_endpoint_reads_db_directly(isolated_hazards_db):
    import server
    from datasources.hazards import store_hazards

    now = datetime.now(UTC)
    store_hazards(
        [
            {
                "event_key": "usgs:us7000live",
                "source": "usgs",
                "source_tier": "tier_3_telemetry",
                "hazard_type": "earthquake",
                "severity": "Orange",
                "country_iso3": "AFG",
                "country_name": "Afghanistan",
                "lat": 34.5,
                "lng": 69.2,
                "title": "M5.8 earthquake near Kabul",
                "url": "https://earthquake.usgs.gov/earthquakes/eventpage/us7000live",
                "event_date": "2026-12-06",
                "expires_at": (now + timedelta(days=5)).isoformat(),
                "fetched_at": now.isoformat(),
            }
        ]
    )

    client = server.app.test_client()
    resp = client.get("/api/map/hazards?country_iso3=AFG")
    assert resp.status_code == 200
    body = resp.get_json()
    assert len(body["hazards"]) == 1
    assert body["hazards"][0]["source"] == "usgs"
    assert body["hazards"][0]["severity"] == "Orange"
    assert "tier_3_telemetry" in body["telemetry_note"]


def _fake_row(src: str, key: str):
    now = datetime.now(UTC)
    return {
        "event_key": f"{src}:{key}",
        "source": src,
        "source_tier": "tier_3_telemetry",
        "hazard_type": "flood",
        "severity": "Orange",
        "country_iso3": "SDN",
        "country_name": "Sudan",
        "lat": 15.5,
        "lng": 32.5,
        "title": "Flood",
        "url": "",
        "event_date": now.date().isoformat(),
        "expires_at": (now + timedelta(days=3)).isoformat(),
        "fetched_at": now.isoformat(),
    }


def test_refresh_records_each_feed_in_the_run_ledger(isolated_hazards_db, monkeypatch):
    from datasources import freshness, hazards, source_runs

    def _boom(now=None):
        raise hazards.HazardFetchError("NASA EONET fetch failed: ConnectError")

    monkeypatch.setattr(hazards, "fetch_gdacs_hazards", lambda now=None: [_fake_row("gdacs", "1")])
    monkeypatch.setattr(hazards, "fetch_eonet_hazards", _boom)
    monkeypatch.setattr(hazards, "fetch_usgs_earthquakes", lambda now=None: [])
    monkeypatch.setattr(hazards, "fetch_emsc_earthquakes", lambda now=None: [])
    monkeypatch.setattr(hazards, "fetch_cems_activations", lambda now=None: [])
    monkeypatch.setattr("config.FIRMS_MAP_KEY", "", raising=False)

    result = hazards.refresh_all_hazards()
    assert result["ok"] is False
    assert result["by_source"] == {"gdacs": 1, "nasa_eonet": 0, "usgs": 0, "emsc": 0, "copernicus_ems": 0}
    assert "nasa_eonet" in result["failed"]

    gdacs = source_runs.source_state("gdacs")
    assert gdacs["last_attempt_status"] == "ok"
    assert gdacs["last_run"]["accepted"] == 1
    eonet = source_runs.source_state("eonet")
    assert eonet["last_attempt_status"] == "failed"
    assert eonet["last_error_class"] == "upstream"
    assert "ConnectError" in eonet["last_run"]["error_detail"]
    usgs = source_runs.source_state("usgs")
    assert usgs["last_attempt_status"] == "empty"
    assert usgs["last_success_at"]
    assert source_runs.source_state("nasa_firms") is None

    snap = freshness.source_freshness(corpus_db_path=str(isolated_hazards_db.parent / "none.db"))
    status = {e["source"]: e["status"] for e in snap["sources"]}
    assert status["gdacs"] == "fresh"
    assert status["eonet"] == "failing"


def test_empty_feed_stays_fresh_through_the_ledger(isolated_hazards_db, monkeypatch):
    from datasources import freshness, hazards

    monkeypatch.setattr(hazards, "fetch_gdacs_hazards", lambda now=None: [])
    monkeypatch.setattr(hazards, "fetch_eonet_hazards", lambda now=None: [])
    monkeypatch.setattr(hazards, "fetch_usgs_earthquakes", lambda now=None: [])
    monkeypatch.setattr(hazards, "fetch_emsc_earthquakes", lambda now=None: [])
    monkeypatch.setattr(hazards, "fetch_cems_activations", lambda now=None: [])
    monkeypatch.setattr("config.FIRMS_MAP_KEY", "", raising=False)
    hazards.refresh_all_hazards()
    snap = freshness.source_freshness(corpus_db_path=str(isolated_hazards_db.parent / "none.db"))
    status = {e["source"]: e["status"] for e in snap["sources"]}
    assert status["gdacs"] == "fresh"
    assert status["eonet"] == "fresh"


def test_cli_exit_code_only_fails_when_every_feed_fails(isolated_hazards_db, monkeypatch):
    from datasources import hazards

    def _boom(now=None):
        raise hazards.HazardFetchError("down")

    monkeypatch.setattr("config.FIRMS_MAP_KEY", "", raising=False)
    monkeypatch.setattr("sys.argv", ["hazards", "--refresh"])
    monkeypatch.setattr(hazards, "fetch_gdacs_hazards", _boom)
    monkeypatch.setattr(hazards, "fetch_eonet_hazards", _boom)
    monkeypatch.setattr(hazards, "fetch_emsc_earthquakes", _boom)
    monkeypatch.setattr(hazards, "fetch_cems_activations", _boom)
    monkeypatch.setattr(hazards, "fetch_usgs_earthquakes", lambda now=None: [])
    assert hazards.main() == 0
    monkeypatch.setattr(hazards, "fetch_usgs_earthquakes", _boom)
    assert hazards.main() == 1


_GDACS_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:gdacs="http://www.gdacs.org" xmlns:geo="http://www.w3.org/2003/01/geo/wgs84_pos#" xmlns:georss="http://www.georss.org/georss">
  <channel>
    <title>GDACS</title>
    <item>
      <title>Orange flood alert in Sudan</title>
      <link>https://www.gdacs.org/report.aspx?eventid=1001</link>
      <pubDate>Fri, 12 Dec 2026 06:00:00 GMT</pubDate>
      <gdacs:eventtype>FL</gdacs:eventtype>
      <gdacs:alertlevel>Orange</gdacs:alertlevel>
      <gdacs:eventid>1001</gdacs:eventid>
      <gdacs:iso3>SDN</gdacs:iso3>
      <gdacs:country>Sudan</gdacs:country>
      <gdacs:fromdate>Wed, 10 Dec 2026 00:00:00 GMT</gdacs:fromdate>
      <gdacs:todate>Mon, 22 Dec 2026 00:00:00 GMT</gdacs:todate>
      <georss:point>15.5 32.5</georss:point>
    </item>
  </channel>
</rss>"""


class _FakeResponse:
    def __init__(self, text: str, status: int = 200):
        self.text = text
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx

            req = httpx.Request("GET", "https://www.gdacs.org/xml/rss.xml")
            raise httpx.HTTPStatusError("boom", request=req, response=httpx.Response(self.status_code, request=req))


def _gdacs_client_returning(monkeypatch, response):
    from reliefweb_api import gdacs_client

    class _FakeHttp:
        def get(self, url):
            return response

    monkeypatch.setattr(gdacs_client.GDACSClient, "_get_sync_client", lambda self: _FakeHttp())


def test_gdacs_rss_is_normalised_into_hazard_rows(monkeypatch):
    from datasources import hazards

    _gdacs_client_returning(monkeypatch, _FakeResponse(_GDACS_RSS))
    rows = hazards.fetch_gdacs_hazards(now=datetime(2026, 12, 13, tzinfo=UTC))
    assert len(rows) == 1
    row = rows[0]
    assert row["event_key"] == "gdacs:flood:1001"
    assert row["severity"] == "Orange"
    assert row["country_iso3"] == "SDN"
    assert (row["lat"], row["lng"]) == (15.5, 32.5)
    assert row["event_date"] == "2026-12-10"
    assert row["expires_at"] == "2026-12-22T23:59:59+00:00"


@pytest.mark.parametrize(
    "response",
    [_FakeResponse("", 503), _FakeResponse("<html>blocked</html>"), _FakeResponse("not xml at all")],
)
def test_gdacs_upstream_problems_raise_instead_of_reading_as_empty(monkeypatch, response):
    from datasources import hazards

    _gdacs_client_returning(monkeypatch, response)
    with pytest.raises(hazards.HazardFetchError):
        hazards.fetch_gdacs_hazards(now=datetime(2026, 12, 13, tzinfo=UTC))


_EMSC_JSON = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "id": "20261213_0000300",
            "geometry": {"type": "Point", "coordinates": [37.2, 38.1, -10.0]},
            "properties": {
                "unid": "20261213_0000300",
                "time": "2026-12-13T10:00:00.0Z",
                "flynn_region": "CENTRAL TURKEY",
                "lat": 38.1,
                "lon": 37.2,
                "mag": 4.8,
                "magtype": "mw",
            },
        },
        {
            "type": "Feature",
            "id": "20261213_0000301",
            "geometry": {"type": "Point", "coordinates": [176.79, 51.59, -10.0]},
            "properties": {
                "unid": "20261213_0000301",
                "time": "2026-12-13T19:45:44.1Z",
                "flynn_region": "RAT ISLANDS, ALEUTIAN ISLANDS",
                "lat": 51.59,
                "lon": 176.79,
                "mag": 6.6,
                "magtype": "mw",
            },
        },
    ],
}


class _JsonResponse:
    def __init__(self, payload=None, status: int = 200):
        import json as _json

        self._payload = payload
        self.status_code = status
        self.content = _json.dumps(payload).encode() if payload is not None else b""

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx

            req = httpx.Request("GET", "https://www.seismicportal.eu/fdsnws/event/1/query")
            raise httpx.HTTPStatusError("boom", request=req, response=httpx.Response(self.status_code, request=req))

    def json(self):
        return self._payload


def test_emsc_feed_is_normalised_into_hazard_rows(monkeypatch):
    from datasources import hazards

    seen = {}

    def _get(url, params=None, timeout=None):
        seen.update(params or {})
        return _JsonResponse(_EMSC_JSON)

    monkeypatch.setattr(hazards.httpx, "get", _get)
    rows = hazards.fetch_emsc_earthquakes(now=datetime(2026, 12, 13, 21, 0, tzinfo=UTC))
    assert seen["minmag"] == 4.5 and seen["format"] == "json"
    by_key = {r["event_key"]: r for r in rows}
    tr = by_key["emsc:20261213_0000300"]
    assert (tr["source"], tr["hazard_type"], tr["severity"]) == ("emsc", "earthquake", "Green")
    assert (tr["lat"], tr["lng"]) == (38.1, 37.2)
    assert tr["event_date"] == "2026-12-13"
    assert tr["title"].startswith("M4.8 earthquake")
    assert by_key["emsc:20261213_0000301"]["severity"] == "Red"


def test_emsc_errors_raise_and_no_content_reads_as_empty(monkeypatch):
    from datasources import hazards

    monkeypatch.setattr(hazards.httpx, "get", lambda *a, **k: _JsonResponse(None, 503))
    with pytest.raises(hazards.HazardFetchError):
        hazards.fetch_emsc_earthquakes()
    # FDSN answers 204 No Content when nothing matches.
    monkeypatch.setattr(hazards.httpx, "get", lambda *a, **k: _JsonResponse(None, 204))
    assert hazards.fetch_emsc_earthquakes() == []


def test_emsc_copy_of_a_usgs_quake_is_dropped_and_deleted(isolated_hazards_db, monkeypatch):
    from datasources import hazards, source_runs

    now = datetime.now(UTC)
    ts = now.timestamp()

    def _quake(src, key, lat, lng, event_ts):
        row = _fake_row(src, key)
        row.update(hazard_type="earthquake", lat=lat, lng=lng, _event_ts=event_ts)
        return row

    # A previous refresh stored the EMSC copy before USGS had the event.
    hazards.store_hazards([_quake("emsc", "dup", 38.10, 37.20, ts)], purge_expired=False)

    monkeypatch.setattr("config.FIRMS_MAP_KEY", "", raising=False)
    monkeypatch.setattr(hazards, "fetch_gdacs_hazards", lambda now=None: [])
    monkeypatch.setattr(hazards, "fetch_eonet_hazards", lambda now=None: [])
    monkeypatch.setattr(
        hazards, "fetch_usgs_earthquakes", lambda now=None: [_quake("usgs", "us1", 38.15, 37.25, ts + 20)]
    )
    monkeypatch.setattr(hazards, "fetch_cems_activations", lambda now=None: [])
    monkeypatch.setattr(
        hazards,
        "fetch_emsc_earthquakes",
        lambda now=None: [_quake("emsc", "dup", 38.10, 37.20, ts), _quake("emsc", "small", 36.0, 28.0, ts - 3600)],
    )
    result = hazards.refresh_all_hazards()
    assert result["duplicates_dropped"] == 1
    keys = {h["event_key"] for h in hazards.get_active_hazards(limit=50)}
    assert "usgs:us1" in keys and "emsc:small" in keys
    assert "emsc:dup" not in keys
    assert source_runs.source_state("emsc")["last_attempt_status"] == "ok"


def test_usgs_and_emsc_have_freshness_entries(isolated_hazards_db, monkeypatch):
    from datasources import freshness, hazards

    monkeypatch.setattr("config.FIRMS_MAP_KEY", "", raising=False)
    for name in (
        "fetch_gdacs_hazards",
        "fetch_eonet_hazards",
        "fetch_usgs_earthquakes",
        "fetch_emsc_earthquakes",
        "fetch_cems_activations",
    ):
        monkeypatch.setattr(hazards, name, lambda now=None: [])
    hazards.refresh_all_hazards()
    snap = freshness.source_freshness(corpus_db_path=str(isolated_hazards_db.parent / "none.db"))
    status = {e["source"]: e["status"] for e in snap["sources"]}
    assert status["usgs"] == "fresh"
    assert status["emsc"] == "fresh"
    assert status["copernicus_ems"] == "fresh"


_CEMS_JSON = {
    "count": 3,
    "next": None,
    "previous": None,
    "results": [
        {
            "code": "EMSR900",
            "countries": ["Sudan"],
            "eventTime": "2026-12-08T12:00:00",
            "name": "Flood in Sudan",
            "centroid": "POINT (32.5 15.5)",
            "activationTime": "2026-12-09T02:43:00",
            "category": "Flood",
            "closed": False,
        },
        {
            "code": "EMSR899",
            "countries": [{"name": "Haiti"}, {"name": "Cuba"}],
            "eventTime": "2026-12-01T00:00:00",
            "name": "Tropical storm in the Caribbean",
            "centroid": "POINT (-76.73 17.98)",
            "category": "Storm",
            "closed": True,
        },
        {
            "code": "EMSR700",
            "countries": ["Italy"],
            "eventTime": "2026-06-01T00:00:00",
            "name": "Old closed wildfire",
            "centroid": "POINT (12.5 41.9)",
            "category": "Wildfire",
            "closed": True,
        },
    ],
}


def test_cems_activations_are_normalised_and_old_closed_ones_skipped(monkeypatch):
    from datasources import hazards

    monkeypatch.setattr(hazards.httpx, "get", lambda *a, **k: _JsonResponse(_CEMS_JSON))
    rows = hazards.fetch_cems_activations(now=datetime(2026, 12, 13, 21, 0, tzinfo=UTC))
    by_key = {r["event_key"]: r for r in rows}
    assert set(by_key) == {"cems:EMSR900", "cems:EMSR899"}
    sdn = by_key["cems:EMSR900"]
    assert (sdn["source"], sdn["hazard_type"], sdn["severity"]) == ("copernicus_ems", "flood", "Orange")
    assert (sdn["lat"], sdn["lng"]) == (15.5, 32.5)
    assert sdn["country_iso3"] == "SDN"
    assert sdn["event_date"] == "2026-12-08"
    assert sdn["url"] == "https://rapidmapping.emergency.copernicus.eu/EMSR900/"
    storm = by_key["cems:EMSR899"]
    assert storm["hazard_type"] == "severe_storm"
    assert storm["country_name"] == "Haiti, Cuba"


def test_cems_errors_and_bad_shapes_raise(monkeypatch):
    from datasources import hazards

    monkeypatch.setattr(hazards.httpx, "get", lambda *a, **k: _JsonResponse(None, 502))
    with pytest.raises(hazards.HazardFetchError):
        hazards.fetch_cems_activations()
    monkeypatch.setattr(hazards.httpx, "get", lambda *a, **k: _JsonResponse({"detail": "maintenance"}))
    with pytest.raises(hazards.HazardFetchError):
        hazards.fetch_cems_activations()


@pytest.mark.parametrize(
    ("name", "iso3"),
    [
        # Official and common spellings resolve through the alias table.
        ("United Republic of Tanzania", "TZA"),
        ("Lao People's Democratic Republic (the)", "LAO"),
        ("Democratic People's Republic of Korea", "PRK"),
        ("Republic of Korea", "KOR"),
        ("Micronesia (Federated States of)", "FSM"),
        ("Republic of Naoero", "NRU"),
        ("the Republic of North Macedonia", "MKD"),
        ("Niue (New Zealand)", "NIU"),
        ("New Caledonia (France)", "NCL"),
        ("French Polynesia (France)", "PYF"),
        ("Wallis and Futuna (France)", "WLF"),
        ("Puerto Rico (The United States of America)", "PRI"),
        ("Cape Verde", "CPV"),
        ("East Timor", "TLS"),
        ("Czech Republic", "CZE"),
        ("Brunei", "BRN"),
        ("The Gambia", "GMB"),
    ],
)
def test_resolve_country_name_uses_aliases(name, iso3):
    from datasources.hazards import _resolve_country

    assert _resolve_country(name, "", None, None)[1] == iso3


@pytest.mark.parametrize(
    ("text", "iso3"),
    [
        # Substrings that used to match a longer or different country.
        ("Romania", "ROU"),
        ("Flood warning in Romania", "ROU"),
        ("Oman", "OMN"),
        ("Dominica", "DMA"),
        ("Dominican Republic", "DOM"),
        ("Guinea", "GIN"),
        ("Papua New Guinea", "PNG"),
        ("Niger", "NER"),
        ("Nigeria", "NGA"),
        ("CAR", "CAF"),
        ("Nicaragua", "NIC"),
        ("American Samoa", "ASM"),
        ("Samoa", "WSM"),
        ("Democratic Republic of the Congo flood", "COD"),
        ("Congo", "COG"),
        # Free-text locations: the country word must stand alone.
        ("10 km S of Suva, Fiji", "FJI"),
        ("Near East Coast Of Honshu, Japan", "JPN"),
        ("Papua New Guinea", "PNG"),
    ],
)
def test_resolve_country_text_matches_whole_words_only(text, iso3):
    assert _hazards._resolve_country(text, "", None, None)[1] == iso3


def test_resolve_country_text_prefers_longest_name():
    from datasources.hazards import _resolve_country

    assert _resolve_country("Papua New Guinea", "", None, None) == ("Papua New Guinea", "PNG")
    assert _resolve_country("American Samoa", "", None, None) == ("American Samoa", "ASM")
    assert _resolve_country("Democratic Republic of the Congo flood", "", None, None)[1] == "COD"
    assert _resolve_country("10 km S of Suva, Fiji", "", None, None) == ("Fiji", "FJI")


def test_resolve_country_keeps_explicit_iso3_and_coordinate_fallback():
    from datasources.hazards import _resolve_country

    assert _resolve_country("Fiji", "FJI", None, None) == ("Fiji", "FJI")
    assert _resolve_country("", "", 15.5, 32.5)[1] == "SDN"


@pytest.mark.parametrize(
    ("text", "iso3"),
    [
        ("New Ireland Region, P.N.G.", "PNG"),
        ("New Guinea, P.N.G.", "PNG"),
        ("Western New Guinea, Indonesia", "IDN"),
        ("Northern Ireland", "GBR"),
        ("D.R. Congo", "COD"),
        ("DR Congo flood", "COD"),
        ("South China Sea", ""),
        ("West Chile Rise", ""),
        ("South Georgia Island Region", ""),
        ("Gulf Of Mexico", ""),
        ("China Lake Wildfire, Kern, California", "USA"),
        ("Panama City Wildfire, Bay, Florida", "USA"),
        ("Lebanon, Oklahoma", "USA"),
        ("12 km W of Jal, New Mexico", "USA"),
        ("California", "USA"),
        ("Car Wildfire", ""),
        ("Flood in CAR", "CAF"),
        ("Dublin, Ireland", "IRL"),
        ("Tbilisi, Georgia", "GEO"),
        ("Hainan, China", "CHN"),
        ("Offshore Valparaiso, Chile", "CHL"),
    ],
)
def test_place_names_that_contain_a_country_name(text, iso3):
    assert _hazards._resolve_country(text, "", None, None)[1] == iso3


def test_georgia_is_the_us_state_only_in_the_americas():
    assert _hazards._resolve_country("Pine Wildfire, Ware, Georgia", "", 31.2, -82.4)[1] == "USA"
    assert _hazards._resolve_country("Pine Wildfire, Ware, Georgia", "", 42.0, 43.5)[1] == "GEO"


def test_emsc_new_ireland_quake_is_stored_for_papua_new_guinea(monkeypatch):
    feature = {
        "id": "20261222_0000001",
        "geometry": {"type": "Point", "coordinates": [152.6, -4.2, -10]},
        "properties": {
            "unid": "20261222_0000001",
            "time": "2026-12-22T05:00:00Z",
            "flynn_region": "NEW IRELAND REGION, P.N.G.",
            "mag": 5.6,
            "lat": -4.2,
            "lon": 152.6,
        },
    }
    monkeypatch.setattr(_hazards.httpx, "get", lambda *a, **k: _JsonResponse({"features": [feature]}))
    rows = _hazards.fetch_emsc_earthquakes(now=datetime(2026, 12, 22, 6, 0, tzinfo=UTC))
    assert [r["country_iso3"] for r in rows] == ["PNG"]

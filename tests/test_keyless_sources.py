"""Hermetic tests for the keyless sources added from the registry backlog."""

from reliefweb_api import ifrcgo_client, who_gho_client


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class _Session:
    def __init__(self, payload):
        self._payload = payload
        self.headers = {}
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": params})
        return _Resp(self._payload)


def test_who_picks_latest_year_per_country():
    client = who_gho_client.WHOClient()
    client._client = _Session(
        {
            "value": [
                {"SpatialDim": "UKR", "TimeDim": 2021, "NumericValue": 70.1},
                {"SpatialDim": "UKR", "TimeDim": 2023, "NumericValue": 71.5},
                {"SpatialDim": "SDN", "TimeDim": 2023, "NumericValue": 66.0},
                {"SpatialDim": "UKR", "TimeDim": 2024, "NumericValue": None},
            ]
        }
    )
    result = client.indicator_data("WHOSIS_000001", "UKR")
    assert result["ok"] is True
    assert result["latest"]["UKR"]["year"] == 2023
    assert result["latest"]["UKR"]["value"] == 71.5
    assert result["tier"] == "tier_2_context"
    assert client._client.calls[0]["params"]["$filter"] == "SpatialDim eq 'UKR'"
    # Unknown indicator is rejected without a request.
    assert client.indicator_data("NOPE", "UKR")["ok"] is False


def test_who_caches_results():
    client = who_gho_client.WHOClient()
    session = _Session({"value": [{"SpatialDim": "UKR", "TimeDim": 2023, "NumericValue": 71.5}]})
    client._client = session
    client.indicator_data("WHOSIS_000001", "UKR")
    client.indicator_data("WHOSIS_000001", "UKR")
    assert len(session.calls) == 1


def test_ifrc_appeals_use_server_side_country_filter():
    client = ifrcgo_client.IFRCGOClient()
    session = _Session(
        {
            "count": 2,
            "results": [
                {
                    "aid": "A1",
                    "name": "Sudan - Floods",
                    "country": {"iso3": "SDN"},
                    "dtype": {"name": "Flood"},
                    "start_date": "2026-08-01T00:00:00Z",
                    "amount_requested": 943271.0,
                    "amount_funded": 500000.0,
                    "num_beneficiaries": 25000,
                },
                {
                    "aid": "A2",
                    "name": "Kenya Floods",
                    "country": {"iso3": "KEN"},
                    "dtype": {"name": "Flood"},
                    "amount_requested": 1.0,
                },
            ],
        }
    )
    client._client = session
    result = client.appeals(country_iso3="SDN", limit=5)
    assert result["ok"] is True
    assert [i["aid"] for i in result["items"]] == ["A1"]
    assert result["items"][0]["amount_requested_usd"] == 943271.0
    assert result["items"][0]["country_iso3"] == "SDN"
    assert session.calls[0]["params"]["country__iso3"] == "SDN"
    assert result["tier"] == "tier_1_core"


def test_unhcr_population_summarise_latest_year():
    from reliefweb_api.unhcr_population_tools import summarise_rows

    rows = [
        {"year": 2024, "coo_iso": "UKR", "refugees": 100, "idps": 50},
        {"year": 2025, "coo_iso": "UKR", "refugees": 200, "idps": 70},
        {"year": 2025, "coo_iso": "UKR", "refugees": 300, "idps": 0},
        {"year": 2025, "coo_iso": "-", "refugees": 999},
    ]
    summary = summarise_rows(rows, "coo_iso")
    assert summary["UKR"]["year"] == 2025
    assert summary["UKR"]["refugees"] == 500
    assert summary["UKR"]["idps"] == 70
    assert "-" not in summary


# ── FIRMS ──────────────────────────────────────────────────────────────────


def test_firms_uses_bounding_box_and_falls_back_feeds():
    from reliefweb_api import firms_client

    class _FirmsResp:
        def __init__(self, text, status=200):
            self.text = text
            self.status_code = status

    class _FirmsSession:
        def __init__(self):
            self.urls = []

        def get(self, url):
            self.urls.append(url)
            if "VIIRS_SNPP_NRT" in url:
                return _FirmsResp("latitude,longitude\n")  # header only: no detections
            return _FirmsResp(
                "latitude,longitude,acq_date,frp,confidence,satellite\n-3.61,-55.56,2026-11-28,7.6,85,MODIS\n"
            )

    client = firms_client.FIRMSClient(map_key="KEY123")
    session = _FirmsSession()
    client._client = session
    result = client.get_fires(lat=-5.0, lon=-60.0, radius_km=500, days=9)
    assert result["ok"] is True
    assert result["count"] == 1
    assert result["source"] == "MODIS_NRT"  # fell through from empty VIIRS
    # Area API shape: /csv/{key}/{source}/{bbox}/dayRange (days clamped to 5)
    assert "/KEY123/" in session.urls[0]
    bbox_part = session.urls[0].split("/KEY123/")[1].split("/")
    assert bbox_part[1].count(",") == 3
    assert bbox_part[2] == "5"
    assert client.get_fires(lat=-5.0, lon=-60.0, radius_km=500, days=9)["count"] == 1
    assert len(session.urls) == 2  # second call served from cache

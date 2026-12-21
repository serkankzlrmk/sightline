"""
Tests for the three keyless sources added in the core-focus pivot:
Frankfurter FX (tier_1), NASA EONET (tier_3 telemetry) and IMF DataMapper (tier_2).

Network is never touched: each client's requests session is replaced by a fake.
"""

import json

from reliefweb_api import eonet_client, frankfurter_client, imf_client
from reliefweb_api.eonet_tools import EONET_TOOLS, eonet_events
from reliefweb_api.frankfurter_tools import FRANKFURTER_TOOLS, fx_convert, fx_rate
from reliefweb_api.imf_tools import IMF_TOOLS, imf_indicator


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, response, recorder=None):
        self._response = response
        self.headers = {}
        self.calls = recorder if recorder is not None else []

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": params})
        return self._response


class RoutingSession:
    """Returns a different response per URL substring (for fallback tests)."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.headers = {}
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(url)
        for needle, response in self.routes.items():
            if needle in url:
                return response
        return FakeResponse({"error": "no route"}, status_code=500)


def _client(module, fake):
    client_cls = {
        frankfurter_client: frankfurter_client.FrankfurterClient,
        eonet_client: eonet_client.EONETClient,
        imf_client: imf_client.IMFClient,
    }[module]
    client = client_cls(base_url="https://fake.test", cache_ttl=60)
    client._client = fake
    return client


# ── Frankfurter ────────────────────────────────────────────────────────────


def test_fx_rate_parses_and_labels_source(monkeypatch):
    fake = FakeSession(FakeResponse({"amount": 1.0, "base": "USD", "date": "2026-12-01", "rates": {"SDG": 600.5}}))
    monkeypatch.setattr(frankfurter_client, "_client", _client(frankfurter_client, fake))
    payload = json.loads(fx_rate.invoke({"base": "USD", "quote": "SDG"}))
    assert payload["ok"] is True
    assert payload["rate"] == 600.5
    assert payload["date"] == "2026-12-01"
    assert "Frankfurter" in payload["source"]
    assert fake.calls and "symbols" in fake.calls[0]["params"]


def test_fx_convert_multiplies(monkeypatch):
    fake = FakeSession(FakeResponse({"amount": 1.0, "base": "USD", "date": "2026-12-01", "rates": {"EUR": 0.9}}))
    monkeypatch.setattr(frankfurter_client, "_client", _client(frankfurter_client, fake))
    payload = json.loads(fx_convert.invoke({"amount": 1000, "base": "USD", "quote": "EUR"}))
    assert payload["converted"] == 900.0
    assert "treasury" in payload["note"]


def test_fx_caches_successful_response(monkeypatch):
    fake = FakeSession(FakeResponse({"amount": 1.0, "base": "USD", "date": "2026-12-01", "rates": {"EUR": 0.9}}))
    monkeypatch.setattr(frankfurter_client, "_client", _client(frankfurter_client, fake))
    fx_rate.invoke({"base": "USD", "quote": "EUR"})
    fx_rate.invoke({"base": "USD", "quote": "EUR"})
    assert len(fake.calls) == 1  # second call served from cache


def test_fx_http_error_is_not_cached(monkeypatch):
    fake = FakeSession(FakeResponse({"error": "boom"}, status_code=500))
    monkeypatch.setattr(frankfurter_client, "_client", _client(frankfurter_client, fake))
    first = json.loads(fx_rate.invoke({"base": "USD", "quote": "EUR"}))
    second = json.loads(fx_rate.invoke({"base": "USD", "quote": "EUR"}))
    assert first["ok"] is False and second["ok"] is False
    # Neither the ECB error nor the fallback error is cached: 2 requests per call.
    assert len(fake.calls) == 4


def test_fx_unknown_symbol(monkeypatch):
    fake = FakeSession(FakeResponse({"amount": 1.0, "base": "USD", "date": "2026-12-01", "rates": {}}))
    monkeypatch.setattr(frankfurter_client, "_client", _client(frankfurter_client, fake))
    payload = json.loads(fx_rate.invoke({"base": "USD", "quote": "XXX"}))
    assert payload["ok"] is False
    assert "no rate" in payload["error"]


def test_fx_falls_back_for_currency_outside_ecb(monkeypatch):
    """Humanitarian currencies (e.g. SDG) are absent from ECB; fall back honestly."""
    session = RoutingSession(
        {
            "frankfurter.dev": FakeResponse({"message": "not found"}, status_code=404),
            "open.er-api.com": FakeResponse(
                {
                    "result": "success",
                    "time_last_update_utc": "Tue, 01 Dec 2026 00:02:31 +0000",
                    "rates": {"SDG": 454.35},
                }
            ),
        }
    )
    client = frankfurter_client.FrankfurterClient(base_url="https://api.frankfurter.dev/v1", cache_ttl=60)
    client._client = session
    monkeypatch.setattr(frankfurter_client, "_client", client)
    payload = json.loads(fx_rate.invoke({"base": "USD", "quote": "SDG"}))
    assert payload["ok"] is True
    assert payload["rate"] == 454.35
    assert payload["tier"] == "tier_2_context"
    assert "aggregated" in payload["source"].lower()
    # The fallback result is cached; the ECB miss is retried (errors are not cached).
    fx_rate.invoke({"base": "USD", "quote": "SDG"})
    assert len(session.calls) == 3  # ECB, fallback, ECB again (fallback from cache)


def test_clients_send_a_contact_bot_user_agent():
    """IMF's WAF rejects plain 'Sightline/1.3'; a contact-URL bot UA is accepted."""
    for cls in (
        frankfurter_client.FrankfurterClient,
        eonet_client.EONETClient,
        imf_client.IMFClient,
    ):
        client = cls(base_url="https://fake.test", cache_ttl=60)
        ua = client._client.headers.get("User-Agent", "")
        assert "SightlineBot" in ua and "sightlinehumanitarian.com" in ua


# ── EONET ──────────────────────────────────────────────────────────────────


def test_eonet_events_normalised_and_tier_label(monkeypatch):
    fake = FakeSession(
        FakeResponse(
            {
                "events": [
                    {
                        "id": "EONET_1",
                        "title": "Wildfire Test",
                        "categories": [{"id": "wildfires", "title": "Wildfires"}],
                        "geometry": [
                            {
                                "date": "2026-11-28T10:00:00Z",
                                "coordinates": [35.1, -3.2],
                                "magnitudeValue": 120,
                                "magnitudeUnit": "acres",
                            }
                        ],
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(eonet_client, "_client", _client(eonet_client, fake))
    payload = json.loads(eonet_events.invoke({"category": "wildfires", "days": 7, "limit": 1}))
    assert payload["ok"] is True
    assert payload["count"] == 1
    event = payload["events"][0]
    assert event["tier"] == "tier_3_telemetry"
    assert event["categories"] == ["Wildfires"]
    assert event["date"] == "2026-11-28"
    assert "awaiting field verification" in payload["note"]
    assert fake.calls[0]["params"]["days"] == 7


def test_eonet_limits_are_clamped(monkeypatch):
    fake = FakeSession(FakeResponse({"events": []}))
    monkeypatch.setattr(eonet_client, "_client", _client(eonet_client, fake))
    eonet_events.invoke({"category": "", "days": 9999, "limit": 500})
    params = fake.calls[0]["params"]
    assert params["limit"] <= 50
    assert params["days"] <= 365


# ── IMF ────────────────────────────────────────────────────────────────────


def test_imf_series_and_latest(monkeypatch):
    fake = FakeSession(FakeResponse({"values": {"NGDP_RPCH": {"SDN": {"2024": -20.0, "2025": 1.2, "2026": 3.4}}}}))
    monkeypatch.setattr(imf_client, "_client", _client(imf_client, fake))
    payload = json.loads(imf_indicator.invoke({"iso3": "SDN", "indicator": "NGDP_RPCH"}))
    assert payload["ok"] is True
    assert payload["tier"] == "tier_2_context"
    assert payload["label"].startswith("Real GDP growth")
    # Latest must be an OBSERVED year, not a projection.
    assert payload["latest"] is not None
    assert int(payload["latest"]["year"]) <= 2026
    # Future years are surfaced separately and labelled as forecasts.
    future = [y for y in payload["projections"] if int(y) > 2026]
    if future:
        assert "projections" in payload["projection_note"].lower()


def test_imf_separates_projections(monkeypatch):
    import datetime as _dt

    year = _dt.datetime.now(_dt.UTC).year
    fake = FakeSession(
        FakeResponse(
            {
                "values": {
                    "NGDP_RPCH": {
                        "SDN": {
                            str(year - 1): 1.0,
                            str(year): 2.0,
                            str(year + 3): 9.9,
                        }
                    }
                }
            }
        )
    )
    monkeypatch.setattr(imf_client, "_client", _client(imf_client, fake))
    payload = json.loads(imf_indicator.invoke({"iso3": "SDN"}))
    assert payload["latest"] == {"year": str(year), "value": 2.0}
    assert [str(year + 3)] == list(payload["projections"])


def test_imf_rejects_unknown_indicator_and_bad_iso3(monkeypatch):
    fake = FakeSession(FakeResponse({}))
    monkeypatch.setattr(imf_client, "_client", _client(imf_client, fake))
    assert json.loads(imf_indicator.invoke({"iso3": "SDN", "indicator": "NOPE"}))["ok"] is False
    assert json.loads(imf_indicator.invoke({"iso3": "Sudan"}))["ok"] is False


# ── Registration ───────────────────────────────────────────────────────────


def test_tools_registered_in_agent():
    import agent.relief_agent as ra

    names = {t.name for t in ra.all_tools}
    for tool_name in ("fx_convert", "eonet_events", "imf_indicator"):
        assert tool_name in names, tool_name
    # fx_rate is folded into fx_convert (amount defaults to 1).
    assert "fx_rate" not in names
    assert ra.TOOL_GROUP_MAP["fx_convert"] == "FX"
    assert ra.TOOL_GROUP_MAP["eonet_events"] == "Natural events"
    assert ra.TOOL_GROUP_MAP["imf_indicator"] == "IMF"
    assert len(FRANKFURTER_TOOLS) == 2
    assert len(EONET_TOOLS) == 1
    assert len(IMF_TOOLS) == 1


def test_sources_registered_as_integrated():
    from datasources import get_source, integrated_sources

    integrated = {s.key for s in integrated_sources()}
    for key in ("frankfurter", "eonet", "imf_datamapper"):
        assert key in integrated, key
        spec = get_source(key)
        assert spec is not None and spec.keyless is True
    assert get_source("eonet").tier == "tier_3_telemetry"
    assert get_source("frankfurter").tier == "tier_1_core"
    assert get_source("imf_datamapper").tier == "tier_2_context"

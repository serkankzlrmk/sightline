"""
Tests for datasources/ipc_hapi.py — HDX HAPI IPC Phase 3+ adapter.

No network: a fake httpx-like client is injected into
`fetch_country_ipc_phase3_plus`, and the resulting point is validated through
`business_key` so a constructor/metadata mismatch fails here instead of in the
nightly ingest.
"""

from datasources.indicators import business_key
from datasources.ipc_hapi import fetch_country_ipc_phase3_plus


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, rows):
        self._rows = rows
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, params))
        return _Resp({"data": self._rows})


def _row(**kw):
    base = {
        "location_code": "SDN",
        "admin_level": 0,
        "ipc_type": "current",
        "ipc_phase": "3+",
        "population_in_phase": 1234567.0,
        "population_fraction_in_phase": 0.2134,
        "reference_period_start": "2026-10-01",
        "reference_period_end": "2026-10-31",
    }
    base.update(kw)
    return base


def test_latest_reference_period_wins_and_point_is_valid():
    client = _FakeClient(
        [
            _row(population_in_phase=1000.0, reference_period_end="2026-06-30"),
            _row(population_in_phase=2500000.0, reference_period_end="2026-10-31"),
        ]
    )

    point = fetch_country_ipc_phase3_plus("sdn", client=client)  # type: ignore[arg-type]

    assert point is not None
    assert point.country_iso3 == "SDN"
    assert point.indicator == "ipc_phase3_plus_population"
    assert point.value == 2500000.0
    assert point.unit == "people"
    assert point.source == "ipc_hapi"
    assert point.source_tier == "tier_1_core"
    assert point.measure_type == "stock"
    assert point.as_of_date == "2026-10-31"
    assert point.round == "2026-10-01..2026-10-31"
    assert "IPC Phase 3+ current" in point.meta["note"]
    assert "21.3% of analysed population" in point.meta["note"]
    assert point.meta["source_url"].startswith("https://hapi.humdata.org/")
    assert point.source_url == point.meta["source_url"]
    assert (point.reference_period_start, point.reference_period_end) == ("2026-10-01", "2026-10-31")

    # The store validates on write; this keeps the adapter's metadata contract checked.
    assert business_key(point)[:3] == ("ipc_hapi", "ipc_phase3_plus_population", "SDN")

    _, params = client.calls[0]
    assert params["location_code"] == "SDN"
    assert params["admin_level"] == 0
    assert params["ipc_phase"] == "3+"


def test_rows_without_population_or_period_are_ignored():
    client = _FakeClient(
        [
            _row(population_in_phase=None),
            _row(reference_period_start="", reference_period_end=""),
        ]
    )
    assert fetch_country_ipc_phase3_plus("YEM", client=client) is None  # type: ignore[arg-type]


def test_invalid_iso3_skips_the_http_call():
    client = _FakeClient([_row()])
    assert fetch_country_ipc_phase3_plus("SUDAN", client=client) is None  # type: ignore[arg-type]
    assert client.calls == []


def test_http_failure_returns_none_instead_of_raising():
    class _Boom:
        def get(self, url, params=None):
            raise RuntimeError("network down")

    assert fetch_country_ipc_phase3_plus("YEM", client=_Boom()) is None  # type: ignore[arg-type]

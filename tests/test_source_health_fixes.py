"""Fetch-error classification and batch rate-limit handling for HDX-backed ingests,
and the GDACS client's identifying User-Agent."""

from types import SimpleNamespace

import pytest

from datasources import source_runs
from reliefweb_api import wfp_prices


class _FailingClient:
    def __init__(self, error):
        self.error = error

    def get_food_prices_sync(self, **_kw):
        return SimpleNamespace(success=False, error=self.error, data=None)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("HTTP 502: Bad Gateway", "server"),
        ("HTTP 429: Too Many Requests", "rate_limit"),
        ("HTTP 404: not found", "client"),
        ("Rate limit exceeded: retry in 41.0s (max wait 5.0s)", "rate_limit"),
        ("Request error: connection reset", "network"),
    ],
)
def test_wfp_page_failure_is_classified_by_its_cause(error, expected):
    page = wfp_prices.fetch_page(_FailingClient(error), "SDN", 0)
    assert page["ok"] is False
    assert source_runs.classify_result(page).error_class == expected


def test_wfp_failure_no_longer_defaults_to_server_error():
    # Before: every failure without a status code was stored as HTTP 503 ("server").
    page = wfp_prices.fetch_page(_FailingClient("Rate limit exceeded: retry in 30s"), "SDN", 0)
    assert page.get("status_code") != 503


def test_batch_client_waits_for_the_rate_limit_window():
    from datasources.ingest import _wait_out_rate_limit

    client = SimpleNamespace(max_rate_limit_wait=5.0, rate_limit_period=60.0)
    _wait_out_rate_limit(client)
    assert client.max_rate_limit_wait == 65.0


def test_displacement_ingest_waits_out_rate_limit_for_env_client(monkeypatch):
    from datasources import ingest
    from reliefweb_api import hdx_client

    built = SimpleNamespace(max_rate_limit_wait=5.0, rate_limit_period=60.0)

    def empty(*_a, **_k):
        return SimpleNamespace(success=True, data=[])

    built.get_idps_sync = built.get_refugees_sync = built.get_returnees_sync = empty
    monkeypatch.setattr(hdx_client.HDXClient, "from_env", classmethod(lambda cls: built))
    assert ingest.hdx_displacement_points(countries=("SDN",)) == []
    assert built.max_rate_limit_wait == 65.0


def test_gdacs_client_sends_identifying_user_agent():
    from reliefweb_api.gdacs_client import USER_AGENT, GDACSClient

    client = GDACSClient()
    try:
        ua = client._get_sync_client().headers["User-Agent"]
    finally:
        client.close()
    assert ua == USER_AGENT
    assert "python-httpx" not in ua and "sightlinehumanitarian.com" in ua

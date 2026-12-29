"""Tests for the classified FTS client results used by the A04 run ledger."""

from __future__ import annotations

import logging
import time

import httpx
import pytest

from reliefweb_api import fts_client as fts_client_module
from reliefweb_api.fts_client import FTSClient, summarise_donors, summarise_flow


class _Response:
    def __init__(self, status_code: int, payload=None, headers=None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Transport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, url, params=None):  # noqa: ARG002 — test double
        self.calls += 1
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def _client(transport):
    client = FTSClient()
    client._rate_limit = lambda: None
    client._client = transport
    return client


def _flow_payload(received: float = 1000.0, pledged: float = 0.0) -> dict:
    return {
        "status": "ok",
        "data": {
            "requirements": {
                "totalRevisedReqs": 2000,
                "totalOrigReqs": 2000,
                "objects": [
                    {
                        "id": 1,
                        "name": "Health",
                        "objectType": "Cluster",
                        "origRequirements": 1000,
                        "revisedRequirements": 1200,
                    },
                    {
                        "id": 2,
                        "name": "WASH",
                        "objectType": "Cluster",
                        "origRequirements": 800,
                        "revisedRequirements": None,
                    },
                ],
            },
            "report3": {
                "fundingTotals": {
                    "total": received,
                    "objects": [
                        {
                            "type": "Cluster",
                            "direction": "destination",
                            "singleFundingTotal": received,
                            "singleFundingObjects": [
                                {"name": "Health", "totalFunding": 600},
                                {"name": "Not specified", "totalFunding": 400},
                            ],
                            "sharedFundingTotal": None,
                            "sharedFundingObjects": [],
                        }
                    ],
                },
                "pledgeTotals": {"total": pledged, "objects": []},
            },
        },
    }


def test_success_result_carries_page_metadata():
    transport = _Transport([_Response(200, {"data": [{"id": 1}, {"id": 2}], "status": "ok"})])
    result = _client(transport).get_plans(2026, limit=2)

    assert result["ok"] is True
    assert result["status_code"] == 200
    assert result["plan_count"] == 2
    assert result["limit"] == 2
    assert result["page"] == 1
    assert result["may_be_truncated"] is True
    assert result["error_class"] == ""


def test_rate_limit_result_is_classified_with_retry_after():
    transport = _Transport([_Response(429, {"status": "error"}, headers={"Retry-After": "7"}, text="slow down")])
    result = _client(transport).get_plans(2026)

    assert result["ok"] is False
    assert result["status_code"] == 429
    assert result["error_class"] == "rate_limit"
    assert result["retry_after"] == 7.0


@pytest.mark.parametrize(
    ("status_code", "error_class"),
    [(500, "server"), (503, "server"), (404, "client"), (400, "client")],
)
def test_http_errors_are_classified(status_code: int, error_class: str):
    transport = _Transport([_Response(status_code, {"status": "error"}, text="boom")])
    result = _client(transport).get_plans(2026)

    assert result["ok"] is False
    assert result["error_class"] == error_class


def test_timeout_exception_is_classified():
    transport = _Transport([httpx.TimeoutException("timed out")])
    result = _client(transport).get_plans(2026)

    assert result["ok"] is False
    assert result["error_class"] == "timeout"


def test_parse_error_is_classified():
    transport = _Transport([_Response(200, ValueError("bad json"))])
    result = _client(transport).get_plans(2026)

    assert result["ok"] is False
    assert result["error_class"] == "parse"


def test_failures_are_not_cached():
    transport = _Transport(
        [
            _Response(500, {"status": "error"}, text="boom"),
            _Response(200, {"data": [{"id": 1}], "status": "ok"}),
        ]
    )
    client = _client(transport)

    first = client.get_plans(2026)
    second = client.get_plans(2026)

    assert first["ok"] is False
    assert second["ok"] is True  # an error must never poison the TTL cache
    assert transport.calls == 2


def test_success_is_cached():
    transport = _Transport([_Response(200, {"data": [{"id": 1}], "status": "ok"})])
    client = _client(transport)

    first = client.get_plans(2026)
    second = client.get_plans(2026)

    assert first["ok"] is True and second["ok"] is True
    assert transport.calls == 1


# ── Flow endpoint ─────────────────────────────────────────────────────────────


def test_flow_success_returns_data_and_is_cached():
    payload = _flow_payload()
    transport = _Transport([_Response(200, payload)])
    client = _client(transport)

    first = client.get_plan_flow(1514)
    second = client.get_plan_flow(1514)

    assert first == {
        "ok": True,
        "data": payload["data"],
        "status_code": 200,
        "error_class": "",
        "retry_after": None,
    }
    assert second["ok"] is True
    assert transport.calls == 1


def test_flow_404_is_classified_as_client_error():
    transport = _Transport([_Response(404, {"status": "error"}, text="unknown plan")])
    result = _client(transport).get_plan_flow(999999)

    assert result["ok"] is False
    assert result["status_code"] == 404
    assert result["error_class"] == "client"


def test_flow_missing_report3_is_a_parse_error():
    payload = _flow_payload()
    del payload["data"]["report3"]
    transport = _Transport([_Response(200, payload)])
    result = _client(transport).get_plan_flow(1514)

    assert result["ok"] is False
    assert result["error_class"] == "parse"


def test_flow_failure_is_not_cached():
    transport = _Transport([_Response(500, {"status": "error"}, text="boom"), _Response(200, _flow_payload())])
    client = _client(transport)

    first = client.get_plan_flow(1514)
    second = client.get_plan_flow(1514)

    assert first["ok"] is False
    assert second["ok"] is True
    assert transport.calls == 2


def test_flow_uses_v1_endpoint_with_plan_and_cluster_grouping():
    seen: dict = {}

    class _Recording(_Transport):
        def get(self, url, params=None):
            seen["url"] = url
            seen["params"] = params
            return super().get(url, params)

    transport = _Recording([_Response(200, _flow_payload())])
    client = _client(transport)
    client.get_plan_flow(1514)

    assert seen["url"] == "https://api.hpc.tools/v1/public/fts/flow"
    assert seen["params"] == {"planId": 1514, "groupby": "cluster"}


# ── Retry-After blocking ──────────────────────────────────────────────────────


def test_429_with_retry_after_blocks_the_next_call_without_transport():
    transport = _Transport([_Response(429, {"status": "error"}, headers={"Retry-After": "30"}, text="slow down")])
    client = _client(transport)

    first = client.get_plans(2026)
    second = client.get_plans(2026)
    third = client.get_plan_flow(1514)

    assert first["error_class"] == "rate_limit"
    assert second["ok"] is False
    assert second["error_class"] == "rate_limit"
    assert 0 < second["retry_after"] <= 30
    assert third["error_class"] == "rate_limit"
    assert transport.calls == 1


def test_retry_after_as_http_date_blocks_the_next_call():
    transport = _Transport(
        [
            _Response(
                429,
                {"status": "error"},
                headers={"Retry-After": "Wed, 21 Oct 2099 07:28:00 GMT"},
                text="slow down",
            )
        ]
    )
    client = _client(transport)

    first = client.get_plans(2026)
    second = client.get_plans(2026)

    assert first["retry_after"] > 0
    assert second["error_class"] == "rate_limit"
    assert transport.calls == 1


def test_block_expires_and_calls_resume():
    transport = _Transport(
        [
            _Response(429, {"status": "error"}, headers={"Retry-After": "30"}, text="slow down"),
            _Response(200, {"data": [{"id": 1}], "status": "ok"}),
        ]
    )
    client = _client(transport)
    client.get_plans(2026)
    client._blocked_until = time.monotonic() - 1

    result = client.get_plans(2026)

    assert result["ok"] is True
    assert transport.calls == 2


def test_429_without_retry_after_does_not_block():
    transport = _Transport(
        [
            _Response(429, {"status": "error"}, text="slow down"),
            _Response(200, {"data": [{"id": 1}], "status": "ok"}),
        ]
    )
    client = _client(transport)

    first = client.get_plans(2026)
    second = client.get_plans(2026)

    assert first["error_class"] == "rate_limit"
    assert second["ok"] is True
    assert transport.calls == 2


# ── Credentials ───────────────────────────────────────────────────────────────


class _RecordingHTTPClient:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def close(self) -> None:
        return None


def test_auth_is_passed_only_when_both_credentials_are_set(monkeypatch):
    monkeypatch.setattr(fts_client_module.httpx, "Client", _RecordingHTTPClient)

    both = FTSClient(client_id="user-id", client_password="user-pass")
    assert both._client.kwargs["auth"] == ("user-id", "user-pass")

    keyless = FTSClient()
    assert "auth" not in keyless._client.kwargs


@pytest.mark.parametrize(
    ("client_id", "client_password"),
    [("user-id", ""), ("", "user-pass")],
)
def test_partial_credentials_stay_keyless_and_warn_by_name(monkeypatch, caplog, client_id, client_password):
    monkeypatch.setattr(fts_client_module.httpx, "Client", _RecordingHTTPClient)

    with caplog.at_level(logging.WARNING, logger="reliefweb_api.fts_client"):
        client = FTSClient(client_id=client_id, client_password=client_password)

    assert "auth" not in client._client.kwargs
    assert "FTS_CLIENT_ID" in caplog.text
    assert "FTS_CLIENT_PASSWORD" in caplog.text
    assert "user-pass" not in caplog.text
    assert "user-id" not in caplog.text


def test_password_never_appears_in_logs_or_results(caplog):
    secret = "s3cret-pass-value"
    transport = _Transport([_Response(404, {"status": "error"}, text="unknown plan")])
    client = FTSClient(client_id="user-id", client_password=secret)
    client._rate_limit = lambda: None
    client._client = transport

    with caplog.at_level(logging.DEBUG, logger="reliefweb_api.fts_client"):
        result = client.get_plan_flow(999999)

    assert secret not in caplog.text
    assert secret not in repr(result)


# ── summarise_flow ────────────────────────────────────────────────────────────


def test_summarise_flow_builds_sectors_sorted_by_requirement():
    summary = summarise_flow(_flow_payload(received=1000.0, pledged=50.0)["data"])

    assert summary["received_usd"] == 1000.0
    assert summary["pledged_usd"] == 50.0
    assert summary["sectors_not_specified_usd"] == 400.0
    assert summary["sectors_shared_usd"] is None
    assert summary["sectors"] == [
        {"name": "Health", "required_usd": 1200, "received_usd": 600.0, "coverage_pct": 50.0},
        {"name": "WASH", "required_usd": 800, "received_usd": 0.0, "coverage_pct": 0.0},
    ]


def test_summarise_flow_sums_repeated_names_on_each_side_case_insensitively():
    data = {
        "requirements": {
            "objects": [
                {"name": "Health", "origRequirements": 1000, "revisedRequirements": None},
                {"name": "health", "origRequirements": 500, "revisedRequirements": None},
            ]
        },
        "report3": {
            "fundingTotals": {
                "total": 350,
                "objects": [
                    {
                        "type": "Cluster",
                        "singleFundingObjects": [
                            {"name": "Health", "totalFunding": 100},
                            {"name": "HEALTH", "totalFunding": 250},
                        ],
                    }
                ],
            },
            "pledgeTotals": {"total": 0, "objects": []},
        },
    }
    summary = summarise_flow(data)

    assert summary["sectors"] == [{"name": "Health", "required_usd": 1500, "received_usd": 350.0, "coverage_pct": 23.3}]


def test_summarise_flow_never_splits_shared_money_into_sectors():
    data = _flow_payload()["data"]
    data["report3"]["fundingTotals"]["objects"][0]["sharedFundingTotal"] = 250
    summary = summarise_flow(data)

    assert summary["sectors_shared_usd"] == 250
    assert [s["name"] for s in summary["sectors"]] == ["Health", "WASH"]
    assert sum(s["received_usd"] for s in summary["sectors"]) == 600.0


def test_summarise_flow_handles_one_sided_entries():
    data = {
        "requirements": {"objects": [{"name": "Education", "origRequirements": 500, "revisedRequirements": 500}]},
        "report3": {
            "fundingTotals": {
                "total": 300,
                "objects": [{"type": "Cluster", "singleFundingObjects": [{"name": "Protection", "totalFunding": 300}]}],
            },
            "pledgeTotals": {"total": 0},
        },
    }
    sectors = {s["name"]: s for s in summarise_flow(data)["sectors"]}

    assert sectors["Protection"] == {"name": "Protection", "received_usd": 300.0}
    assert "required_usd" not in sectors["Protection"]
    assert "coverage_pct" not in sectors["Protection"]
    assert sectors["Education"] == {"name": "Education", "required_usd": 500, "received_usd": 0.0, "coverage_pct": 0.0}


def test_summarise_flow_tolerates_empty_and_missing_objects():
    empty = {
        "requirements": {"objects": []},
        "report3": {"fundingTotals": {"total": 0, "objects": []}, "pledgeTotals": {"total": 0, "objects": []}},
    }
    summary = summarise_flow(empty)

    assert summary["received_usd"] == 0
    assert summary["sectors"] == []
    assert summary["sectors_not_specified_usd"] is None
    assert summary["sectors_shared_usd"] is None

    missing = summarise_flow({})
    assert missing["received_usd"] is None
    assert missing["pledged_usd"] is None
    assert missing["sectors"] == []


# ── Rate limiting: sleep outside the lock, recheck the block, optional no-wait ──


def _full_window_client(transport):
    """A real client (no stubbed limiter) whose rolling window is already full."""
    client = FTSClient(rate_limit_requests=1, rate_limit_period=60.0)
    client._client = transport
    client._rl_times = [time.time()]
    return client


def test_rate_limit_sleeps_outside_the_lock(monkeypatch):
    transport = _Transport([_Response(200, _flow_payload())])
    client = _full_window_client(transport)
    lock_free_during_sleep = []

    def fake_sleep(seconds):  # noqa: ARG001 - the window frees up while "sleeping"
        lock_free_during_sleep.append(client._rl_lock.acquire(blocking=False))
        if lock_free_during_sleep[-1]:
            client._rl_lock.release()
        client._rl_times = []

    monkeypatch.setattr(fts_client_module.time, "sleep", fake_sleep)

    result = client.get_plan_flow(1514)

    assert result["ok"] is True
    assert lock_free_during_sleep == [True]
    assert transport.calls == 1


def test_blocked_until_set_during_the_sleep_stops_the_call(monkeypatch):
    transport = _Transport([_Response(200, _flow_payload())])
    client = _full_window_client(transport)

    def fake_sleep(seconds):  # noqa: ARG001 - another thread receives a 429 while this one waits
        client._blocked_until = time.monotonic() + 30
        client._rl_times = []

    monkeypatch.setattr(fts_client_module.time, "sleep", fake_sleep)

    result = client.get_plan_flow(1514)

    assert result["ok"] is False
    assert result["error_class"] == "rate_limit"
    assert transport.calls == 0


def test_wait_false_returns_rate_limit_instead_of_sleeping(monkeypatch):
    slept = []
    monkeypatch.setattr(fts_client_module.time, "sleep", lambda s: slept.append(s))
    transport = _Transport([])
    client = _full_window_client(transport)

    flow = client.get_plan_flow(1514, wait=False)
    plans = client.get_plans(2026, wait=False)

    for result in (flow, plans):
        assert result["ok"] is False
        assert result["error_class"] == "rate_limit"
        assert 0 < result["retry_after"] <= 60
    assert slept == []
    assert transport.calls == 0


def test_wait_false_still_calls_when_the_window_has_room():
    transport = _Transport([_Response(200, _flow_payload())])
    client = FTSClient(rate_limit_requests=5, rate_limit_period=60.0)
    client._client = transport

    result = client.get_plan_flow(1514, wait=False)

    assert result["ok"] is True
    assert transport.calls == 1


# ── Donor flow (groupby=organization, report1) ────────────────────────────────


def _donor_payload(donors=None, shared=None, not_specified=None, total=1000.0) -> dict:
    """A groupby=organization flow: report1 holds the source (donor) side."""
    entries = [{"id": index, "name": name, "totalFunding": amount} for index, (name, amount) in enumerate(donors or [])]
    if not_specified is not None:
        entries.append({"id": 900, "name": "Not specified", "totalFunding": not_specified})
    return {
        "status": "ok",
        "data": {
            "report1": {
                "fundingTotals": {
                    "total": total,
                    "objects": [
                        {
                            "type": "Organization",
                            "direction": "source",
                            "singleFundingTotal": total,
                            "singleFundingObjects": entries,
                            "sharedFundingTotal": shared,
                            "sharedFundingObjects": [],
                        }
                    ],
                },
            },
        },
    }


def test_donor_request_uses_organization_grouping_on_the_v1_endpoint():
    seen: dict = {}

    class _Recording(_Transport):
        def get(self, url, params=None):
            seen["url"] = url
            seen["params"] = params
            return super().get(url, params)

    transport = _Recording([_Response(200, _donor_payload(donors=[("UK", 10.0)]))])
    client = _client(transport)
    result = client.get_plan_donors(1514)

    assert seen["url"] == "https://api.hpc.tools/v1/public/fts/flow"
    assert seen["params"] == {"planId": 1514, "groupby": "organization"}
    assert result["ok"] is True
    assert result["data"]["report1"]["fundingTotals"]["total"] == 1000.0


def test_donor_result_is_cached_under_its_own_key():
    transport = _Transport([_Response(200, _donor_payload(donors=[("UK", 10.0)])), _Response(200, _flow_payload())])
    client = _client(transport)

    client.get_plan_donors(1514)
    client.get_plan_donors(1514)
    flow = client.get_plan_flow(1514)

    assert flow["ok"] is True
    assert transport.calls == 2  # donors are cached on their own key; the cluster flow is a separate call


def test_donor_missing_report1_total_is_a_parse_error():
    payload = _donor_payload(donors=[("UK", 10.0)])
    del payload["data"]["report1"]["fundingTotals"]["total"]
    transport = _Transport([_Response(200, payload)])
    result = _client(transport).get_plan_donors(1514)

    assert result["ok"] is False
    assert result["error_class"] == "parse"


def test_donor_http_failure_is_classified_and_not_cached():
    transport = _Transport([_Response(503, {"status": "error"}, text="down"), _Response(200, _donor_payload())])
    client = _client(transport)

    first = client.get_plan_donors(1514)
    second = client.get_plan_donors(1514)

    assert first["ok"] is False and first["error_class"] == "server"
    assert second["ok"] is True
    assert transport.calls == 2


def test_summarise_donors_merges_names_and_keeps_top_ten_in_order():
    donors = [("UK", 100.0), ("uk", 50.0), ("Germany", 150.0), ("USA", 20.0)]
    summary = summarise_donors(_donor_payload(donors=donors, total=320.0)["data"])

    assert summary["total_usd"] == 320.0
    assert summary["donors"] == [
        {"name": "Germany", "amount_usd": 150.0},
        {"name": "UK", "amount_usd": 150.0},
        {"name": "USA", "amount_usd": 20.0},
    ]
    assert summary["donor_count"] == 3
    assert summary["others_usd"] == 0.0
    assert summary["shared_usd"] is None
    assert summary["not_specified_usd"] is None


def test_summarise_donors_allows_null_and_negative_shared_money():
    negative = summarise_donors(_donor_payload(donors=[("UK", 10.0)], shared=-12.5)["data"])
    assert negative["shared_usd"] == -12.5

    null = summarise_donors(_donor_payload(donors=[("UK", 10.0)], shared=None)["data"])
    assert null["shared_usd"] is None


def test_summarise_donors_reports_not_specified_and_skips_non_positive_donors():
    donors = [("UK", 30.0), ("Zero Fund", 0.0), ("Refund", -5.0)]
    summary = summarise_donors(_donor_payload(donors=donors, not_specified=70.0, total=95.0)["data"])

    assert summary["not_specified_usd"] == 70.0
    assert summary["donors"] == [{"name": "UK", "amount_usd": 30.0}]
    assert summary["donor_count"] == 1


def test_summarise_donors_top_ten_and_others_for_more_than_ten_donors():
    donors = [(f"Donor {i:02d}", float(100 - i)) for i in range(12)]
    summary = summarise_donors(_donor_payload(donors=donors)["data"])

    assert len(summary["donors"]) == 10
    assert summary["donors"][0] == {"name": "Donor 00", "amount_usd": 100.0}
    assert summary["donor_count"] == 12
    assert summary["others_usd"] == 90.0 + 89.0


def test_summarise_donors_ignores_other_objects_and_tolerates_missing_data():
    data = _donor_payload(donors=[("UK", 10.0)])["data"]
    data["report1"]["fundingTotals"]["objects"].append(
        {
            "type": "Organization",
            "direction": "destination",
            "singleFundingObjects": [{"name": "Other", "totalFunding": 999}],
        }
    )
    summary = summarise_donors(data)
    assert [d["name"] for d in summary["donors"]] == ["UK"]

    empty = summarise_donors({})
    assert empty["total_usd"] is None
    assert empty["donors"] == []
    assert empty["donor_count"] == 0

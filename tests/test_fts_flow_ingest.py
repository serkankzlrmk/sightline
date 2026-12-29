"""OCHA FTS ingest: plan metadata, per-plan funding flow points and round cleanup.

The FTS client is always a fake (``get_plans`` and ``get_plan_flow``), so no test
reaches the network. Sleep and clock are injected to keep the budget tests fast.
"""

from __future__ import annotations

import json

import pytest

from datasources import indicators, ingest
from datasources.indicators import IndicatorPoint

ANCHOR = "2026-12-07"


@pytest.fixture(autouse=True)
def isolated_indicator_store(tmp_path, monkeypatch):
    db_path = tmp_path / "indicators.db"
    monkeypatch.setenv("INDICATORS_DB_PATH", str(db_path))
    indicators.configure(str(db_path))
    yield db_path
    indicators.configure("")
    indicators.reset_schema_cache()


def _flow_data(received=1_716_000.0, pledged=0.0):
    return {
        "requirements": {
            "totalRevisedReqs": 1_000_000.0,
            "totalOrigReqs": 1_000_000.0,
            "objects": [
                {"id": 1, "name": "Food Security", "objectType": "Cluster", "revisedRequirements": 600000.0},
                {"id": 2, "name": "Health", "objectType": "Cluster", "revisedRequirements": 400000.0},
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
                            {"id": 1, "name": "Food Security", "totalFunding": 1_000_000.0},
                            {"id": 2, "name": "Health", "totalFunding": 716_000.0},
                        ],
                        "sharedFundingTotal": None,
                        "sharedFundingObjects": [],
                    }
                ],
            },
            "pledgeTotals": {"total": pledged, "objects": []},
        },
    }


def _ok(data=None):
    return {"ok": True, "data": data if data is not None else _flow_data(), "status_code": 200, "error_class": ""}


def _err(error_class, status):
    return {"ok": False, "error": "upstream failure", "status_code": status, "error_class": error_class}


def _plan(**overrides):
    plan = {
        "id": 1514,
        "planVersion": {
            "id": 9001,
            "name": "Sudan Humanitarian Response Plan 2026",
            "shortName": "HRP",
            "code": "HSDN26",
            "startDate": "2026-01-01T00:00:00.000Z",
            "endDate": "2026-12-31T00:00:00.000Z",
        },
        "categories": [
            {"name": "en", "group": "planLanguage"},
            {"name": "Humanitarian Response Plan", "group": "planType"},
        ],
        "locations": [{"iso3": "SDN"}],
        "origRequirements": 1_000_000.0,
        "revisedRequirements": 1_000_000.0,
    }
    plan.update(overrides)
    return plan


class FakeFTSClient:
    """Plan list plus per-plan flows; a list per plan is consumed in order."""

    def __init__(self, plans, flows=None, on_flow=None):
        self._plans = plans
        self._flows = flows or {}
        self._on_flow = on_flow
        self.flow_calls = []

    def get_plans(self, year, limit=300):  # noqa: ARG002
        return {"ok": True, "data": self._plans, "status_code": 200, "error_class": "", "retry_after": None}

    def get_plan_flow(self, plan_id):
        self.flow_calls.append(plan_id)
        if self._on_flow is not None:
            self._on_flow(plan_id)
        queue = self._flows.get(plan_id)
        if not queue:
            return _ok()
        return queue.pop(0) if len(queue) > 1 else queue[0]


def _no_sleep(seconds):
    return None


def _sleeps():
    recorded = []
    return recorded, recorded.append


def _fts_row_map():
    conn = indicators._connect()
    try:
        rows = conn.execute(
            "SELECT indicator, round, country_iso3, value, meta FROM indicator_points WHERE source='fts'"
        )
        return {
            (r["indicator"], r["round"], r["country_iso3"]): (r["value"], json.loads(r["meta"] or "{}")) for r in rows
        }
    finally:
        conn.close()


def test_plan_meta_uses_version_name_type_code_and_period():
    from datasources.ingest import fts_points_and_rejects

    points, rejected = fts_points_and_rejects([_plan()], 2026, anchor_date=ANCHOR)
    assert rejected == []
    assert {p.round for p in points} == {"HSDN26"}
    meta = points[0].meta
    assert meta["plan_name"] == "Sudan Humanitarian Response Plan 2026"
    assert meta["plan_type"] == "Humanitarian Response Plan"
    assert meta["appeal_code"] == "HSDN26"
    assert meta["countries"] == ["SDN"]
    assert meta["period_start"] == "2026-01-01"
    assert meta["period_end"] == "2026-12-31"
    assert points[0].reference_period_start == "2026-01-01"
    assert points[0].reference_period_end == "2026-12-31"


def test_string_plan_version_keeps_round_and_has_no_appeal_code():
    from datasources.ingest import fts_points_and_rejects

    points, _ = fts_points_and_rejects([_plan(planVersion="3")], 2026, anchor_date=ANCHOR)
    assert {p.round for p in points} == {"3"}
    assert "appeal_code" not in points[0].meta


def test_dict_plan_version_without_code_uses_plan_id_round():
    from datasources.ingest import fts_points_and_rejects

    plan = _plan(planVersion={"id": 8351, "version": "3"}, id=1001)
    points, _ = fts_points_and_rejects([plan], 2026, anchor_date=ANCHOR)
    assert {p.round for p in points} == {"plan-1001"}
    assert "appeal_code" not in points[0].meta


def test_real_shaped_plan_stores_requirements_and_all_funding_indicators():
    client = FakeFTSClient([_plan()])
    points = ingest.fts_flow_points([_plan()], 2026, anchor_date=ANCHOR, client=client, sleep=lambda s: None)[0]
    indicators_seen = {p.indicator for p in points}
    assert indicators_seen == {
        "fts_funding_received_usd",
        "fts_funding_pledged_usd",
        "fts_funding_gap_usd",
        "fts_funding_coverage_pct",
    }
    values = {p.indicator: p.value for p in points}
    assert values["fts_funding_received_usd"] == 1_716_000.0
    assert values["fts_funding_gap_usd"] == 0.0
    assert values["fts_funding_coverage_pct"] == 171.6
    assert {p.round for p in points} == {"HSDN26"}
    assert all(p.source_tier == "tier_1_core" for p in points)
    received = next(p for p in points if p.indicator == "fts_funding_received_usd")
    assert received.meta["required_usd"] == 1_000_000.0
    assert received.meta["note"] == "paid + commitments; pledges excluded"
    assert [s["name"] for s in received.meta["sectors"]] == ["Food Security", "Health"]
    coverage = next(p for p in points if p.indicator == "fts_funding_coverage_pct")
    assert coverage.unit == "percent"
    assert coverage.measure_type == "rate"
    assert coverage.meta["plan_name"] == "Sudan Humanitarian Response Plan 2026"


def test_zero_requirement_gives_received_and_pledged_only():
    plan = _plan(revisedRequirements=0, origRequirements=0)
    client = FakeFTSClient([plan])
    points, failures, error_class = ingest.fts_flow_points(
        [plan], 2026, anchor_date=ANCHOR, client=client, sleep=_no_sleep
    )
    assert {p.indicator for p in points} == {"fts_funding_received_usd", "fts_funding_pledged_usd"}
    assert failures == [] and error_class == ""


def test_multi_country_plan_is_stored_as_reg_not_split():
    plan = _plan(locations=[{"iso3": "SDN"}, {"iso3": "ETH"}])
    client = FakeFTSClient([plan])
    points, _, _ = ingest.fts_flow_points([plan], 2026, anchor_date=ANCHOR, client=client, sleep=_no_sleep)
    assert {p.country_iso3 for p in points} == {"REG"}
    assert {tuple(p.meta["countries"]) for p in points} == {("ETH", "SDN")}


def test_flow_404_skips_that_plan_and_keeps_the_others():
    plans = [_plan(id=1), _plan(id=2)]
    client = FakeFTSClient(plans, flows={2: [_err("client", "404")]})
    points, failures, error_class = ingest.fts_flow_points(
        plans, 2026, anchor_date=ANCHOR, client=client, sleep=_no_sleep
    )
    assert {p.meta["plan_id"] for p in points} == {"1"}
    assert failures == ["plan 2: flow client"]
    assert error_class == "client"


def test_rate_limit_stops_every_further_call():
    plans = [_plan(id=1), _plan(id=2), _plan(id=3)]
    client = FakeFTSClient(plans, flows={2: [_err("rate_limit", "429")]})
    points, failures, error_class = ingest.fts_flow_points(
        plans, 2026, anchor_date=ANCHOR, client=client, sleep=_no_sleep
    )
    assert client.flow_calls == [1, 2]
    assert failures == ["plan 2: flow rate_limit", "plan 3: flow rate_limit"]
    assert error_class == "rate_limit"
    assert {p.meta["plan_id"] for p in points} == {"1"}


def test_budget_exhaustion_stops_with_timeout_class():
    now = {"t": 0.0}
    plans = [_plan(id=1), _plan(id=2), _plan(id=3)]

    def advance(plan_id):
        if plan_id == 1:
            now["t"] += 421.0

    client = FakeFTSClient(plans, on_flow=advance)
    _, failures, error_class = ingest.fts_flow_points(
        plans, 2026, anchor_date=ANCHOR, client=client, clock=lambda: now["t"], sleep=lambda s: None
    )
    assert client.flow_calls == [1]
    assert failures == ["plan 2: flow timeout", "plan 3: flow timeout"]
    assert error_class == "timeout"


def test_server_failure_is_retried_once_at_the_end():
    plans = [_plan(id=1), _plan(id=2)]
    client = FakeFTSClient(plans, flows={1: [_err("server", "503"), _ok()]})
    points, failures, error_class = ingest.fts_flow_points(
        plans, 2026, anchor_date=ANCHOR, client=client, sleep=_no_sleep
    )
    assert client.flow_calls == [1, 2, 1]
    assert failures == []
    assert error_class == ""
    assert {p.meta["plan_id"] for p in points} == {"1", "2"}


def test_retry_that_still_fails_is_reported():
    plans = [_plan(id=1)]
    client = FakeFTSClient(plans, flows={1: [_err("server", "503")]})
    _, failures, error_class = ingest.fts_flow_points(plans, 2026, anchor_date=ANCHOR, client=client, sleep=_no_sleep)
    assert client.flow_calls == [1, 1]
    assert failures == ["plan 1: flow server"]
    assert error_class == "server"


def test_flow_without_report3_total_is_a_parse_failure():
    plans = [_plan(id=1)]
    client = FakeFTSClient(plans, flows={1: [_ok({"requirements": {"objects": []}})]})
    points, failures, error_class = ingest.fts_flow_points(
        plans, 2026, anchor_date=ANCHOR, client=client, sleep=_no_sleep
    )
    assert points == []
    assert failures == ["plan 1: flow parse"]
    assert error_class == "parse"


def test_pauses_half_a_second_between_calls_only():
    plans = [_plan(id=1), _plan(id=2), _plan(id=3)]
    client = FakeFTSClient(plans)
    recorded, sleep = _sleeps()
    ingest.fts_flow_points(plans, 2026, anchor_date=ANCHOR, client=client, sleep=sleep)
    assert recorded == [0.5, 0.5]


def test_plans_without_id_or_location_are_not_called():
    plans = [_plan(id=None), _plan(locations=[])]
    client = FakeFTSClient(plans)
    assert ingest.fts_flow_points(plans, 2026, anchor_date=ANCHOR, client=client, sleep=_no_sleep) == ([], [], "")
    assert client.flow_calls == []


def test_reconcile_removes_legacy_rounds_only_where_a_coded_row_exists():
    def requirement(round_value, plan_id, appeal_code=None):
        meta = {"plan_id": plan_id, "countries": ["SDN"], "plan_name": "x", "plan_type": "HRP"}
        if appeal_code:
            meta["appeal_code"] = appeal_code
        return IndicatorPoint(
            source="fts",
            indicator="fts_requirements_revised",
            country_iso3="SDN",
            value=100.0,
            unit="USD",
            measure_type="flow",
            source_tier="tier_1_core",
            as_of_date=ANCHOR,
            round=round_value,
            meta=meta,
            reference_period_start="2026-01-01",
            reference_period_end="2026-12-31",
        )

    indicators.store_points(
        [
            requirement("3", "1001"),  # legacy row of a plan that has a coded row: removed
            requirement("HSDN26", "1001", appeal_code="HSDN26"),
            requirement("7", "1002"),  # legacy row of a plan without a coded row: kept
        ]
    )
    assert ingest.reconcile_fts_rounds() == 1
    rows = _fts_row_map()
    assert {key[1] for key in rows} == {"HSDN26", "7"}


# ── Donor rotation (weekly, oldest or missing first) ───────────────────────────


def _donor_ok(total=100.0):
    return {
        "ok": True,
        "data": {
            "report1": {
                "fundingTotals": {
                    "total": total,
                    "objects": [
                        {
                            "type": "Organization",
                            "direction": "source",
                            "singleFundingObjects": [{"id": 1, "name": "UK", "totalFunding": total}],
                            "sharedFundingTotal": None,
                        }
                    ],
                },
            }
        },
        "status_code": 200,
        "error_class": "",
        "retry_after": None,
    }


class FakeDonorClient:
    """Donor calls per plan; a plan maps to a response, an exception, or nothing (success)."""

    def __init__(self, responses=None):
        self._responses = responses or {}
        self.calls = []

    def get_plan_donors(self, plan_id):
        self.calls.append(plan_id)
        response = self._responses.get(plan_id, _donor_ok())
        if isinstance(response, BaseException):
            raise response
        return response


def _coded(plan_id):
    return _plan(id=plan_id, planVersion={"name": f"Plan {plan_id}", "code": f"H{plan_id}"})


def _candidates(plans):
    return ingest.fts_flow_candidates(plans, 2026, ANCHOR)


def _rotation_ids(chosen):
    return [plan["id"] for plan, _fields in chosen]


def test_rotation_size_is_one_seventh_rounded_up():
    plans = [_coded(i) for i in range(1, 9)]
    assert ingest.FTS_ROTATION_DAYS == 7
    assert len(ingest.fts_rotation(_candidates(plans), {}, {})) == 2
    assert len(ingest.fts_rotation(_candidates(plans[:7]), {}, {})) == 1
    assert ingest.fts_rotation([], {}, {}) == []


def test_missing_plans_come_first_then_the_oldest_fetch():
    plans = [_coded(i) for i in range(1, 9)]
    stored = {f"H{i}": f"2026-12-{10 + i:02d} 08:00:00" for i in range(1, 9) if i not in (3, 6)}
    chosen = ingest.fts_rotation(_candidates(plans), stored, {})
    assert _rotation_ids(chosen) == [3, 6]

    stored = {f"H{i}": f"2026-12-{10 + i:02d} 08:00:00" for i in range(1, 9)}
    chosen = ingest.fts_rotation(_candidates(plans), stored, {})
    assert _rotation_ids(chosen) == [1, 2]


def test_ties_are_broken_by_integer_plan_id_not_text():
    plans = [_coded(i) for i in (10, 9, 2, 3, 4, 5, 6, 7)]
    chosen = ingest.fts_rotation(_candidates(plans), {}, {})
    assert _rotation_ids(chosen) == [2, 3]


def test_a_recent_failed_attempt_puts_the_plan_behind_older_fetches():
    plans = [_coded(i) for i in range(1, 9)]
    stored = {f"H{i}": "2026-12-20 08:00:00" for i in range(1, 9)}
    stored["H4"] = "2026-12-01 08:00:00"
    failed_at = {"1": "2026-12-28T09:00:00Z"}
    chosen = ingest.fts_rotation(_candidates(plans), stored, failed_at)
    assert _rotation_ids(chosen) == [4, 2]


def test_failed_attempt_older_than_the_stored_fetch_does_not_count():
    plans = [_coded(i) for i in range(1, 9)]
    stored = {f"H{i}": "2026-12-20 08:00:00" for i in range(1, 9)}
    stored["H5"] = "2026-12-05 08:00:00"
    failed_at = {"5": "2026-12-01T00:00:00Z"}
    chosen = ingest.fts_rotation(_candidates(plans), stored, failed_at)
    assert _rotation_ids(chosen) == [5, 1]


def test_stored_fetch_times_are_the_newest_per_round(monkeypatch):
    def point(round_, fetched):
        return IndicatorPoint(
            source="fts",
            indicator=indicators.FTS_DONOR_INDICATOR,
            country_iso3="SDN",
            as_of_date=fetched[:10],
            round=round_,
            value=1.0,
            unit="USD",
            measure_type="flow",
            source_tier="tier_1_core",
            meta={},
            fetched_at=fetched,
        )

    indicators.store_points(
        [
            point("H1", "2026-12-01T08:00:00Z"),
            point("H1", "2026-12-20T08:00:00Z"),
            point("H2", "2026-12-10T08:00:00Z"),
        ]
    )
    assert ingest.fts_stored_fetch_times(indicators.FTS_DONOR_INDICATOR) == {
        "H1": "2026-12-20T08:00:00+00:00",  # the store writes UTC in ISO form
        "H2": "2026-12-10T08:00:00+00:00",
    }
    assert ingest.fts_stored_fetch_times("fts_funding_received_usd") == {}


def test_stored_fetch_times_degrade_to_empty_on_a_store_error(monkeypatch, caplog):
    import sqlite3

    def broken():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(indicators, "connect", broken)
    assert ingest.fts_stored_fetch_times(indicators.FTS_DONOR_INDICATOR) == {}
    assert "stored fetch times unavailable" in caplog.text


def test_donor_points_fetch_every_chosen_plan_with_a_pause_before_each_call():
    plans = [_coded(1), _coded(2)]
    client = FakeDonorClient()
    sleeps, sleep = _sleeps()
    points, failed = ingest.fts_donor_points(
        _candidates(plans), started=0.0, client=client, sleep=sleep, clock=lambda: 0.0
    )

    assert client.calls == [1, 2]
    assert sleeps == [ingest.FTS_FLOW_PAUSE_S, ingest.FTS_FLOW_PAUSE_S]
    assert failed == []
    assert {p.round for p in points} == {"H1", "H2"}


def test_donor_point_carries_the_summary_and_plan_meta():
    plans = [_coded(1)]
    client = FakeDonorClient({1: _donor_ok(total=0.0)})
    points, failed = ingest.fts_donor_points(
        _candidates(plans), started=0.0, client=client, sleep=_no_sleep, clock=lambda: 0.0
    )

    (point,) = points  # a zero total is still stored so the rotation advances
    assert point.indicator == indicators.FTS_DONOR_INDICATOR
    assert point.value == 0.0
    assert point.unit == "USD" and point.measure_type == "flow"
    assert point.meta["plan_id"] == "1"
    assert point.meta["appeal_code"] == "H1"
    assert point.meta["donor_count"] == 0  # the only donor is zero, so it is not listed
    assert "total_usd" not in point.meta
    assert set(point.meta) >= {"donors", "others_usd", "shared_usd", "not_specified_usd"}
    assert failed == []


def test_donor_budget_stops_further_calls_without_failures():
    now = {"t": 0.0}
    plans = [_coded(1), _coded(2), _coded(3)]
    client = FakeDonorClient()

    def on_clock():
        return now["t"]

    def advance(seconds):
        now["t"] += ingest.FTS_FLOW_BUDGET_S  # the first pause uses the whole budget

    points, failed = ingest.fts_donor_points(
        _candidates(plans), started=0.0, client=client, sleep=advance, clock=on_clock
    )
    assert client.calls == [1]
    assert len(points) == 1
    assert failed == []


def test_donor_rate_limit_stops_and_is_not_a_failure():
    plans = [_coded(1), _coded(2), _coded(3)]
    client = FakeDonorClient({2: _err("rate_limit", "429")})
    points, failed = ingest.fts_donor_points(
        _candidates(plans), started=0.0, client=client, sleep=_no_sleep, clock=lambda: 0.0
    )
    assert client.calls == [1, 2]
    assert failed == []
    assert [p.round for p in points] == ["H1"]


def test_donor_errors_are_recorded_as_failed_and_never_raise():
    plans = [_coded(1), _coded(2), _coded(3)]
    client = FakeDonorClient({1: _err("server", "503"), 2: RuntimeError("boom")})
    points, failed = ingest.fts_donor_points(
        _candidates(plans), started=0.0, client=client, sleep=_no_sleep, clock=lambda: 0.0
    )
    assert failed == [1, 2]
    assert [p.round for p in points] == ["H3"]


def test_failed_closing_year_plan_is_retried_before_its_stored_row_expires():
    plans = [_plan(id=1000 + i, planVersion={"id": i, "code": f"P{i}"}) for i in range(7)]
    stored = {f"P{i}": f"2027-01-{i + 1:02d}T00:00:00+00:00" for i in range(7)}
    # P0 was due and failed on day 8: only the plans fetched up to day 2 go before it.
    failed_at = {"1000": "2027-01-08T00:00:00+00:00"}
    assert [p["id"] for p, _ in ingest.fts_rotation(_candidates(plans), stored, failed_at)] == [1001]
    stored["P1"] = "2027-01-09T00:00:00+00:00"
    stored["P2"] = "2027-01-10T00:00:00+00:00"
    assert [p["id"] for p, _ in ingest.fts_rotation(_candidates(plans), stored, failed_at)] == [1000]
    # Failing past the row's life: it queues by failure time and blocks nobody.
    failed_at = {"1000": "2027-01-12T00:00:00+00:00"}
    assert [p["id"] for p, _ in ingest.fts_rotation(_candidates(plans), stored, failed_at)] == [1003]

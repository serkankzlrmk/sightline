"""A04 end-to-end tests for the FTS feed run ledger.

The OCHA FTS client is always injected as a fake (``get_plans(year)``), which is
the adapter's designed test seam: no HTTP, no network, no shared state.  Every
test asserts *business-key sets and values* in ``indicator_points`` in addition
to the run outcome counters, because an upsert count alone cannot prove which
rows landed.
"""

from __future__ import annotations

import json

import pytest

from datasources import indicators, ingest, source_runs

YEAR = 2026
SCOPE = f"year={YEAR}"
WINDOW = "2026-12-05"
RUN_KEY = f"fts:{SCOPE}:{WINDOW}"


@pytest.fixture(autouse=True)
def isolated_indicator_store(tmp_path, monkeypatch):
    db_path = tmp_path / "indicators.db"
    monkeypatch.setenv("INDICATORS_DB_PATH", str(db_path))
    monkeypatch.setenv("SOURCE_RUN_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("SOURCE_RUN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("SOURCE_RUN_LEASE_TTL_SECONDS", "900")
    monkeypatch.delenv("SOURCE_RUN_INSTRUMENTED", raising=False)
    indicators.configure(str(db_path))
    yield db_path
    indicators.configure("")
    indicators.reset_schema_cache()


_REAL_FLOW_POINTS = ingest.fts_flow_points


@pytest.fixture(autouse=True)
def no_flow_points(monkeypatch):
    """The plan-list tests above do not exercise per-plan flows; the flow tests re-enable them."""
    monkeypatch.setattr(ingest, "fts_flow_points", lambda *args, **kwargs: ([], [], ""))


@pytest.fixture
def real_flows(monkeypatch):
    monkeypatch.setattr(ingest, "fts_flow_points", _REAL_FLOW_POINTS)


def _flow(received=1_716_000.0):
    """A minimal successful plan flow: report3 total is paid + commitments."""
    return {
        "ok": True,
        "data": {
            "requirements": {"objects": []},
            "report3": {
                "fundingTotals": {"total": received, "objects": []},
                "pledgeTotals": {"total": 0.0, "objects": []},
            },
        },
        "status_code": 200,
        "error_class": "",
        "retry_after": None,
    }


def _donors(total=1_716_000.0):
    """A minimal organization flow: two named donors and no shared money."""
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
                            "singleFundingObjects": [
                                {"id": 1, "name": "United Kingdom", "totalFunding": 1_000_000.0},
                                {"id": 2, "name": "Germany", "totalFunding": total - 1_000_000.0},
                            ],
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


class FakeFTSClient:
    """Injected client: returns queued responses and counts fetches.

    ``flows`` and ``donors`` map a plan id to queued responses (the last one repeats).
    """

    def __init__(self, responses, flows=None, donors=None):
        self._responses = list(responses)
        self._flows = flows or {}
        self._donors = donors or {}
        self.calls = 0
        self.flow_calls = []
        self.donor_calls = []

    def get_plans(self, year, limit=300):  # noqa: ARG002 - fixed adapter call shape
        index = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return self._responses[index]

    def get_plan_flow(self, plan_id):
        self.flow_calls.append(plan_id)
        queue = self._flows.get(plan_id)
        if not queue:
            return _flow()
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def get_plan_donors(self, plan_id):
        self.donor_calls.append(plan_id)
        queue = self._donors.get(plan_id)
        if not queue:
            return _donors()
        return queue.pop(0) if len(queue) > 1 else queue[0]


def _plan(**overrides):
    plan = {
        "id": 1001,
        "name": "Sudan HRP 2026",
        "plan_type": "HRP",
        "planVersion": "3",
        "origRequirements": 120.0,
        "revisedRequirements": 100.0,
        "locations": [{"iso3": "SDN"}],
    }
    plan.update(overrides)
    return plan


def _page(plans, **overrides):
    page = {
        "ok": True,
        "data": plans,
        "status_code": 200,
        "error_class": "",
        "retry_after": None,
        "page": 1,
        "limit": 300,
        "plan_count": len(plans),
        "may_be_truncated": False,
    }
    page.update(overrides)
    return page


def _error(status_code, error_class, retry_after=None):
    return {
        "ok": False,
        "error": f"HTTP {status_code}",
        "status_code": status_code,
        "error_class": error_class,
        "retry_after": retry_after,
    }


def _two_plans():
    """One single-country plan (SDN) and one regional plan (REG, never split)."""
    return [
        _plan(id=1001, planVersion="3", locations=[{"iso3": "SDN"}], revisedRequirements=100.0, origRequirements=120.0),
        _plan(
            id=2002,
            planVersion="4",
            locations=[{"iso3": "YEM"}, {"iso3": "SDN"}],
            revisedRequirements=50.0,
            origRequirements=60.0,
        ),
    ]


def _expected_business_keys():
    """Hard-coded expected key -> value map (independent of the adapter code)."""
    return {
        ("fts", "fts_requirements_revised", "SDN", "", "3", WINDOW): 100.0,
        ("fts", "fts_requirements_original", "SDN", "", "3", WINDOW): 120.0,
        ("fts", "fts_requirements_revised", "REG", "", "4", WINDOW): 50.0,
        ("fts", "fts_requirements_original", "REG", "", "4", WINDOW): 60.0,
    }


def _stored():
    """Business key (source, indicator, place, pcode, round, as_of) -> value."""
    conn = indicators.connect()
    try:
        rows = conn.execute(
            "SELECT source, indicator, country_iso3, admin_pcode, round, as_of_date, value FROM indicator_points"
        ).fetchall()
    finally:
        conn.close()
    return {
        (row["source"], row["indicator"], row["country_iso3"], row["admin_pcode"], row["round"], row["as_of_date"]): (
            row["value"]
        )
        for row in rows
    }


def _ledger(sql, params=()):
    conn = indicators.connect()
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _runs():
    return _ledger("SELECT * FROM source_runs ORDER BY rowid")


def _pages():
    return _ledger("SELECT * FROM source_run_pages ORDER BY rowid")


def _run_fts(fake, **kwargs):
    kwargs.setdefault("year", YEAR)
    kwargs.setdefault("scheduled_for", WINDOW)
    kwargs.setdefault("sleep", lambda _seconds: None)
    return ingest.run_fts_source(client=fake, **kwargs)


def _expire_leases() -> None:
    conn = indicators.connect()
    try:
        with conn:
            conn.execute("UPDATE source_leases SET expires_at='2000-01-01T00:00:00+00:00'")
            conn.execute("UPDATE source_runs SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE status='running'")
    finally:
        conn.close()


# ── 1. Full run ────────────────────────────────────────────────────────────


def test_full_run_stores_expected_business_keys_and_run_state():
    fake = FakeFTSClient([_page(_two_plans())])

    result = _run_fts(fake)

    assert result["status"] == "ok"
    assert result["run_key"] == RUN_KEY
    assert result["attempt"] == 1
    assert result["points"] == 4
    assert result["accepted"] == 4
    assert result["duplicates"] == 0
    assert result["corrected"] == 0
    assert result["rejected"] == 0
    assert result["collisions"] == 0
    assert result["retry_attempts"] == 1
    assert str(result["status_code"]) == "200"
    assert fake.calls == 1
    assert result.get("replayed") is not True

    stored = _stored()
    assert stored == _expected_business_keys()
    assert len(stored) == 4  # no duplicate rows

    state = source_runs.source_state("fts")
    assert state is not None
    assert state["scope"] == SCOPE
    assert state["last_attempt_status"] == "ok"
    assert state["last_attempt_at"] != ""
    assert state["last_success_at"] != ""
    assert state["last_success_run"]["status"] == "ok"
    assert state["lease"] == {}
    cursor = json.loads(state["cursor"])
    assert cursor["plan_count"] == 2
    assert cursor["year"] == YEAR
    assert state["cursor"] == result["cursor_after"]
    assert state["observation_max"] == WINDOW

    history = source_runs.history(source="fts")
    assert len(history) == 1
    assert history[0]["status"] == "ok"
    assert history[0]["run_key"] == RUN_KEY
    assert history[0]["attempt"] == 1
    assert history[0]["scope"] == SCOPE
    assert history[0]["window"] == WINDOW
    assert history[0]["accepted"] == 4
    assert history[0]["pages"] == 1
    assert history[0]["error_class"] == ""

    summary = source_runs.summary(sources=["fts"])["sources"]["fts"]
    assert summary["status_label"] == "healthy"
    assert summary["fetch_status"] == "ok"
    assert summary["observation"]["latest"] == WINDOW
    assert summary["observation"]["count"] == 4


# ── 2. Replay / force / upstream correction ────────────────────────────────


def test_replay_uses_the_durable_page_without_refetching():
    fake = FakeFTSClient([_page(_two_plans())])
    first = _run_fts(fake)
    stored_before = _stored()

    replay = _run_fts(fake)

    assert replay["status"] == "ok"
    assert replay.get("replayed") is True
    assert replay["attempt"] == 2
    assert replay["points"] == 0
    assert replay["accepted"] == first["accepted"] == 4
    assert fake.calls == 1  # no refetch
    assert _stored() == stored_before
    assert len(_stored()) == 4

    runs = _runs()
    assert [(run["attempt"], run["status"]) for run in runs] == [(1, "ok"), (2, "ok")]
    assert len(_pages()) == 1  # the replay did not write a second page
    state = source_runs.source_state("fts", SCOPE)
    assert state["last_attempt_status"] == "ok"
    assert state["cursor"] == first["cursor_after"]


def test_forced_replay_refetches_and_counts_duplicates_without_new_rows():
    fake = FakeFTSClient([_page(_two_plans())])
    _run_fts(fake)

    forced = _run_fts(fake, force=True)

    assert fake.calls == 2  # --force refetches
    assert forced["status"] == "ok"
    assert forced["accepted"] == 0
    assert forced["duplicates"] == 4
    assert forced["corrected"] == 0
    assert _stored() == _expected_business_keys()
    assert len(_stored()) == 4  # duplicate count, not duplicate rows


def test_upstream_correction_updates_the_single_existing_row():
    corrected_plans = _two_plans()
    corrected_plans[0]["revisedRequirements"] = 999.0
    fake = FakeFTSClient([_page(_two_plans()), _page(corrected_plans)])
    _run_fts(fake)

    corrected = _run_fts(fake, force=True)

    assert corrected["status"] == "ok"
    assert corrected["corrected"] == 1
    assert corrected["accepted"] == 0
    expected = _expected_business_keys()
    expected[("fts", "fts_requirements_revised", "SDN", "", "3", WINDOW)] = 999.0
    assert _stored() == expected
    assert len(_stored()) == 4
    corrected_rows = _ledger(
        "SELECT * FROM indicator_points WHERE source='fts' AND country_iso3='SDN' "
        "AND indicator='fts_requirements_revised'"
    )
    assert len(corrected_rows) == 1
    assert corrected_rows[0]["value"] == 999.0
    assert json.loads(corrected_rows[0]["meta"])["plan_id"] == "1001"


# ── 3. Overlapping / duplicate schedule ────────────────────────────────────


def test_live_lease_blocks_overlap_without_fetch_or_writes():
    source_runs.begin_run("fts", SCOPE, WINDOW, owner="other-worker")
    fake = FakeFTSClient([_page(_two_plans())])

    result = _run_fts(fake)

    assert result["status"] == "blocked"
    assert result["error_class"] == "lease_held"
    assert result["holder"] == "other-worker"
    assert result["points"] == 0
    assert fake.calls == 0
    assert _stored() == {}
    runs = _runs()
    assert [(run["attempt"], run["status"]) for run in runs] == [(1, "running"), (2, "blocked")]
    assert runs[1]["error_class"] == "lease_held"
    assert source_runs.source_state("fts", SCOPE)["lease"]["owner"] == "other-worker"


def test_expired_overlap_is_reclaimed_and_prior_attempt_marked_interrupted():
    source_runs.begin_run("fts", SCOPE, WINDOW, owner="other-worker")
    fake = FakeFTSClient([_page(_two_plans())])
    blocked = _run_fts(fake)
    assert blocked["status"] == "blocked"

    _expire_leases()
    result = _run_fts(fake)

    assert result["status"] == "ok"
    assert result["attempt"] == 3  # attempts 1 (holder), 2 (blocked) precede the reclaimed run
    assert fake.calls == 1
    assert _stored() == _expected_business_keys()
    runs = _runs()
    assert [(run["attempt"], run["status"]) for run in runs] == [
        (1, "interrupted"),
        (2, "blocked"),
        (3, "ok"),
    ]
    assert runs[0]["error_class"] == "lease_expired"
    state = source_runs.source_state("fts", SCOPE)
    assert state["last_attempt_status"] == "ok"
    assert state["lease"] == {}


# ── 4. Rate limit / bounded retries ────────────────────────────────────────


def test_rate_limit_is_retried_then_succeeds():
    fake = FakeFTSClient(
        [
            _error(429, "rate_limit", retry_after=0),
            _error(429, "rate_limit", retry_after=0),
            _page(_two_plans()),
        ]
    )
    sleeps: list[float] = []

    result = _run_fts(fake, sleep=sleeps.append, max_attempts=3)

    assert result["status"] == "ok"
    assert result["retry_attempts"] == 3
    assert fake.calls == 3
    assert len(sleeps) == 2
    assert result["points"] == 4
    assert _stored() == _expected_business_keys()
    run = next(run for run in _runs() if run["status"] == "ok")
    assert run["upstream_status"] == "200"


def test_rate_limit_exhaustion_fails_but_keeps_last_good_run_state():
    good = _run_fts(FakeFTSClient([_page(_two_plans())]))
    stored_before = _stored()
    state_before = source_runs.source_state("fts", SCOPE)
    assert good["status"] == "ok"

    fake = FakeFTSClient([_error(429, "rate_limit", retry_after=0)])
    result = _run_fts(fake, scheduled_for="2026-12-06", max_attempts=3)

    assert result["status"] == "failed"
    assert result["error_class"] == "rate_limit"
    assert result["retry_attempts"] == 3
    assert result["points"] == 0
    assert fake.calls == 3
    assert _stored() == stored_before

    state = source_runs.source_state("fts", SCOPE)
    assert state["last_attempt_status"] == "failed"
    assert state["last_error_class"] == "rate_limit"
    assert state["last_success_at"] == state_before["last_success_at"]
    assert state["last_success_run"]["status"] == "ok"
    assert state["cursor"] == state_before["cursor"]
    assert state["observation_max"] == WINDOW

    summary = source_runs.summary(sources=["fts"])["sources"]["fts"]
    assert summary["status_label"] == "failed"
    assert summary["fetch_status"] == "failed"
    assert summary["observation"]["latest"] == WINDOW


def test_permanent_client_error_is_not_retried():
    fake = FakeFTSClient([_error(403, "client")])

    result = _run_fts(fake)

    assert result["status"] == "failed"
    assert result["error_class"] == "client"
    assert result["retry_attempts"] == 1
    assert fake.calls == 1
    assert _stored() == {}
    runs = _runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["error_class"] == "client"


# ── 5. Malformed rows / empty source ──────────────────────────────────────


def test_malformed_plan_rows_are_skipped_and_good_rows_land():
    plans = [
        _plan(id=1, locations=[], revisedRequirements=10.0, origRequirements=10.0),  # no location
        _plan(id=2, locations=[{"iso3": "SDN"}], revisedRequirements="n/a", origRequirements=None),  # bad amount
        _plan(id=3, planVersion="7", locations=[{"iso3": "SDN"}], revisedRequirements=42.0, origRequirements=None),
    ]
    fake = FakeFTSClient([_page(plans)])

    result = _run_fts(fake)

    # Bad plans are dropped by the adapter; the run must not crash and the good
    # plan must land.  ``rows_seen`` keeps the provider row count for operators.
    assert result["status"] in {"ok", "partial"}
    assert result["rows_seen"] == 3
    assert result["points"] == 1
    assert result["accepted"] == 1
    assert _stored() == {("fts", "fts_requirements_revised", "SDN", "", "7", WINDOW): 42.0}
    assert len(_runs()) == 1


def test_invalid_business_key_point_is_counted_as_rejected(monkeypatch):
    real_adapter = ingest.fts_points_and_rejects
    bad_point = indicators.IndicatorPoint(
        source="fts",
        indicator="fts_requirements_revised",
        country_iso3="SDN",
        value=1.0,
        unit="USD",
        measure_type="flow",
        source_tier="tier_1_core",
        as_of_date="not-a-date",
        round="3",
    )

    def adapter_with_bad_row(plans, year, anchor_date=None):
        points, rejects = real_adapter(plans, year, anchor_date=anchor_date)
        return [*points, bad_point], rejects

    monkeypatch.setattr(ingest, "fts_points_and_rejects", adapter_with_bad_row)
    result = _run_fts(FakeFTSClient([_page([_plan()])]))

    assert result["status"] == "partial"  # rejected rows downgrade the run
    assert result["rejected"] == 1
    assert result["accepted"] == 2
    assert _stored() == {
        ("fts", "fts_requirements_revised", "SDN", "", "3", WINDOW): 100.0,
        ("fts", "fts_requirements_original", "SDN", "", "3", WINDOW): 120.0,
    }
    page = _pages()[0]
    assert page["rejected"] == 1
    assert page["accepted"] == 2


def test_valid_empty_page_is_empty_and_updates_last_success():
    result = _run_fts(FakeFTSClient([_page([])]))

    assert result["status"] == "empty"
    assert result["points"] == 0
    assert result["accepted"] == 0
    assert _stored() == {}
    history = source_runs.history(source="fts")
    assert len(history) == 1
    assert history[0]["status"] == "empty"
    assert history[0]["pages"] == 1
    state = source_runs.source_state("fts", SCOPE)
    assert state["last_attempt_status"] == "empty"
    assert state["last_success_at"] != ""
    assert state["last_success_run"]["status"] == "empty"
    assert json.loads(state["cursor"])["plan_count"] == 0


def test_empty_page_after_success_keeps_observation_and_rows():
    _run_fts(FakeFTSClient([_page(_two_plans())]))

    result = _run_fts(FakeFTSClient([_page([])]), scheduled_for="2026-12-06")

    assert result["status"] == "empty"
    assert _stored() == _expected_business_keys()  # an empty page never deletes data
    state = source_runs.source_state("fts", SCOPE)
    assert state["last_attempt_status"] == "empty"
    assert state["observation_max"] == WINDOW  # observation not advanced by an empty page
    assert json.loads(state["cursor"])["plan_count"] == 0


# ── 6. Restart before / after the checkpoint ──────────────────────────────


def test_restart_before_checkpoint_leaves_no_partial_page_and_rerun_succeeds(monkeypatch):
    real_upsert = indicators.store_points_with_ledger
    crashed_once = {"done": False}

    def crash_after_partial_write(conn, points, now=None):
        if crashed_once["done"]:
            return real_upsert(conn, points, now)
        crashed_once["done"] = True
        real_upsert(conn, points[:1], now)
        raise RuntimeError("simulated worker crash inside page persistence")

    monkeypatch.setattr(indicators, "store_points_with_ledger", crash_after_partial_write)
    fake = FakeFTSClient([_page(_two_plans()), _page(_two_plans())])

    crashed = _run_fts(fake)

    assert crashed["status"] in {"interrupted", "failed"}
    assert crashed["points"] == 0
    assert fake.calls == 1
    assert _stored() == {}
    assert _pages() == []
    state = source_runs.source_state("fts", SCOPE)
    assert state["cursor"] == ""
    assert state["last_success_at"] == ""
    assert state["last_attempt_status"] == crashed["status"]

    rerun = _run_fts(fake)

    assert rerun["status"] == "ok"
    assert rerun.get("replayed") is not True
    assert rerun["attempt"] == 2
    assert fake.calls == 2
    assert _stored() == _expected_business_keys()
    assert len(_pages()) == 1
    runs = _runs()
    assert [(run["attempt"], run["status"]) for run in runs] == [(1, "interrupted"), (2, "ok")]
    assert source_runs.source_state("fts", SCOPE)["last_success_at"] != ""


def test_restart_after_durable_page_replays_without_refetch(monkeypatch):
    real_finish = source_runs.finish_run
    crashed_once = {"done": False}

    def crash_before_finalize(*args, **kwargs):
        if not crashed_once["done"]:
            crashed_once["done"] = True
            raise RuntimeError("simulated worker crash before finalize")
        return real_finish(*args, **kwargs)

    monkeypatch.setattr(source_runs, "finish_run", crash_before_finalize)
    fake = FakeFTSClient([_page(_two_plans()), _page(_two_plans())])

    crashed = _run_fts(fake)

    assert crashed["status"] in {"interrupted", "failed"}
    pages = _pages()
    assert len(pages) == 1
    assert pages[0]["status"] == "ok"
    assert pages[0]["accepted"] == 4
    assert _stored() == _expected_business_keys()  # the page is durable
    state = source_runs.source_state("fts", SCOPE)
    assert state["cursor"] != ""  # cursor advanced atomically with the page

    replay = _run_fts(fake)

    assert replay["status"] == "ok"
    assert replay.get("replayed") is True
    assert replay["accepted"] == 4
    assert fake.calls == 1  # the durable page was replayed, not refetched
    assert _stored() == _expected_business_keys()
    assert len(_stored()) == 4  # no duplicate rows
    assert len(_pages()) == 1
    runs = _runs()
    assert [(run["attempt"], run["status"]) for run in runs] == [(1, "interrupted"), (2, "ok")]


# ── 7. Identity collision ─────────────────────────────────────────────────


def test_identity_collision_is_partial_and_keeps_the_first_value():
    plans = [
        _plan(id=11, planVersion="9", locations=[{"iso3": "SDN"}], revisedRequirements=100.0, origRequirements=None),
        _plan(id=12, planVersion="9", locations=[{"iso3": "SDN"}], revisedRequirements=200.0, origRequirements=None),
    ]

    result = _run_fts(FakeFTSClient([_page(plans)]))

    assert result["status"] == "partial"
    assert result["collisions"] == 1
    assert result["accepted"] == 1
    assert _stored() == {("fts", "fts_requirements_revised", "SDN", "", "9", WINDOW): 100.0}
    run = _runs()[0]
    assert run["status"] == "partial"
    assert run["error_class"] == "identity_collision"
    assert run["error_detail"] != ""
    assert run["collisions"] == 1


# ── Truncated provider page (bounded page contract) ────────────────────────


def test_truncated_page_is_partial_and_flagged():
    page = _page(_two_plans(), may_be_truncated=True, plan_count=300)

    result = _run_fts(FakeFTSClient([page]))

    assert result["status"] == "partial"
    assert result["points"] == 4
    assert _stored() == _expected_business_keys()
    run = _runs()[0]
    assert run["status"] == "partial"
    assert run["error_class"] == "truncated_page"
    assert json.loads(run["cursor_after"])["may_be_truncated"] is True


def test_replay_of_a_partial_page_stays_partial_without_refetch():
    """A durable page that ended with rejected rows must not be replayed as ok."""
    plans = [
        _plan(id=1, locations=[{"iso3": "SDN"}], revisedRequirements=100.0, origRequirements=90.0),
        _plan(id=2, locations=[], revisedRequirements=10.0, origRequirements=10.0),  # rejected: no locations
    ]
    fake = FakeFTSClient([_page(plans)])
    first = _run_fts(fake)
    assert first["status"] == "partial"
    assert first["rejected"] == 1
    assert fake.calls == 1

    replay = _run_fts(fake)
    assert replay["status"] == "partial"
    assert replay.get("replayed") is True
    assert replay["error_class"] == "validation"
    assert fake.calls == 1  # durable page is not refetched
    assert len(_runs()) == 2
    assert source_runs.source_state("fts", SCOPE)["last_attempt_status"] == "partial"
    assert source_runs.source_state("fts", SCOPE)["last_success_at"] == ""


def _funding_by_round():
    """(indicator, round) -> value for every stored FTS row."""
    return {(key[1], key[4]): value for key, value in _stored().items() if key[0] == "fts"}


def _three_plans(**overrides):
    """Three single-country SDN plans with distinct rounds (3, 4, 5)."""
    return [
        _plan(id=1001, planVersion="3", locations=[{"iso3": "SDN"}], revisedRequirements=100.0, origRequirements=120.0),
        _plan(id=1002, planVersion="4", locations=[{"iso3": "SDN"}], revisedRequirements=100.0, origRequirements=120.0),
        _plan(id=1003, planVersion="5", locations=[{"iso3": "SDN"}], revisedRequirements=100.0, origRequirements=120.0),
    ]


def test_real_flow_run_stores_plan_round_and_all_funding_indicators(real_flows):
    plan = _plan(
        id=1514,
        planVersion={
            "id": 9001,
            "name": "Sudan HRP 2026",
            "code": "HSDN26",
            "startDate": "2026-01-01T00:00:00.000Z",
            "endDate": "2026-12-31T00:00:00.000Z",
        },
        categories=[{"name": "Humanitarian Response Plan", "group": "planType"}],
        locations=[{"iso3": "SDN"}],
        revisedRequirements=1_000_000.0,
        origRequirements=1_000_000.0,
    )
    fake = FakeFTSClient([_page([plan])], flows={1514: [_flow(1_716_000.0)]})

    result = _run_fts(fake)

    assert result["status"] == "ok"
    assert fake.flow_calls == [1514]
    assert _funding_by_round() == {
        ("fts_requirements_revised", "HSDN26"): 1_000_000.0,
        ("fts_requirements_original", "HSDN26"): 1_000_000.0,
        ("fts_funding_received_usd", "HSDN26"): 1_716_000.0,
        ("fts_funding_pledged_usd", "HSDN26"): 0.0,
        ("fts_funding_gap_usd", "HSDN26"): 0.0,
        ("fts_funding_coverage_pct", "HSDN26"): 171.6,
        ("fts_funding_donors_usd", "HSDN26"): 1_716_000.0,
    }


def test_one_flow_404_is_partial_country_skipped_and_others_are_stored(real_flows):
    fake = FakeFTSClient([_page(_three_plans())], flows={1002: [_error(404, "client")]})

    result = _run_fts(fake)

    assert result["status"] == "partial"
    assert result["error_class"] == "country_skipped"
    assert fake.flow_calls == [1001, 1002, 1003]
    received = {round_ for (indicator, round_) in _funding_by_round() if indicator == "fts_funding_received_usd"}
    assert received == {"3", "5"}


def test_rate_limit_on_second_flow_stops_further_flow_calls(real_flows):
    fake = FakeFTSClient([_page(_three_plans())], flows={1002: [_error(429, "rate_limit", retry_after=0)]})

    result = _run_fts(fake)

    assert result["status"] == "partial"
    assert result["error_class"] == "rate_limit"
    assert fake.flow_calls == [1001, 1002]
    stored = _funding_by_round()
    assert {round_ for (indicator, round_) in stored if indicator == "fts_requirements_revised"} == {"3", "4", "5"}
    assert {round_ for (indicator, round_) in stored if indicator == "fts_funding_received_usd"} == {"3"}


def test_all_flows_failing_keeps_requirements_and_reports_upstream_class(real_flows):
    flows = {plan_id: [_error(404, "client")] for plan_id in (1001, 1002, 1003)}
    fake = FakeFTSClient([_page(_three_plans())], flows=flows)

    result = _run_fts(fake)

    assert result["status"] == "partial"
    assert result["error_class"] == "client"
    stored = _funding_by_round()
    assert {indicator for (indicator, _round) in stored} == {"fts_requirements_revised", "fts_requirements_original"}


def test_replay_stays_partial_without_flow_calls_and_forced_run_recovers(real_flows):
    fake = FakeFTSClient([_page(_three_plans())], flows={1002: [_error(404, "client")]})
    first = _run_fts(fake)
    assert first["status"] == "partial"
    assert fake.flow_calls == [1001, 1002, 1003]

    replay = _run_fts(fake)
    assert replay["status"] == "partial"
    assert replay["replayed"] is True
    assert fake.calls == 1
    assert fake.flow_calls == [1001, 1002, 1003]

    fake._flows = {}
    forced = _run_fts(fake, force=True)
    assert forced["status"] == "ok"
    assert fake.flow_calls == [1001, 1002, 1003, 1001, 1002, 1003]
    assert ("fts_funding_received_usd", "4") in _funding_by_round()


def test_plan_list_rate_limit_with_long_retry_after_is_tried_once():
    fake = FakeFTSClient([_error(429, "rate_limit", retry_after=3600)])
    sleeps: list[float] = []

    result = _run_fts(fake, sleep=sleeps.append, max_attempts=3)

    assert result["status"] == "failed"
    assert result["error_class"] == "rate_limit"
    assert fake.calls == 1
    assert sleeps == []


def test_after_store_hook_failure_is_logged_and_does_not_change_the_outcome(monkeypatch):
    def broken_reconcile(*args, **kwargs):
        raise RuntimeError("reconcile unavailable")

    monkeypatch.setattr(ingest, "reconcile_fts_rounds", broken_reconcile)
    fake = FakeFTSClient([_page(_two_plans())])

    result = _run_fts(fake)

    assert result["status"] == "ok"
    assert result["points"] == 4


# ── Donor rotation and closing-year flow rotation ─────────────────────────────


def _coded_plans(count: int, year: int = YEAR):
    """``count`` single-country SDN plans, each with its own appeal code (HC01, HC02, ...)."""
    return [
        _plan(
            id=1000 + index,
            planVersion={
                "id": index,
                "name": f"Sudan plan {index}",
                "code": f"HC{index:02d}",
                "startDate": f"{year}-01-01T00:00:00.000Z",
                "endDate": f"{year}-12-31T00:00:00.000Z",
            },
            categories=[{"name": "Humanitarian Response Plan", "group": "planType"}],
            locations=[{"iso3": "SDN"}],
            revisedRequirements=1_000_000.0,
            origRequirements=1_000_000.0,
        )
        for index in range(1, count + 1)
    ]


def _donor_rows():
    return {key[4]: value for key, value in _stored().items() if key[0] == "fts" and key[1] == "fts_funding_donors_usd"}


def _cursor():
    return json.loads(source_runs.source_state("fts", SCOPE)["cursor"])


def test_eight_coded_plans_get_two_donor_calls_and_donor_rows():
    plans = _coded_plans(8)
    fake = FakeFTSClient([_page(plans)])

    result = _run_fts(fake)

    assert result["status"] == "ok"
    assert fake.donor_calls == [1001, 1002]  # all missing: ties break by plan id
    assert set(_donor_rows()) == {"HC01", "HC02"}
    assert _cursor()["donors_ok"] == 2
    assert _cursor()["donors_failed"] == 0


def test_second_forced_run_the_same_day_picks_the_next_two_plans():
    plans = _coded_plans(8)
    fake = FakeFTSClient([_page(plans)])
    _run_fts(fake)
    first = list(fake.donor_calls)

    _run_fts(fake, force=True)

    second = fake.donor_calls[len(first) :]
    assert len(second) == 2
    assert set(first).isdisjoint(second)
    assert len(_donor_rows()) == 4


def test_replayed_run_makes_no_donor_calls():
    fake = FakeFTSClient([_page(_coded_plans(8))])
    _run_fts(fake)
    calls_after_first = list(fake.donor_calls)

    replay = _run_fts(fake)

    assert replay["replayed"] is True
    assert fake.donor_calls == calls_after_first


def test_donor_failure_keeps_the_run_ok_and_is_recorded_for_the_rotation():
    plans = _coded_plans(8)  # two donor calls: the first fails, the second succeeds
    donors = {plans[0]["id"]: [_error(503, "server")]}
    fake = FakeFTSClient([_page(plans)], donors=donors)

    result = _run_fts(fake)

    assert result["status"] == "ok"
    assert result["rejected"] == 0
    assert set(_donor_rows()) == {"HC02"}
    cursor = _cursor()
    assert cursor["donors_failed"] == 1
    assert cursor["donors_ok"] == 1
    assert list(cursor["donor_failed_at"]) == [str(plans[0]["id"])]


def test_donor_rate_limit_stops_donor_calls_without_failing_the_run():
    plans = _coded_plans(8)
    fake = FakeFTSClient([_page(plans)], donors={plans[0]["id"]: [_error(429, "rate_limit", retry_after=0)]})

    result = _run_fts(fake)

    assert result["status"] == "ok"
    assert fake.donor_calls == [plans[0]["id"]]
    assert _cursor()["donors_failed"] == 0
    assert _cursor()["donor_failed_at"] == {}


def test_closing_year_flows_only_the_rotation_and_stays_ok(real_flows):
    plans = _coded_plans(8, year=2026)
    fake = FakeFTSClient([_page(plans)])

    result = _run_fts(fake, year=2026, scheduled_for="2027-01-05")

    assert result["status"] == "ok"
    assert len(fake.flow_calls) == 2
    assert len(set(fake.flow_calls)) == 2
    assert len(fake.donor_calls) == 2


def test_current_year_flows_every_plan(real_flows):
    plans = _coded_plans(8)
    fake = FakeFTSClient([_page(plans)])

    result = _run_fts(fake)

    assert result["status"] == "ok"
    assert len(fake.flow_calls) == 8


def test_closing_year_flow_failure_is_remembered_in_the_cursor(real_flows):
    plans = _coded_plans(1, year=2026)
    fake = FakeFTSClient([_page(plans)], flows={plans[0]["id"]: [_error(404, "client")]})

    result = _run_fts(fake, year=2026, scheduled_for="2027-01-05")

    assert result["status"] == "partial"
    assert list(_cursor()["flow_failed_at"]) == [str(plans[0]["id"])]


def test_current_year_flow_failure_is_not_remembered(real_flows):
    plans = _coded_plans(1, year=2026)
    fake = FakeFTSClient([_page(plans)], flows={plans[0]["id"]: [_error(404, "client")]})

    result = _run_fts(fake, year=2026, scheduled_for="2026-12-29")

    assert result["status"] == "partial"
    assert _cursor()["flow_failed_at"] == {}

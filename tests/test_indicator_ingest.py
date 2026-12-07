"""
Tests for datasources/ingest.py — source adapters into the tiered store.

No network: the FTS client and the DTM MCP tool are injected fakes, which is
exactly how the adapters are designed to run in tests.
"""

from datasources.ingest import (
    _extract_dtm_total,
    dtm_caseload_points,
    fts_plan_points,
)

# ── FTS: funding requirements ──────────────────────────────────────────────


class _FakeFTSClient:
    def __init__(self, plans, ok=True):
        self._plans = plans
        self._ok = ok

    def get_plans(self, year, limit=300):  # noqa: ARG002
        if not self._ok:
            return {"ok": False, "error": "boom"}
        return {"ok": True, "data": self._plans}


def _plan(**kw):
    base = {
        "id": 1001,
        "name": "Sudan HRP 2026",
        "plan_type": "HRP",
        "planVersion": "3",
        "origRequirements": 1000000,
        "revisedRequirements": 1200000,
        "years": [{"year": 2026, "updatedAt": "2026-10-15T00:00:00.000Z"}],
        "locations": [{"iso3": "SDN"}],
    }
    base.update(kw)
    return base


def test_fts_single_country_plan_maps_to_iso3():
    points = fts_plan_points(2026, client=_FakeFTSClient([_plan()]))
    indicators = {p.indicator: p for p in points}
    assert set(indicators) == {"fts_requirements_revised", "fts_requirements_original"}
    rev = indicators["fts_requirements_revised"]
    assert rev.country_iso3 == "SDN"
    assert rev.value == 1200000
    assert rev.unit == "USD"
    assert rev.measure_type == "flow"
    assert rev.source_tier == "tier_1_core"
    assert rev.round == "3"
    assert rev.meta["plan_id"] == "1001"


def test_fts_multi_country_plan_is_reg_not_split():
    """A regional plan must never be divided across countries."""
    plans = [
        _plan(
            id=2002,
            name="Sahel regional",
            revisedRequirements=9000000,
            locations=[{"iso3": "BFA"}, {"iso3": "MLI"}, {"iso3": "NER"}],
        )
    ]
    points = fts_plan_points(2026, client=_FakeFTSClient(plans))
    rev = next(p for p in points if p.indicator == "fts_requirements_revised")
    assert rev.country_iso3 == "REG"
    assert rev.value == 9000000  # unchanged, not divided
    assert set(rev.meta["countries"]) == {"BFA", "MLI", "NER"}


def test_fts_requires_year_match_single_country():
    plan = _plan()
    # location-level iso3 may be None for some entries
    plan["locations"] = [{"iso3": None}, {"iso3": "YEM"}]
    points = fts_plan_points(2026, client=_FakeFTSClient([plan]))
    assert {p.country_iso3 for p in points} == {"YEM"}


def test_fts_skips_plans_without_locations():
    points = fts_plan_points(2026, client=_FakeFTSClient([_plan(locations=[])]))
    assert points == []


def test_fts_failure_returns_empty():
    assert fts_plan_points(2026, client=_FakeFTSClient([], ok=False)) == []


def test_fts_ignores_non_numeric_amounts():
    plans = [_plan(revisedRequirements="not-a-number", origRequirements=None)]
    assert fts_plan_points(2026, client=_FakeFTSClient(plans)) == []


# ── DTM: IDP caseload via MCP tool ─────────────────────────────────────────


def test_dtm_dict_payload_total():
    def call_tool(name, args):
        assert name == "get_current_caseload"
        assert args["admin0_pcode"] == "SDN"
        return {"total": 1234567, "round": 12}

    points = dtm_caseload_points(call_tool, ["SDN"], "2026-11-30")
    assert len(points) == 1
    p = points[0]
    assert (p.source, p.indicator) == ("iom_dtm", "dtm_idp_caseload")
    assert p.value == 1234567
    assert p.unit == "individuals"
    assert p.measure_type == "stock"
    assert p.source_tier == "tier_1_core"
    assert p.round == "12"


def test_dtm_rows_payload_sums_within_one_round_only():
    """Rows are summed only inside the returned round — never across rounds."""

    def call_tool(_name, _args):
        return {"rows": [{"individuals": 1000, "round": 12}, {"individuals": 500, "round": 12}]}

    points = dtm_caseload_points(call_tool, ["YEM"], "2026-11-30")
    assert points[0].value == 1500
    assert points[0].round == "12"


def test_dtm_text_payload_extraction():
    def call_tool(_name, _args):
        return "Sudan\nRound 12\nTotal IDPs: 2,345,678 individuals\n"

    points = dtm_caseload_points(call_tool, ["SDN"], "2026-11-30")
    assert points[0].value == 2345678
    assert points[0].round == "12"


def test_dtm_unknown_payload_is_skipped_not_guessed():
    points = dtm_caseload_points(lambda *_a: {"weird": "shape"}, ["SDN"], "2026-11-30")
    assert points == []


def test_dtm_one_failing_country_does_not_stop_sweep():
    def call_tool(_name, args):
        if args["admin0_pcode"] == "YEM":
            raise RuntimeError("tool exploded")
        return {"total": 10, "round": 1}

    points = dtm_caseload_points(call_tool, ["YEM", "SDN"], "2026-11-30")
    assert [p.country_iso3 for p in points] == ["SDN"]


def test_dtm_total_extraction_helper_shapes():
    assert _extract_dtm_total(None) == (None, "")
    assert _extract_dtm_total({"value": "42"})[0] == 42.0
    assert _extract_dtm_total({"caseload": 7, "round_id": "R9"}) == (7.0, "R9")


# ── DTM prose numbers: decimal handling must be conservative ──────────────


def test_dtm_decimal_amounts_are_rejected_not_mangled():
    from datasources.ingest import _extract_total_from_text

    # The old code stripped both ',' and '.', turning a decimal into a
    # 100x-inflated integer (2,345,678.50 -> 234,567,850). A wrong tier-1
    # caseload is worse than a missing one: reject.
    assert _extract_total_from_text("Total affected: 2,345,678.50")[0] is None
    assert _extract_total_from_text("Total: 1234.56 individuals")[0] is None
    assert _extract_total_from_text("Total: 2.345.678")[0] is None


def test_dtm_plain_thousands_and_european_thousands_still_parse():
    from datasources.ingest import _extract_total_from_text

    assert _extract_total_from_text("Total IDPs: 2,345,678 individuals") == (2345678.0, "")
    # Single dot with a 3-digit tail and a short head = thousands separator.
    assert _extract_total_from_text("Total: 1.234 individuals")[0] == 1234.0


# ── HDX: one resource per country/period, no sub-national fallback ────────


class _FakeHDXTwoResources:
    """Same country/period covered by two resources with overlapping rows."""

    def get_idps_sync(self, limit=10000, offset=0, location_code=None):  # noqa: ARG002
        return _HDXResult(
            [
                {"resource_hdx_id": "res-b", "population": 5_900_000, "reference_period_end": "2026-06-30"},
                {"resource_hdx_id": "res-a", "population": 3_000_000, "reference_period_end": "2026-06-30"},
                {"resource_hdx_id": "res-a", "population": 2_000_000, "reference_period_end": "2026-06-30"},
            ]
        )

    def get_refugees_sync(self, limit=10000, offset=0, **kw):  # noqa: ARG002
        return _HDXResult(
            [
                # Tie on row count (1 vs 1): the smaller resource id must win.
                {"resource_hdx_id": "res-z", "population": 7_000_000, "reference_period_end": "2026-06-30"},
                {"resource_hdx_id": "res-k", "population": 5_000_000, "reference_period_end": "2026-06-30"},
            ]
        )

    def get_returnees_sync(self, limit=10000, offset=0, **kw):  # noqa: ARG002
        return _HDXResult([])


def test_hdx_two_resources_same_period_select_one_not_double_count():
    from datasources.ingest import hdx_displacement_points

    points = hdx_displacement_points(client=_FakeHDXTwoResources(), countries=("UKR",))
    by_key = {p.indicator: p for p in points}
    # res-b has 1 row, res-a has 2: res-a wins -> 3.0M + 2.0M. Summing both
    # resources would give 10.9M; picking res-b alone would give 5.9M.
    assert by_key["hdx_idps_total"].value == 5_000_000
    # Tie on rows: res-k (smaller id) beats res-z.
    assert by_key["hdx_refugees_hosted"].value == 5_000_000


def test_hdx_subnational_only_rows_produce_no_point():
    """No fallback that drops the admin_level=0 filter (it silently summed
    incompatible sub-national rows)."""

    class _Client:
        def get_idps_sync(self, limit=10000, offset=0, **kw):  # noqa: ARG002
            return _HDXResult(
                [{"resource_hdx_id": "r", "population": 900, "reference_period_end": "2026-06-30", "admin_level": 1}]
            )

        def get_refugees_sync(self, limit=10000, offset=0, **kw):  # noqa: ARG002
            return _HDXResult([])

        def get_returnees_sync(self, limit=10000, offset=0, **kw):  # noqa: ARG002
            return _HDXResult([])

    from datasources.ingest import hdx_displacement_points

    assert hdx_displacement_points(client=_Client(), countries=("UKR",)) == []


# ── UNHCR: follow max_pages instead of truncating at page 1 ───────────────


class _FakeUNHCRPaged:
    """UKR 2025 split over two pages; other filters return nothing."""

    def __init__(self):
        self.calls = []

    def population(self, *, year=None, coo_iso="", limit=100, page=1):  # noqa: ARG002
        self.calls.append((year, coo_iso, page))
        if year != 2025 or coo_iso != "UKR":
            return {"ok": True, "items": []}
        if page == 1:
            return {"ok": True, "items": [{"refugees": 100}], "max_pages": 2}
        if page == 2:
            return {"ok": True, "items": [{"refugees": 200}], "max_pages": 2}
        return {"ok": True, "items": []}


def test_unhcr_paging_sums_all_pages(monkeypatch):
    from datetime import UTC, datetime

    from datasources.ingest import unhcr_displacement_points

    monkeypatch.setattr(
        "datasources.ingest.datetime",
        type("D", (), {"now": staticmethod(lambda tz=None: datetime(2026, 12, 2, tzinfo=UTC))}),
    )
    client = _FakeUNHCRPaged()
    points = unhcr_displacement_points(countries=("UKR",), client=client)
    refugees = next(p for p in points if p.indicator == "unhcr_refugees_origin")
    assert refugees.value == 300.0  # 100 (page 1) + 200 (page 2), not truncated
    assert (2025, "UKR", 2) in client.calls  # max_pages followed
    assert all(c[2] <= 2 for c in client.calls)  # never past max_pages


def test_unhcr_paging_caps_pages():
    from datasources.ingest import unhcr_displacement_points

    class _Runaway:
        def population(self, *, year=None, coo_iso="", limit=100, page=1):  # noqa: ARG002
            return {"ok": True, "items": [{"refugees": 1}], "max_pages": 10**6}

    points = unhcr_displacement_points(countries=("UKR",), client=_Runaway())
    refugees = next(p for p in points if p.indicator == "unhcr_refugees_origin")
    assert refugees.value == 20.0  # hard cap: 20 pages x 1 row


# ── End-to-end into the store ──────────────────────────────────────────────


def test_adapters_write_into_store(tmp_path, monkeypatch):
    from datasources import indicators

    db = tmp_path / "indicators.db"
    monkeypatch.setattr(indicators, "db_path", lambda: str(db), raising=False)
    indicators.reset_schema_cache()
    try:
        points = fts_plan_points(2026, client=_FakeFTSClient([_plan()]))
        points += dtm_caseload_points(lambda *_a: {"total": 5, "round": 2}, ["SDN"], "2026-11-30")
        res = indicators.store_points(points)
        assert res["stored"] == 3 and res["skipped"] == 0

        rows = indicators.latest(country_iso3="SDN")
        assert {r["source"] for r in rows} == {"fts", "iom_dtm"}
        tier1 = indicators.latest(tier="tier_1_core")
        assert len(tier1) == 3
    finally:
        indicators.reset_schema_cache()


def test_fts_as_of_is_plan_period_end_not_edit_timestamp():
    """years[].updatedAt is a record-edit date (often years old) — never as_of."""
    plans = [
        _plan(
            years=[{"year": 2026, "updatedAt": "2016-02-23T00:00:00.000Z"}],
            planVersion={"id": 8351, "version": "3"},
        )
    ]
    points = fts_plan_points(2026, client=_FakeFTSClient(plans))
    rev = next(p for p in points if p.indicator == "fts_requirements_revised")
    # The plan period end is capped at today: for the current year -12-31 is
    # still in the future and would make every freshness gate vacuous.
    from datetime import date

    assert rev.as_of_date == min(date.today().isoformat(), "2026-12-31")
    # round must be a short version label, never a serialized dict
    assert rev.round in ("3", "8351")
    assert "{" not in rev.round


def test_fts_past_year_keeps_period_end():
    """A past year's period end is already in the past — keep it as anchor."""
    points = fts_plan_points(2024, client=_FakeFTSClient([_plan()]))
    rev = next(p for p in points if p.indicator == "fts_requirements_revised")
    assert rev.as_of_date == "2024-12-31"


def test_dtm_content_block_list_and_json_text(monkeypatch):
    """Real remote shape: [{"type":"text","text":"{...json...}"}]."""
    payload = [
        {
            "type": "text",
            "text": (
                '{"summary":"3,061,922 IDPs in Afghanistan as of 31 January 2026 '
                "(IOM DTM, operation 'Climate and mobility', round 3).\","
                '"value":3061922,"round":3}'
            ),
        }
    ]
    points = dtm_caseload_points(lambda *_a: payload, ["AFG"], "2026-12-01")
    assert len(points) == 1
    p = points[0]
    assert p.value == 3061922.0
    assert p.as_of_date == "2026-01-31"  # parsed from "as of 31 January 2026"
    assert p.round == "3"


def test_dtm_no_data_message_is_skipped(monkeypatch):
    """'No data is not zero displacement' — never store a 0 for it."""
    payload = [
        {
            "type": "text",
            "text": (
                "DTM's country list includes Yemen, but the API publishes no IDP "
                "figures for it (searched by name and by code YEM). No data is not "
                "zero displacement."
            ),
        }
    ]
    assert dtm_caseload_points(lambda *_a: payload, ["YEM"], "2026-12-01") == []


# ── HDX displacement ingest ────────────────────────────────────────────────


class _HDXResult:
    def __init__(self, rows):
        self.success = True
        self.data = {"data": rows}
        self.error = None


class _FakeHDXClient:
    """One country with two periods; the newest period has two demographic rows."""

    def __init__(self):
        self.calls = 0

    def _rows(self, code):
        if code != "UKR":
            return []
        return [
            {
                "location_code": "UKR",
                "asylum_location_code": "POL",
                "origin_location_code": "UKR",
                "population": 100,
                "reference_period_end": "2024-12-31T23:59:59",
            },
            {
                "location_code": "UKR",
                "asylum_location_code": "POL",
                "origin_location_code": "UKR",
                "population": 3_000_000,
                "reference_period_end": "2026-06-30T00:00:00",
            },
            {
                "location_code": "UKR",
                "asylum_location_code": "POL",
                "origin_location_code": "UKR",
                "population": 2_000_000,
                "reference_period_end": "2026-06-30T00:00:00",
            },
        ]

    def get_idps_sync(self, limit=10000, offset=0, location_code=None):
        self.calls += 1
        return _HDXResult(self._rows(location_code)[offset : offset + limit])

    def get_refugees_sync(self, limit=10000, offset=0, asylum_location_code=None, origin_location_code=None):
        self.calls += 1
        return _HDXResult(self._rows(asylum_location_code or origin_location_code)[offset : offset + limit])

    def get_returnees_sync(self, limit=10000, offset=0, origin_location_code=None):
        self.calls += 1
        return _HDXResult(self._rows(origin_location_code)[offset : offset + limit])


def test_hdx_displacement_points_sums_newest_period_per_country():
    from datasources.ingest import hdx_displacement_points

    points = hdx_displacement_points(client=_FakeHDXClient(), countries=("UKR", "SDN"))
    by_key = {(p.indicator, p.country_iso3): p for p in points}
    # Newest period (2026-06-30) summed: 3.0M + 2.0M — the older 100 row is ignored.
    assert by_key[("hdx_idps_total", "UKR")].value == 5_000_000
    assert by_key[("hdx_idps_total", "UKR")].as_of_date == "2026-06-30"
    assert by_key[("hdx_idps_total", "UKR")].source_tier == "tier_1_core"
    assert by_key[("hdx_idps_total", "UKR")].measure_type == "stock"
    assert by_key[("hdx_refugees_hosted", "UKR")].value == 5_000_000
    assert by_key[("hdx_refugees_origin", "UKR")].value == 5_000_000
    assert by_key[("hdx_returnees_total", "UKR")].value == 5_000_000
    assert not any(p.country_iso3 == "SDN" for p in points)


def test_hdx_displacement_points_without_data_is_empty():
    from datasources.ingest import hdx_displacement_points

    class _Failing:
        success = False
        data = None
        error = "no key"

    class _Client:
        def get_idps_sync(self, **kw):
            return _Failing()

        def get_refugees_sync(self, **kw):
            return _Failing()

        def get_returnees_sync(self, **kw):
            return _Failing()

    assert hdx_displacement_points(client=_Client(), countries=("UKR",)) == []


class _FakeUNHCR:
    def __init__(self):
        self.calls = []

    def population(self, *, year=None, coo_iso="", limit=100, page=1):
        self.calls.append((year, coo_iso))
        if coo_iso != "UKR" or year != 2025:
            return {"ok": True, "items": []}
        return {
            "ok": True,
            "items": [
                {
                    "year": 2025,
                    "coo_iso": "UKR",
                    "refugees": 5_224_131,
                    "asylum_seekers": 26_583,
                    "idps": 3_712_000,
                    "returned_refugees": 139_251,
                    "returned_idps": 579_000,
                    "ooc": 738_502,
                    "stateless": 0,
                }
            ],
        }


def test_unhcr_displacement_points_use_newest_year(monkeypatch):
    from datetime import UTC, datetime

    from datasources.ingest import unhcr_displacement_points

    monkeypatch.setattr(
        "datasources.ingest.datetime",
        type("D", (), {"now": staticmethod(lambda tz=None: datetime(2026, 12, 2, tzinfo=UTC))}),
    )
    points = unhcr_displacement_points(countries=("UKR", "SDN"), client=_FakeUNHCR())
    by_key = {(p.indicator, p.country_iso3): p for p in points}
    assert by_key[("unhcr_refugees_origin", "UKR")].value == 5_224_131
    assert by_key[("unhcr_idps", "UKR")].value == 3_712_000
    assert by_key[("unhcr_returned_idps", "UKR")].value == 579_000
    assert by_key[("unhcr_refugees_origin", "UKR")].as_of_date == "2025-12-31"
    assert by_key[("unhcr_refugees_origin", "UKR")].source == "unhcr_population"
    assert by_key[("unhcr_refugees_origin", "UKR")].source_tier == "tier_1_core"
    assert not any(p.country_iso3 == "SDN" for p in points)


# ── Provenance per adapter (Faz 1 / PR 1.1) ────────────────────────────────


def test_fts_points_carry_plan_url_and_year_period():
    from datasources.ingest import fts_points_and_rejects

    pts, _ = fts_points_and_rejects([_plan(id=1234)], 2026, anchor_date="2026-12-07")
    assert pts
    assert {p.source_url for p in pts} == {"https://fts.unocha.org/plans/1234/summary"}
    assert {(p.reference_period_start, p.reference_period_end) for p in pts} == {("2026-01-01", "2026-12-31")}


def test_fts_plan_without_id_leaves_url_to_registry_fallback():
    from datasources.ingest import fts_points_and_rejects

    pts, _ = fts_points_and_rejects([_plan(id=None)], 2026, anchor_date="2026-12-07")
    assert pts and {p.source_url for p in pts} == {""}


def test_hdx_points_carry_endpoint_url_without_credentials():
    from datasources.ingest import hdx_displacement_points

    pts = hdx_displacement_points(client=_FakeHDXClient(), countries=("UKR",))
    urls = {p.indicator: p.source_url for p in pts}
    base = "https://hapi.humdata.org/api/v2/affected-people/"
    assert urls == {
        "hdx_idps_total": base + "idps?location_code=UKR",
        "hdx_refugees_hosted": base + "refugees-persons-of-concern?asylum_location_code=UKR",
        "hdx_refugees_origin": base + "refugees-persons-of-concern?origin_location_code=UKR",
        "hdx_returnees_total": base + "returnees?origin_location_code=UKR",
    }
    for p in pts:
        assert "app_identifier" not in p.source_url.lower()
        assert p.reference_period_start <= p.reference_period_end == p.as_of_date


def test_hdx_period_start_comes_from_chosen_rows():
    from datasources.ingest import hdx_displacement_points

    class _Client:
        def get_idps_sync(self, limit=10000, offset=0, **kw):  # noqa: ARG002
            return _HDXResult(
                [
                    {
                        "resource_hdx_id": "r",
                        "population": 10,
                        "reference_period_start": "2026-01-01T00:00:00",
                        "reference_period_end": "2026-06-30T00:00:00",
                    },
                    {
                        "resource_hdx_id": "r",
                        "population": 20,
                        "reference_period_start": "2026-03-01T00:00:00",
                        "reference_period_end": "2026-06-30T00:00:00",
                    },
                ]
            )

        def get_refugees_sync(self, limit=10000, offset=0, **kw):  # noqa: ARG002
            return _HDXResult([])

        def get_returnees_sync(self, limit=10000, offset=0, **kw):  # noqa: ARG002
            return _HDXResult([])

    (point,) = hdx_displacement_points(client=_Client(), countries=("UKR",))
    assert (point.reference_period_start, point.reference_period_end) == ("2026-01-01", "2026-06-30")


def test_unhcr_points_carry_api_url_and_year_period(monkeypatch):
    from datetime import UTC, datetime

    from datasources.ingest import unhcr_displacement_points

    monkeypatch.setattr(
        "datasources.ingest.datetime",
        type("D", (), {"now": staticmethod(lambda tz=None: datetime(2026, 12, 2, tzinfo=UTC))}),
    )
    points = unhcr_displacement_points(countries=("UKR",), client=_FakeUNHCR())
    assert points
    for p in points:
        assert p.source_url == "https://api.unhcr.org/population/v1/population/?year=2025&coo_iso=UKR"
        assert (p.reference_period_start, p.reference_period_end) == ("2025-01-01", "2025-12-31")


def test_dtm_points_period_is_as_of_and_url_left_to_registry():
    (point,) = dtm_caseload_points(lambda *_a: {"total": 5, "round": 2}, ["SDN"], "2026-11-30")
    assert point.source_url == ""
    assert (point.reference_period_start, point.reference_period_end) == (point.as_of_date, point.as_of_date)


def test_adapter_points_store_with_complete_provenance(tmp_path, monkeypatch):
    from datasources import indicators
    from datasources.ingest import hdx_displacement_points

    db = tmp_path / "indicators.db"
    monkeypatch.setattr(indicators, "db_path", lambda: str(db), raising=False)
    indicators.reset_schema_cache()
    try:
        points = fts_plan_points(2026, client=_FakeFTSClient([_plan()]))
        points += dtm_caseload_points(lambda *_a: {"total": 5, "round": 2}, ["SDN"], "2026-11-30")
        points += hdx_displacement_points(client=_FakeHDXClient(), countries=("UKR",))
        res = indicators.store_points(points)
        assert res["skipped"] == 0 and res["stored"] == len(points)
        for row in indicators.latest(limit=500):
            assert row["source_url"].startswith("https://")
            assert row["reference_period_start"] and row["reference_period_end"] and row["fetched_at"]
    finally:
        indicators.reset_schema_cache()

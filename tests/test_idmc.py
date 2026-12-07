"""IDMC GIDD integration: XLSX parsing, latest-year selection and ingestion."""

import io
from datetime import UTC, datetime

from openpyxl import Workbook

from reliefweb_api.idmc_client import FIELDS, parse_gidd_workbook


def _workbook_bytes() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "1_Displacement_data"
    ws.append(
        [
            "ISO3",
            "Name",
            "Year",
            "Conflict Stock Displacement",
            "Conflict Stock Displacement (Raw)",
            "Conflict Internal Displacements",
            "Conflict Internal Displacements (Raw)",
            "Disaster Internal Displacements",
            "Disaster Internal Displacements (Raw)",
            "Disaster Stock Displacement",
            "Disaster Stock Displacement (Raw)",
        ]
    )
    ws.append(["UKR", "Ukraine", 2024, 3665000, 3665123, 306000, 305999, 760, 760, None, None])
    ws.append(["UKR", "Ukraine", 2023, 3500000, 3500000, 100000, 100000, 500, 500, None, None])
    ws.append(["SDN", "Sudan", 2024, 9000000, 9000000, 1200000, 1200000, 100, 100, None, None])
    ws.append(["X", "Bad", 2024, 1, 1, 1, 1, 1, 1, 1, 1])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parse_gidd_workbook_reads_curated_columns():
    rows = parse_gidd_workbook(_workbook_bytes())
    assert len(rows) == 3  # the two-letter ISO row is skipped
    ukr = [r for r in rows if r["iso3"] == "UKR" and r["year"] == 2024][0]
    assert ukr["conflict_idps"] == 3665000
    assert ukr["conflict_new_displacements"] == 306000
    assert ukr["disaster_new_displacements"] == 760
    assert ukr["disaster_idps"] is None
    assert set(FIELDS) == {
        "conflict_idps",
        "conflict_new_displacements",
        "disaster_idps",
        "disaster_new_displacements",
    }


def test_latest_by_country_filters_and_sorts():
    from reliefweb_api.idmc_tools import latest_by_country

    rows = parse_gidd_workbook(_workbook_bytes())
    top = latest_by_country(rows, limit=5)
    assert [r["iso3"] for r in top][:2] == ["SDN", "UKR"]
    assert top[1]["year"] == 2024
    one = latest_by_country(rows, "UKR")
    assert len(one) == 1 and one[0]["conflict_idps"] == 3665000


class _FakeIDMC:
    def fetch_rows(self):
        return {"ok": True, "rows": parse_gidd_workbook(_workbook_bytes()), "count": 3}


def test_idmc_displacement_points_builds_tier1_points(monkeypatch):
    from datasources.ingest import idmc_displacement_points

    monkeypatch.setattr(
        "datasources.ingest.datetime",
        type("D", (), {"now": staticmethod(lambda tz=None: datetime(2026, 12, 3, tzinfo=UTC))}),
    )
    points = idmc_displacement_points(client=_FakeIDMC())
    by_key = {(p.indicator, p.country_iso3): p for p in points}
    assert by_key[("idmc_idps_conflict", "UKR")].value == 3665000
    assert by_key[("idmc_idps_conflict", "UKR")].as_of_date == "2024-12-31"
    assert by_key[("idmc_idps_conflict", "UKR")].source_tier == "tier_1_core"
    assert by_key[("idmc_idps_conflict", "UKR")].measure_type == "stock"
    assert by_key[("idmc_new_displacements_conflict", "UKR")].measure_type == "flow"
    assert ("idmc_idps_disaster", "UKR") not in by_key  # zero/None skipped
    assert by_key[("idmc_idps_conflict", "SDN")].value == 9000000
    ukr = by_key[("idmc_idps_conflict", "UKR")]
    assert (ukr.reference_period_start, ukr.reference_period_end) == ("2024-01-01", "2024-12-31")
    assert ukr.source_url == ""  # dataset-level: registry citation_url fallback


def test_idmc_tool_returns_latest_rows():
    from reliefweb_api.idmc_tools import IDMC_TOOLS, init_idmc_client

    init_idmc_client()
    from reliefweb_api import idmc_client

    idmc_client._client._cache.set({"ok": True, "rows": parse_gidd_workbook(_workbook_bytes())})
    payload = IDMC_TOOLS[0].invoke({"iso3": "SDN"})
    import json

    data = json.loads(payload)
    assert data["ok"] is True
    assert data["tier"] == "tier_1_core"
    assert data["rows"][0]["iso3"] == "SDN"
    assert data["rows"][0]["conflict_idps"] == 9000000

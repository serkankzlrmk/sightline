"""
Tests for sightline_read.indicator_match: a figure in a draft claim checked against
the indicator store (confirmed, country_unclear or no_match).

Runs on a temporary indicator store, no network.
"""

import sqlite3

import pytest

from datasources import indicators as ind_store
from sightline_read import indicator_match, verify

FTS_URL = "https://fts.unocha.org/plans/1100/summary"
DTM_URL = "https://dtm.iom.int/"
TODAY = "2026-12-20"


@pytest.fixture()
def store(tmp_path):
    path = tmp_path / "indicators.db"
    ind_store.configure(str(path))
    try:
        yield path
    finally:
        ind_store.configure("")


def _point(value, **overrides):
    fields = {
        "source": "fts",
        "indicator": "fts_requirements_usd",
        "country_iso3": "SDN",
        "value": value,
        "unit": "USD",
        "source_url": FTS_URL,
        "as_of_date": TODAY,
        "source_tier": "tier_1_core",
    }
    fields.update(overrides)
    return ind_store.IndicatorPoint(**fields)


def _dtm(value, country, **overrides):
    fields = {
        "source": "dtm",
        "indicator": "dtm_idp_caseload",
        "unit": "people",
        "source_url": DTM_URL,
    }
    fields.update(overrides)
    return _point(value, country_iso3=country, **fields)


def _claim(text):
    mentions, _ignored = verify.extract_numbers(text)
    return mentions[0]


def _match(url, text, countries=()):
    table = indicator_match.load([url])
    assert table is not None
    return table.match(url, _claim(text), set(countries))


# ── Figures against an FTS plan (scoped URL: no country needed) ────────────


def test_exact_figure_is_confirmed(store):
    ind_store.store_points([_point(8594507)])
    assert _match(FTS_URL, "8,594,507") == "confirmed"


def test_rounded_million_is_confirmed_with_two_digits(store):
    ind_store.store_points([_point(8594507)])
    assert _match(FTS_URL, "8.6 million") == "confirmed"


def test_one_digit_million_is_not_rounded(store):
    ind_store.store_points([_point(8594507)])
    assert _match(FTS_URL, "9 million") == "no_match"


def test_percent_claim_does_not_match_usd_row(store):
    ind_store.store_points([_point(40)])
    assert _match(FTS_URL, "40%") == "no_match"


def test_percent_row_matches_percent_claim_only(store):
    ind_store.store_points([_point(8.2, unit="percent")])
    assert _match(FTS_URL, "8.2%") == "confirmed"


def test_non_percent_claim_never_matches_percent_row(store):
    ind_store.store_points([_point(8594507, unit="percent")])
    assert _match(FTS_URL, "8,594,507") == "no_match"


def test_plain_figure_under_100_never_confirms(store):
    ind_store.store_points([_point(42)])
    assert _match(FTS_URL, "42") == "no_match"


def test_decimal_row_does_not_confirm_its_thousands_reading(store):
    # 1.234 is read as a decimal; its thousands reading (1234) is not a figure of the row.
    ind_store.store_points([_point(1.234)])
    assert _match(FTS_URL, "1234") == "no_match"


def test_query_value_equal_to_row_iso3_scopes_the_url(store):
    url = "https://example.org/data?iso3=SDN"
    ind_store.store_points([_point(1234567, source_url=url, source="dtm", indicator="dtm_idp_caseload")])
    assert _match(url, "1,234,567") == "confirmed"


# ── Shared DTM URL: needs exactly one named country ────────────────────────


@pytest.fixture()
def shared_store(store):
    ind_store.store_points([_dtm(1234567, "SDN"), _dtm(987654, "AFG")])


def test_shared_url_right_country_is_confirmed(shared_store):
    assert _match(DTM_URL, "1,234,567", ["SDN"]) == "confirmed"


def test_shared_url_wrong_country_is_no_match(shared_store):
    assert _match(DTM_URL, "1,234,567", ["AFG"]) == "no_match"


def test_shared_url_without_country_is_unclear(shared_store):
    assert _match(DTM_URL, "1,234,567") == "country_unclear"


def test_shared_url_two_countries_is_unclear(shared_store):
    assert _match(DTM_URL, "1,234,567", ["SDN", "AFG"]) == "country_unclear"


def test_shared_url_with_one_country_in_store_is_still_unclear(store):
    ind_store.store_points([_dtm(1234567, "SDN")])
    assert _match(DTM_URL, "1,234,567") == "country_unclear"


# ── Rows that must not be used ─────────────────────────────────────────────


def test_stale_reading_is_ignored(store):
    ind_store.store_points(
        [
            _point(500, as_of_date="2026-12-20"),
            _point(1234567, as_of_date="2026-11-01"),
        ]
    )
    assert _match(FTS_URL, "1,234,567") == "no_match"


def test_reading_within_fourteen_days_of_newest_is_used(store):
    ind_store.store_points(
        [
            _point(500, as_of_date="2026-12-20"),
            _point(1234567, as_of_date="2026-12-10"),
        ]
    )
    assert _match(FTS_URL, "1,234,567") == "confirmed"


def test_tier_3_telemetry_is_ignored(store):
    ind_store.store_points([_point(1234567, source_tier="tier_3_telemetry")])
    assert _match(FTS_URL, "1,234,567") == "no_match"


def test_donor_breakdown_is_ignored(store):
    ind_store.store_points([_point(1234567, indicator="fts_funding_donors_usd")])
    assert _match(FTS_URL, "1,234,567") == "no_match"


def test_admin_level_row_is_ignored(store):
    ind_store.store_points([_point(1234567, admin_pcode="SD01")])
    assert _match(FTS_URL, "1,234,567") == "no_match"


def test_null_value_is_ignored(store):
    ind_store.store_points([_point(None, value_text="n/a")])
    assert _match(FTS_URL, "1,234,567") == "no_match"


# ── Store missing or unreadable ────────────────────────────────────────────


def test_missing_store_loads_as_none_and_is_not_created(tmp_path):
    path = tmp_path / "absent.db"
    ind_store.configure(str(path))
    try:
        assert indicator_match.load([FTS_URL]) is None
    finally:
        ind_store.configure("")
    assert not path.exists()


def test_store_that_is_not_a_database_loads_as_none(tmp_path):
    path = tmp_path / "broken.db"
    path.write_bytes(b"not a sqlite database" * 100)
    ind_store.configure(str(path))
    try:
        assert indicator_match.load([FTS_URL]) is None
    finally:
        ind_store.configure("")


def test_store_without_indicator_table_loads_as_none(tmp_path):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    ind_store.configure(str(path))
    try:
        assert indicator_match.load([FTS_URL]) is None
    finally:
        ind_store.configure("")


def test_a_new_dtm_round_replaces_the_one_before(tmp_path):
    ind_store.configure(str(tmp_path / "indicators.db"))
    try:
        ind_store.store_points(
            [
                ind_store.IndicatorPoint(
                    source="iom_dtm",
                    indicator="dtm_idp_caseload",
                    country_iso3="SDN",
                    value=value,
                    unit="individuals",
                    source_url="https://dtm.iom.int/",
                    as_of_date=date,
                    round=number,
                    source_tier="tier_1_core",
                )
                for value, date, number in ((6111222, "2026-02-01", "17"), (8594507, "2026-12-20", "22"))
            ]
        )
        table = indicator_match.load(["https://dtm.iom.int/"])
    finally:
        ind_store.configure("")
    assert [row.value for row in table.rows] == [8594507]

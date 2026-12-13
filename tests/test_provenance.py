"""Provenance rules: source_url, reference period and fetched_at (Faz 1 / PR 1.1)."""

import pytest

from datasources import provenance as pv
from datasources.registry import SOURCES, get_source


def test_https_url_accepted():
    assert (
        pv.validate_source_url(" https://fts.unocha.org/plans/1/summary ") == "https://fts.unocha.org/plans/1/summary"
    )


@pytest.mark.parametrize(
    "url",
    ["", "http://x.org/a", "ftp://x.org", "https:///nohost", "https://x.org/" + "a" * 2050],
)
def test_invalid_url_rejected(url):
    with pytest.raises(ValueError):
        pv.validate_source_url(url)


@pytest.mark.parametrize("q", ["app_identifier=abc", "APPNAME=sightline", "api_key=1", "token=t", "Key=k"])
def test_credential_query_param_rejected(q):
    with pytest.raises(ValueError, match="credential"):
        pv.validate_source_url(f"https://hapi.humdata.org/api/v2/x?location_code=SDN&{q}")


def test_registry_citation_is_fallback():
    assert pv.resolve_source_url("fts", "") == get_source("fts").citation_url


def test_explicit_url_wins_over_citation():
    url = "https://fts.unocha.org/plans/9/summary"
    assert pv.resolve_source_url("fts", url) == url


def test_unknown_source_without_url_rejected():
    with pytest.raises(ValueError):
        pv.resolve_source_url("not_a_source", "")


def test_reference_period_defaults_to_as_of():
    assert pv.resolve_reference_period("2026-11-30", "", "") == ("2026-11-30", "2026-11-30")


def test_reference_period_start_after_end_rejected():
    with pytest.raises(ValueError):
        pv.resolve_reference_period("2026-11-30", "2026-12-01", "2026-11-01")


def test_reference_period_invalid_date_rejected():
    with pytest.raises(ValueError):
        pv.resolve_reference_period("2026-11-30", "2026-13-01", "")


def test_future_reference_period_end_accepted():
    assert pv.resolve_reference_period("2026-12-07", "2027-01-01", "2027-12-31") == ("2027-01-01", "2027-12-31")


def test_fetched_at_defaults_to_now():
    assert pv.resolve_fetched_at("", "2026-12-07T10:00:00+00:00") == "2026-12-07T10:00:00+00:00"


def test_fetched_at_naive_is_utc():
    assert pv.resolve_fetched_at("2026-12-01T00:00:00", "2026-12-07T10:00:00+00:00") == "2026-12-01T00:00:00+00:00"


def test_fetched_at_zulu_and_offset_normalised():
    now = "2026-12-07T10:00:00+00:00"
    assert pv.resolve_fetched_at("2026-12-01T00:00:00Z", now) == "2026-12-01T00:00:00+00:00"
    assert pv.resolve_fetched_at("2026-12-01T03:00:00+03:00", now) == "2026-12-01T00:00:00+00:00"


def test_fetched_at_future_rejected():
    with pytest.raises(ValueError):
        pv.resolve_fetched_at("2026-12-07T10:06:00+00:00", "2026-12-07T10:00:00+00:00")


def test_fetched_at_garbage_rejected():
    with pytest.raises(ValueError):
        pv.resolve_fetched_at("yesterday", "2026-12-07T10:00:00+00:00")


def test_every_source_has_https_citation_url():
    for spec in SOURCES:
        assert spec.citation_url.startswith("https://"), spec.key
        pv.validate_source_url(spec.citation_url)


def test_ipc_hapi_registered_as_integrated_tier1():
    spec = get_source("ipc_hapi")
    assert spec and spec.integrated and spec.tier == "tier_1_core" and spec.measure_type == "stock"


def test_provenance_block_legacy_row_falls_back():
    row = {
        "source": "fts",
        "source_url": "",
        "reference_period_start": "",
        "reference_period_end": "",
        "fetched_at": "",
        "as_of_date": "2026-12-31",
        "ingested_at": "2026-12-06T06:00:00+00:00",
    }
    block = pv.provenance_block(row)
    assert block["source_url"] == get_source("fts").citation_url
    assert block["reference_period"] == {"start": "2026-12-31", "end": "2026-12-31"}
    assert block["fetched_at"] == "2026-12-06T06:00:00+00:00"
    assert block["provenance_complete"] is False


def test_provenance_block_complete_row():
    row = {
        "source": "fts",
        "source_url": "https://fts.unocha.org/plans/1/summary",
        "reference_period_start": "2026-01-01",
        "reference_period_end": "2026-12-31",
        "fetched_at": "2026-12-06T06:00:00+00:00",
        "as_of_date": "2026-12-31",
        "ingested_at": "2026-12-06T06:00:01+00:00",
    }
    block = pv.provenance_block(row)
    assert block == {
        "source": "fts",
        "source_url": "https://fts.unocha.org/plans/1/summary",
        "reference_period": {"start": "2026-01-01", "end": "2026-12-31"},
        "fetched_at": "2026-12-06T06:00:00+00:00",
        "provenance_complete": True,
    }


def test_provenance_block_never_raises_for_unknown_source():
    block = pv.provenance_block({"source": "mystery", "as_of_date": "2026-01-01"})
    assert block["source_url"] == "" and block["provenance_complete"] is False


@pytest.mark.parametrize(
    "url",
    [
        "https://user:secret@hapi.humdata.org/x",
        "https://x.org/a#token=abc",
        "https://x.org/a?api-key=1",
        "https://x.org/a?X-Amz-Signature=abc",
        "https://x.org/a?sig=abc",
    ],
)
def test_credentials_outside_plain_query_rejected(url):
    with pytest.raises(ValueError):
        pv.validate_source_url(url)

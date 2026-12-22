"""Country coverage: the ISO3 map covers every UN member state plus the listed territories.

Pure data checks, no network and no databases."""

from __future__ import annotations

import re
from collections import Counter

import pytest

from sightline_read import corpus
from sitrep.countries import _COUNTRY_TO_ISO3, COUNTRY_ALIASES, country_to_iso3

# Names that were in _COUNTRY_TO_ISO3 before the coverage expansion, in their original order.
LEGACY_NAMES = [
    "Afghanistan",
    "Albania",
    "Algeria",
    "Angola",
    "Argentina",
    "Armenia",
    "Azerbaijan",
    "Bangladesh",
    "Belarus",
    "Benin",
    "Bolivia",
    "Brazil",
    "Burkina Faso",
    "Burundi",
    "Cameroon",
    "CAR",
    "Central African Republic",
    "Chad",
    "Colombia",
    "Democratic Republic of the Congo",
    "Congo",
    "Djibouti",
    "Dominican Republic",
    "Ecuador",
    "Egypt",
    "El Salvador",
    "Eritrea",
    "Eswatini",
    "Ethiopia",
    "Gaza Strip",
    "Georgia",
    "Ghana",
    "Guatemala",
    "Guinea",
    "Haiti",
    "Honduras",
    "India",
    "Indonesia",
    "Iran",
    "Iraq",
    "Israel",
    "Jordan",
    "Kenya",
    "Lebanon",
    "Libya",
    "Madagascar",
    "Malawi",
    "Mali",
    "Mexico",
    "Moldova",
    "Mozambique",
    "Myanmar",
    "Nepal",
    "Nicaragua",
    "Niger",
    "Nigeria",
    "occupied Palestinian territory",
    "Pakistan",
    "Peru",
    "Philippines",
    "Russia",
    "Rwanda",
    "Somalia",
    "South Sudan",
    "Sri Lanka",
    "Sudan",
    "Syria",
    "Tanzania",
    "Thailand",
    "Tunisia",
    "Turkey",
    "Uganda",
    "Ukraine",
    "Uruguay",
    "Venezuela",
    "Yemen",
    "Zimbabwe",
]

# Legacy codes that already had two names; every other code must keep exactly one.
MULTI_NAME_CODES = {"CAF": 2, "PSE": 2}

UN_MEMBER_ISO3 = (
    "AFG ALB DZA AND AGO ATG ARG ARM AUS AUT AZE BHS BHR BGD BRB BLR BEL BLZ BEN BTN BOL BIH "
    "BWA BRA BRN BGR BFA BDI CPV KHM CMR CAN CAF TCD CHL CHN COL COM COG CRI CIV HRV CUB CYP "
    "CZE PRK COD DNK DJI DMA DOM ECU EGY SLV GNQ ERI EST SWZ ETH FJI FIN FRA GAB GMB GEO DEU "
    "GHA GRC GRD GTM GIN GNB GUY HTI HND HUN ISL IND IDN IRN IRQ IRL ISR ITA JAM JPN JOR KAZ "
    "KEN KIR KWT KGZ LAO LVA LBN LSO LBR LBY LIE LTU LUX MDG MWI MYS MDV MLI MLT MHL MRT MUS "
    "MEX FSM MDA MCO MNG MNE MAR MOZ MMR NAM NRU NPL NLD NZL NIC NER NGA MKD NOR OMN PAK PLW "
    "PAN PNG PRY PER PHL POL PRT QAT KOR ROU RUS RWA KNA LCA VCT WSM SMR STP SAU SEN SRB SYC "
    "SLE SGP SVK SVN SLB SOM ZAF SSD ESP LKA SDN SUR SWE CHE SYR TJK THA TLS TGO TON TTO TUN "
    "TUR TKM TUV UGA UKR ARE GBR TZA USA URY UZB VUT VEN VNM YEM ZMB ZWE"
).split()

# Territories and disputed areas required on top of the UN members.
EXTRA_TERRITORY_NAMES = {
    "COK": "Cook Islands",
    "NIU": "Niue",
    "TKL": "Tokelau",
    "XKX": "Kosovo",
    "ESH": "Western Sahara",
    "ASM": "American Samoa",
    "GUM": "Guam",
    "PRI": "Puerto Rico",
    "NCL": "New Caledonia",
    "PYF": "French Polynesia",
    "WLF": "Wallis and Futuna",
}

# ReliefWeb official spelling -> key in _COUNTRY_TO_ISO3 (new aliases only).
NEW_ALIASES = {
    "United Republic of Tanzania": "Tanzania",
    "Lao People's Democratic Republic (the)": "Laos",
    "Democratic People's Republic of Korea": "North Korea",
    "Republic of Korea": "South Korea",
    "United States of America": "United States",
    "United Kingdom of Great Britain and Northern Ireland": "United Kingdom",
    "Micronesia (Federated States of)": "Micronesia",
    "Republic of Naoero": "Nauru",
    "the Republic of North Macedonia": "North Macedonia",
    "Niue (New Zealand)": "Niue",
    "New Caledonia (France)": "New Caledonia",
    "French Polynesia (France)": "French Polynesia",
    "Wallis and Futuna (France)": "Wallis and Futuna",
    "Puerto Rico (The United States of America)": "Puerto Rico",
    "Cape Verde": "Cabo Verde",
    "East Timor": "Timor-Leste",
    "Czech Republic": "Czechia",
    "Brunei": "Brunei Darussalam",
    "The Gambia": "Gambia",
}


def _names_by_code() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for name, code in _COUNTRY_TO_ISO3.items():
        out.setdefault(code, []).append(name)
    return out


def test_un_member_list_has_193_distinct_codes():
    assert len(UN_MEMBER_ISO3) == 193
    assert len(set(UN_MEMBER_ISO3)) == 193


def test_every_code_is_three_capital_letters():
    bad = [code for code in _COUNTRY_TO_ISO3.values() if not re.fullmatch(r"[A-Z]{3}", code)]
    assert bad == []


def test_all_un_member_codes_are_mapped():
    mapped = set(_COUNTRY_TO_ISO3.values())
    missing = [code for code in UN_MEMBER_ISO3 if code not in mapped]
    assert missing == []


@pytest.mark.parametrize(("code", "name"), sorted(EXTRA_TERRITORY_NAMES.items()))
def test_listed_territories_are_mapped_with_their_name(code, name):
    assert _names_by_code()[code] == [name]


def test_every_code_keeps_one_name_except_legacy_multi_name_codes():
    counts = Counter(code for code in _COUNTRY_TO_ISO3.values())
    by_code = _names_by_code()
    for code, count in counts.items():
        assert count == MULTI_NAME_CODES.get(code, 1), (code, by_code[code])


def test_legacy_entries_keep_their_names_and_order():
    assert list(_COUNTRY_TO_ISO3)[: len(LEGACY_NAMES)] == LEGACY_NAMES


def test_new_names_are_appended_after_legacy_entries():
    names = list(_COUNTRY_TO_ISO3)
    assert names.index("Fiji") > names.index("Zimbabwe")
    assert names.index("Ivory Coast") > names.index("Zimbabwe")


@pytest.mark.parametrize(("alias", "target"), sorted(NEW_ALIASES.items()))
def test_new_alias_targets_are_map_keys(alias, target):
    assert target in _COUNTRY_TO_ISO3
    assert COUNTRY_ALIASES[alias] == target


@pytest.mark.parametrize(
    ("given", "expected_iso"),
    [
        ("Cape Verde", "CPV"),
        ("East Timor", "TLS"),
        ("Czech Republic", "CZE"),
        ("Brunei", "BRN"),
        ("The Gambia", "GMB"),
        ("Republic of Naoero", "NRU"),
        ("Niue (New Zealand)", "NIU"),
    ],
)
def test_new_common_and_official_aliases_resolve_to_iso3(given, expected_iso):
    assert country_to_iso3(given) == expected_iso


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("FJI", {"Fiji"}),
        ("TZA", {"Tanzania", "United Republic of Tanzania"}),
        ("LAO", {"Laos", "Lao People's Democratic Republic (the)"}),
    ],
)
def test_country_variants_include_reliefweb_names(code, expected):
    assert expected <= set(corpus.country_variants(code))


@pytest.mark.parametrize(
    ("given", "expected_iso"),
    [
        ("Swaziland", "SWZ"),
        ("Republic of the Congo", "COG"),
        ("Macedonia", "MKD"),
        ("Côte d'Ivoire", "CIV"),
        ("Ivory Coast", "CIV"),
        ("United Republic of Tanzania", "TZA"),
        ("Fiji", "FJI"),
        ("FJI", "FJI"),
        ("lao people's democratic republic", "LAO"),
    ],
)
def test_resolve_country_accepts_reliefweb_and_common_spellings(given, expected_iso):
    from sightline_read.briefs import resolve_country

    assert resolve_country(given) == (expected_iso, "")


def test_resolve_country_unknown_name_keeps_the_error_text():
    from sightline_read.briefs import resolve_country

    iso, error = resolve_country("Atlantis")
    assert iso == ""
    assert error == ("unknown country 'Atlantis': pass an ISO3 code (e.g. SDN) or an English country name (e.g. Sudan)")


def test_codes_agree_with_the_reliefweb_code_list():
    from reliefweb_api.country_codes import COUNTRY_TO_ISO

    shared = {name: code for name, code in _COUNTRY_TO_ISO3.items() if COUNTRY_TO_ISO.get(name)}
    assert len(shared) > 100
    assert {name: COUNTRY_TO_ISO[name] for name in shared} == shared


def test_variants_of_one_country_never_reach_another():
    owner: dict[str, str] = {}
    for name, code in _COUNTRY_TO_ISO3.items():
        for given in (code, name):
            for variant in corpus.country_variants(given):
                assert owner.setdefault(variant.lower(), code) == code, (given, variant)


@pytest.mark.parametrize(
    ("given", "expected_iso"),
    [("UK", "GBR"), ("US", "USA"), ("DRC", "COD"), ("CAR", "CAF"), ("UAE", "ARE")],
)
def test_resolve_country_accepts_common_abbreviations(given, expected_iso):
    from sightline_read.briefs import resolve_country

    assert resolve_country(given) == (expected_iso, "")

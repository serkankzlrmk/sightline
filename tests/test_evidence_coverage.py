"""
Tests for the newest tier-1 indicator dates (sightline_read.indicators) and the
evidence coverage rating (sightline_read.evidence_coverage).

Every test runs against a temporary indicator store, so the result never depends
on the real clock or on the real indicators.db.
"""

import datetime as dt
import sqlite3

import pytest

from datasources import indicators as indicator_store
from sightline_read import evidence_coverage as ec
from sightline_read import indicators as read_indicators
from sightline_read.external_context import Report

SDN = "SDN"
TCD = "TCD"
FOOD = ("ipc_phase3_plus_population", "fts_requirements_revised")


@pytest.fixture()
def store(tmp_path):
    """Bind the indicator store to a temporary file and release it afterwards."""
    path = tmp_path / "indicators.db"
    indicator_store.configure(str(path))
    yield path
    indicator_store.configure("")


def _seed(rows):
    """Insert (source, indicator, iso3, tier, as_of_date, value) rows."""
    conn = indicator_store.connect()
    try:
        for source, indicator, iso3, tier, as_of, value in rows:
            conn.execute(
                "INSERT INTO indicator_points (source, indicator, country_iso3, measure_type, source_tier, "
                "as_of_date, value, ingested_at) VALUES (?,?,?,?,?,?,?,?)",
                (source, indicator, iso3, "stock", tier, as_of, value, "2026-12-01T00:00:00Z"),
            )
        conn.commit()
    finally:
        conn.close()


def test_newest_core_dates_returns_newest_date_per_indicator_and_source(store):
    _seed(
        [
            ("fts", "fts_requirements_revised", SDN, "tier_1_core", "2026-01-01", 1.0),
            ("fts", "fts_requirements_revised", SDN, "tier_1_core", "2026-06-01", 2.0),
            ("ipc", "ipc_phase3_plus_population", SDN, "tier_1_core", "2026-03-01", 3.0),
        ]
    )
    result = read_indicators.newest_core_dates(SDN, FOOD)
    assert sorted(result) == [
        ("fts_requirements_revised", "fts", "2026-06-01"),
        ("ipc_phase3_plus_population", "ipc", "2026-03-01"),
    ]


def test_newest_core_dates_skips_other_tiers_nulls_indicators_and_countries(store):
    _seed(
        [
            ("ipc", "ipc_phase3_plus_population", SDN, "tier_2_context", "2026-09-01", 9.0),
            ("acled", "ipc_phase3_plus_population", SDN, "tier_3_telemetry", "2026-09-01", 9.0),
            ("ipc", "ipc_phase3_plus_population", SDN, "tier_1_core", "2026-08-01", None),
            ("ipc", "ipc_phase3_plus_population", SDN, "tier_1_core", "2026-02-01", 4.0),
            ("ipc", "ipc_phase3_plus_population", TCD, "tier_1_core", "2026-10-01", 5.0),
            ("hdx", "hdx_idps_total", SDN, "tier_1_core", "2026-10-01", 6.0),
        ]
    )
    assert read_indicators.newest_core_dates(SDN, FOOD) == [
        ("ipc_phase3_plus_population", "ipc", "2026-02-01"),
    ]


def test_newest_core_dates_is_empty_when_nothing_matches(store):
    _seed([("ipc", "ipc_phase3_plus_population", TCD, "tier_1_core", "2026-02-01", 4.0)])
    assert read_indicators.newest_core_dates(SDN, FOOD) == []


def test_newest_core_dates_without_names_is_empty(store):
    assert read_indicators.newest_core_dates(SDN, ()) == []


def test_newest_core_dates_broken_store_is_none(store):
    store.write_bytes(b"this is not a sqlite database" * 64)
    assert read_indicators.newest_core_dates(SDN, FOOD) is None


def test_newest_core_dates_unreachable_path_is_none(tmp_path):
    blocker = tmp_path / "not_a_directory"
    blocker.write_text("x")
    indicator_store.configure(str(blocker / "indicators.db"))
    try:
        assert read_indicators.newest_core_dates(SDN, FOOD) is None
    finally:
        indicator_store.configure("")


def test_newest_core_dates_closes_its_connection(store, monkeypatch):
    opened = []
    real_connect = indicator_store.connect

    def spy():
        conn = real_connect()
        opened.append(conn)
        return conn

    monkeypatch.setattr(indicator_store, "connect", spy)
    read_indicators.newest_core_dates(SDN, FOOD)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


# ---------------------------------------------------------------------------
# Evidence coverage rating (sightline_read.evidence_coverage)
# ---------------------------------------------------------------------------

NOW = dt.date(2026, 12, 21)
TOPIC_ORDER = [
    "food_security",
    "health",
    "nutrition",
    "wash",
    "shelter_nfi",
    "protection",
    "displacement",
    "education",
    "funding",
    "access_security",
]


@pytest.fixture(autouse=True)
def default_stale_thresholds(monkeypatch):
    monkeypatch.delenv("DQ_SOURCE_STALE_DAYS", raising=False)


def _ago(days):
    return NOW - dt.timedelta(days=days)


def _rep(title="Routine update", day=None, source="OCHA", countries=("Sudan",), themes=()):
    return Report(title, source, day, tuple(countries), tuple(themes))


def _health(count, *, day=None, publishers=("A", "B", "C")):
    day = _ago(2) if day is None else day
    return [
        _rep("Cholera outbreak update", day, source=publishers[i % len(publishers)], themes=("Health",))
        for i in range(count)
    ]


def _coverage(reports, figure_dates=None, country_name="Sudan", countries=("Sudan",)):
    return ec.evidence_coverage(
        reports,
        countries=list(countries),
        country_name=country_name,
        figure_dates=figure_dates,
        now=NOW,
    )


def _row(rows, topic):
    matches = [row for row in rows if row["topic"] == topic]
    assert len(matches) == 1, (topic, rows)
    return matches[0]


def test_rows_follow_topic_order_with_fixed_keys():
    assert [topic.key for topic in ec.EVIDENCE_TOPICS] == TOPIC_ORDER
    rows = _coverage([])
    assert [row["topic"] for row in rows] == TOPIC_ORDER
    for row in rows:
        assert list(row) == [
            "topic",
            "reports_30d",
            "focused_30d",
            "shared_30d",
            "publishers",
            "newest",
            "official_figures",
            "status",
        ]
        assert row["status"] == "none"
        assert row["newest"] is None
        assert row["official_figures"] in (None, 0)


@pytest.mark.parametrize(("count", "status"), [(9, "partial"), (10, "strong")])
def test_strong_needs_ten_reports(count, status):
    assert _row(_coverage(_health(count)), "health")["status"] == status


@pytest.mark.parametrize(("publishers", "status"), [(2, "partial"), (3, "strong")])
def test_strong_needs_three_publishers(publishers, status):
    reports = _health(10, publishers=[f"P{n}" for n in range(publishers)])
    assert _row(_coverage(reports), "health")["status"] == status


@pytest.mark.parametrize(("focused", "status"), [(2, "partial"), (3, "strong")])
def test_strong_needs_three_focused_reports(focused, status):
    reports = [_rep("Cholera outbreak", _ago(2), source=f"P{n % 3}", themes=("Health",)) for n in range(focused)]
    reports += [
        _rep("Routine update", _ago(2), source=f"P{n % 3}", themes=("Health", "Food and Nutrition", "Protection"))
        for n in range(10 - focused)
    ]
    row = _row(_coverage(reports), "health")
    assert row["reports_30d"] == 10
    assert row["focused_30d"] == focused
    assert row["status"] == status


def test_day_30_counts_and_day_31_does_not():
    row = _row(_coverage(_health(10, day=_ago(30))), "health")
    assert row["reports_30d"] == 10
    assert row["status"] == "strong"

    row = _row(_coverage(_health(10, day=_ago(31))), "health")
    assert row["reports_30d"] == 0
    assert row["newest"] == _ago(31).isoformat()
    assert row["status"] == "weak"


def test_fifty_reports_from_one_publisher_are_not_strong_or_partial_without_a_figure():
    reports = [_rep("Cholera outbreak", _ago(2), source="OCHA", themes=("Health",)) for _ in range(50)]
    assert _row(_coverage(reports), "health")["status"] == "weak"

    displacement = [_rep("Refugee arrivals", _ago(2), source="Other agency") for _ in range(50)]
    assert _row(_coverage(displacement), "displacement")["status"] == "weak"

    unhcr = [_rep("Monthly update", _ago(2), source="UNHCR") for _ in range(50)]
    assert _row(_coverage(unhcr), "displacement")["status"] == "weak"
    with_figure = [("dtm_idp_caseload", "iom_dtm", _ago(10).isoformat())]
    row = _row(_coverage(unhcr, figure_dates=with_figure), "displacement")
    assert row["official_figures"] == 1
    assert row["status"] == "partial"


def test_twenty_reports_with_six_themes_each_are_not_strong():
    themes = (
        "Health",
        "Food and Nutrition",
        "Education",
        "Shelter and Non-Food Items",
        "Protection",
        "Water Sanitation Hygiene",
    )
    reports = [_rep("Situation update", _ago(2), source=f"P{n % 3}", themes=themes) for n in range(20)]
    row = _row(_coverage(reports), "health")
    assert row["reports_30d"] == 20
    assert row["focused_30d"] == 0
    assert row["status"] == "partial"


def test_report_listing_chad_first_is_shared_for_sudan():
    reports = [_rep("Cholera outbreak", _ago(3), countries=("Chad", "Sudan"), themes=("Health",))]
    row = _row(_coverage(reports), "health")
    assert row["reports_30d"] == 0
    assert row["shared_30d"] == 1
    assert row["status"] == "weak"


def test_shared_report_outside_30_days_does_not_count():
    reports = [_rep("Cholera outbreak", _ago(31), countries=("Chad", "Sudan"), themes=("Health",))]
    row = _row(_coverage(reports), "health")
    assert row["shared_30d"] == 0
    assert row["status"] == "none"


def test_south_sudan_report_is_ignored_for_sudan():
    reports = [_rep("Cholera outbreak", _ago(2), countries=("South Sudan",), themes=("Health",))]
    row = _row(_coverage(reports), "health")
    assert row["reports_30d"] == 0
    assert row["shared_30d"] == 0
    assert row["status"] == "none"


def test_safety_and_security_theme_does_not_count():
    reports = [
        _rep("Staff safety update", _ago(2), source="INGO Forum", themes=("Safety and Security",)) for _ in range(10)
    ]
    for row in _coverage(reports):
        assert row["reports_30d"] == 0
        assert row["status"] == "none"


def test_wfp_price_row_does_not_count_as_a_figure():
    rows = _coverage([], figure_dates=[("wfp_market_price_usd", "wfp", _ago(1).isoformat())])
    assert _row(rows, "food_security")["official_figures"] == 0
    assert _row(rows, "food_security")["status"] == "none"
    assert _row(rows, "displacement")["official_figures"] == 0


@pytest.mark.parametrize(("days", "figures", "status"), [(180, 1, "weak"), (181, 0, "none")])
def test_ipc_figure_is_fresh_for_180_days(days, figures, status):
    figure_dates = [("ipc_phase3_plus_population", "ipc", _ago(days).isoformat())]
    row = _row(_coverage([], figure_dates=figure_dates), "food_security")
    assert row["official_figures"] == figures
    assert row["status"] == status


@pytest.mark.parametrize(("days", "figures"), [(45, 1), (46, 0)])
def test_fts_figure_is_fresh_for_45_days(days, figures):
    figure_dates = [("fts_requirements_revised", "fts", _ago(days).isoformat())]
    assert _row(_coverage([], figure_dates=figure_dates), "funding")["official_figures"] == figures


def test_fresh_figure_with_a_recent_report_is_partial():
    reports = [_rep("Famine warning issued", _ago(2))]
    figure_dates = [("ipc_phase3_plus_population", "ipc", _ago(10).isoformat())]
    row = _row(_coverage(reports, figure_dates=figure_dates), "food_security")
    assert row["reports_30d"] == 1
    assert row["status"] == "partial"


def test_future_dated_report_counts_as_recent_like_coverage_gaps():
    future = NOW + dt.timedelta(days=2)
    reports = [_rep("Cholera outbreak", future, themes=("Health",))]
    row = _row(_coverage(reports), "health")
    assert row["reports_30d"] == 1
    assert row["newest"] == future.isoformat()


def test_undated_own_report_is_weak_and_not_recent():
    reports = [_rep("Cholera outbreak", None, themes=("Health",))]
    row = _row(_coverage(reports), "health")
    assert row["reports_30d"] == 0
    assert row["focused_30d"] == 0
    assert row["newest"] is None
    assert row["status"] == "weak"


def test_food_theme_alone_is_matched_but_not_focused():
    reports = [_rep("Monthly bulletin", _ago(2), source=f"P{n % 3}", themes=("Food and Nutrition",)) for n in range(10)]
    rows = _coverage(reports)
    food = _row(rows, "food_security")
    assert food["reports_30d"] == 10
    assert food["focused_30d"] == 0
    assert food["status"] == "partial"
    assert _row(rows, "nutrition")["reports_30d"] == 0


@pytest.mark.parametrize(
    ("topic", "title"),
    [
        ("food_security", "Tchad : analyse de la sécurité alimentaire"),
        ("nutrition", "Réponse nutritionnelle, novembre 2026"),
        ("nutrition", "Informe sobre la desnutrición"),
        ("displacement", "Situation des réfugiés et des retournés"),
        ("displacement", "Personas desplazadas en Colombia"),
        ("access_security", "Aperçu de l'accès humanitaire"),
    ],
)
def test_french_and_spanish_titles_match(topic, title):
    assert _row(_coverage([_rep(title=title, day=_ago(1))]), topic)["focused_30d"] == 1


@pytest.mark.parametrize(
    ("topic", "title"),
    [
        ("health", "Sudan: two years since the outbreak of war"),
        ("funding", "UN appeals for calm as fighting spreads"),
        ("funding", "Court of Appeal ruling on detainees"),
        ("food_security", "IPCC Sixth Assessment Report"),
        ("wash", "Watershed moment for peace"),
    ],
)
def test_common_headline_words_do_not_match(topic, title):
    assert _row(_coverage([_rep(title, _ago(1))]), topic)["status"] == "none"


@pytest.mark.parametrize(
    ("topic", "title"),
    [
        ("health", "Polio outbreak response"),
        ("funding", "Flash Appeal 2026"),
        ("food_security", "Sudan: IPC Acute Food Insecurity Snapshot"),
        ("food_security", "Latest IPC results"),
        ("wash", "Water, sanitation and hygiene update"),
    ],
)
def test_sector_titles_match(topic, title):
    assert _row(_coverage([_rep(title, _ago(1))]), topic)["focused_30d"] == 1


def test_malformed_threshold_setting_falls_back_to_defaults(monkeypatch):
    monkeypatch.setenv("DQ_SOURCE_STALE_DAYS", "[1]")
    assert len(_coverage([])) == 10


def test_title_terms_match_at_word_start_only():
    rows = _coverage([_rep("Washington talks on aid", _ago(2))])
    assert _row(rows, "wash")["reports_30d"] == 0
    rows = _coverage([_rep("Water point repairs", _ago(2))])
    assert _row(rows, "wash")["reports_30d"] == 1


def test_publishers_are_counted_casefolded_and_without_blanks():
    reports = [
        _rep("Cholera outbreak", _ago(2), source="UN SG", themes=("Health",)),
        _rep("Cholera outbreak", _ago(2), source="un sg", themes=("Health",)),
        _rep("Cholera outbreak", _ago(2), source="   ", themes=("Health",)),
    ]
    row = _row(_coverage(reports), "health")
    assert row["reports_30d"] == 3
    assert row["publishers"] == 1


def test_publisher_match_counts_as_focused():
    rows = _coverage([_rep("Monthly update", _ago(2), source="UNHCR")])
    row = _row(rows, "displacement")
    assert row["reports_30d"] == 1
    assert row["focused_30d"] == 1
    rows = _coverage([_rep("Access snapshot", _ago(2), source="INSO")])
    row = _row(rows, "access_security")
    assert row["focused_30d"] == 1
    assert row["status"] == "weak"


def test_newest_is_the_newest_own_match():
    reports = [
        _rep("Cholera outbreak", _ago(5), themes=("Health",)),
        _rep("Cholera outbreak", _ago(1), themes=("Health",)),
        _rep("Cholera outbreak", _ago(9), countries=("Chad", "Sudan"), themes=("Health",)),
    ]
    row = _row(_coverage(reports), "health")
    assert row["newest"] == _ago(1).isoformat()


def test_unreadable_reports_give_unknown_with_figures_still_shown():
    figure_dates = [("ipc_phase3_plus_population", "ipc", _ago(1).isoformat())]
    rows = _coverage(None, figure_dates=figure_dates)
    for row in rows:
        assert row["status"] == "unknown"
        for field in ("reports_30d", "focused_30d", "shared_30d", "publishers", "newest"):
            assert row[field] is None
    assert _row(rows, "food_security")["official_figures"] == 1
    assert _row(rows, "health")["official_figures"] is None


def test_unresolved_country_without_reports_is_all_unknown():
    rows = _coverage([], country_name="")
    assert all(row["status"] == "unknown" for row in rows)
    assert all(row["reports_30d"] is None for row in rows)


def test_unresolved_country_name_with_reports_is_rated():
    rows = _coverage(_health(1), country_name="")
    assert _row(rows, "health")["status"] == "weak"


def test_status_for_unknown_ignores_counts():
    status = ec.status_for(
        known=False, reports_30d=99, focused_30d=99, publishers=99, shared_30d=99, own_any=99, figures=99
    )
    assert status == "unknown"

"""
sightline_read.evidence_coverage — how much evidence Sightline holds per topic
for one country, rated by fixed rules.

Data only: this module counts the reports and indicator dates it is given and
returns a status per topic. It makes no network call and no model call. The
status describes the local evidence, not how serious a situation is.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from sightline_read import corpus
from sightline_read.external_context import STALE_DAYS, THIN_REPORTS, Report

FIGURE_MAX_AGE_DAYS = 180
STRONG_REPORTS = 10
STRONG_PUBLISHERS = 3
STRONG_FOCUSED = 3
PARTIAL_PUBLISHERS = 2
FOCUS_MAX_THEMES = 2


@dataclass(frozen=True)
class EvidenceTopic:
    key: str
    themes: tuple[str, ...]
    title_terms: tuple[str, ...]  # matched at a word start
    title_words: tuple[str, ...] = ()  # matched as whole words
    publishers: tuple[str, ...] = ()
    figures: tuple[str, ...] = ()
    theme_is_focus: bool = True


# Topics with no theme: a shared theme would count reports on other topics. The
# food theme also covers nutrition, so only title matches count as food focus.
# A title match alone makes a report focused, so words that are common in conflict
# headlines ("outbreak of war", "appeals for calm") are left out.
# French and Spanish terms are listed where the theme alone cannot focus a report.
EVIDENCE_TOPICS: tuple[EvidenceTopic, ...] = (
    EvidenceTopic(
        "food_security",
        ("Food and Nutrition",),
        (
            "food secur",
            "food insecur",
            "acute food",
            "food assistance",
            "food crisis",
            "famine",
            "hunger",
            "sécurité alimentaire",
            "insécurité alimentaire",
            "seguridad alimentaria",
            "inseguridad alimentaria",
        ),
        title_words=("ipc",),  # not the IPCC
        figures=("ipc_phase3_plus_population",),
        theme_is_focus=False,
    ),
    EvidenceTopic(
        "health",
        ("Health",),
        (
            "health",
            "cholera",
            "measles",
            "polio",
            "meningitis",
            "diphtheria",
            "epidemic",
            "disease",
            "hospital",
            "malaria",
            "dengue",
            "mpox",
            "ebola",
        ),
    ),
    EvidenceTopic("nutrition", (), ("nutri", "malnutri", "desnutri", "wasting")),
    EvidenceTopic(
        "wash",
        ("Water Sanitation Hygiene",),
        # Bare "wash" would match Washington.
        ("waterborne", "sanitation", "hygiene", "wash cluster", "assainissement", "saneamiento"),
        title_words=("water",),  # not "watershed moment"
    ),
    EvidenceTopic("shelter_nfi", ("Shelter and Non-Food Items",), ("shelter", "non-food", "nfi")),
    EvidenceTopic(
        "protection",
        ("Protection and Human Rights", "Protection"),
        ("protection", "gender-based violence", "gbv", "explosive ordnance"),
    ),
    EvidenceTopic(
        "displacement",
        ("Camp Coordination and Camp Management",),
        (
            "displace",
            "refugee",
            "returnee",
            "idp",
            "asylum",
            "dtm",
            "déplac",
            "réfugi",
            "retourné",
            "desplaz",
            "refugiad",
            "retornad",
        ),
        publishers=("UNHCR", "IDMC"),
        figures=(
            "dtm_idp_caseload",
            "hdx_idps_total",
            "hdx_refugees_hosted",
            "hdx_refugees_origin",
            "hdx_returnees_total",
            "idmc_idps_conflict",
            "idmc_idps_disaster",
            "idmc_new_displacements_conflict",
            "idmc_new_displacements_disaster",
            "unhcr_idps",
            "unhcr_refugees_origin",
            "unhcr_asylum_seekers_origin",
            "unhcr_returned_refugees",
            "unhcr_returned_idps",
        ),
    ),
    EvidenceTopic("education", ("Education",), ("education", "school")),
    EvidenceTopic(
        "funding",
        ("Humanitarian Financing", "Contributions"),
        (
            "funding",
            "flash appeal",
            "emergency appeal",
            "humanitarian appeal",
            "pledg",
            "donor conference",
            "cerf",
            "pooled fund",
        ),
        figures=(
            "fts_requirements_revised",
            "fts_funding_received_usd",
            "hdx_funding_required_usd",
            "hdx_funding_received_usd",
        ),
    ),
    # No theme: "Safety and Security" reports are mostly aid-worker safety notices.
    EvidenceTopic(
        "access_security",
        (),
        (
            "humanitarian access",
            "access constraint",
            "access snapshot",
            "aid worker",
            "security incident",
            "accès humanitaire",
            "acceso humanitario",
        ),
        publishers=("INSO",),
    ),
)


@lru_cache(maxsize=32)
def _title_pattern(topic: EvidenceTopic) -> re.Pattern[str]:
    alternatives = [re.escape(term) for term in topic.title_terms]
    alternatives += [re.escape(word) + r"\b" for word in topic.title_words]
    return re.compile(r"\b(?:" + "|".join(alternatives) + r")", re.IGNORECASE)


def _title_hit(topic: EvidenceTopic, title: str) -> bool:
    return _title_pattern(topic).search(title) is not None


def _publisher_hit(topic: EvidenceTopic, source: str) -> bool:
    wanted = {publisher.casefold() for publisher in topic.publishers}
    return source.strip().casefold() in wanted


def _theme_hit(topic: EvidenceTopic, themes: tuple[str, ...]) -> bool:
    wanted = {theme.casefold() for theme in topic.themes}
    return any(theme.casefold() in wanted for theme in themes)


def _matches(topic: EvidenceTopic, report: Report) -> bool:
    return _title_hit(topic, report.title) or _publisher_hit(topic, report.source) or _theme_hit(topic, report.themes)


def _focused(topic: EvidenceTopic, report: Report) -> bool:
    if _title_hit(topic, report.title) or _publisher_hit(topic, report.source):
        return True
    return topic.theme_is_focus and len(report.themes) <= FOCUS_MAX_THEMES and _theme_hit(topic, report.themes)


def _is_own(report: Report, names: set[str]) -> bool:
    return bool(report.countries) and report.countries[0].lower() in names


def _shares(report: Report, names: set[str]) -> bool:
    """Lists the requested country, but another country first."""
    return not _is_own(report, names) and any(country.lower() in names for country in report.countries)


def _in_window(day: dt.date, today: dt.date) -> bool:
    # Future-dated reports count as recent, as in external_context.coverage_gaps.
    return (today - day).days <= STALE_DAYS


def _fresh(as_of: str, source: str, today: dt.date, thresholds: dict[str, int]) -> bool:
    try:
        day = dt.date.fromisoformat(str(as_of or "")[:10])
    except ValueError:
        return False
    return (today - day).days <= thresholds.get(source, FIGURE_MAX_AGE_DAYS)


def status_for(
    *,
    known: bool,
    reports_30d: int,
    focused_30d: int,
    publishers: int,
    shared_30d: int,
    own_any: int,
    figures: int,
) -> str:
    """Coverage status of one topic. The first rule that holds wins."""
    if not known:
        return "unknown"
    if reports_30d >= STRONG_REPORTS and publishers >= STRONG_PUBLISHERS and focused_30d >= STRONG_FOCUSED:
        return "strong"
    if (reports_30d >= THIN_REPORTS and publishers >= PARTIAL_PUBLISHERS) or (reports_30d >= 1 and figures >= 1):
        return "partial"
    if own_any >= 1 or shared_30d >= 1 or figures >= 1:
        return "weak"
    return "none"


def evidence_coverage(
    reports: list[Report] | None,
    *,
    countries: list[str],
    country_name: str,
    figure_dates: list[tuple[str, str, str]] | None,
    now: dt.date | dt.datetime,
) -> list[dict[str, Any]]:
    """One row per topic in EVIDENCE_TOPICS order.

    `reports` comes from external_context.load_reports (None when unreadable).
    `figure_dates` holds (indicator, source, as_of_date) for tier-1 values, from
    sightline_read.indicators.newest_core_dates (None when unreadable).
    """
    from datasources import indicators as indicator_store

    today = now.date() if isinstance(now, dt.datetime) else now
    thresholds = indicator_store.source_stale_thresholds()
    fresh_names = {
        indicator for indicator, source, as_of in figure_dates or [] if _fresh(as_of, source, today, thresholds)
    }
    names = corpus.primary_names(list(countries))
    known = reports is not None and (bool(reports) or bool(country_name))

    rows: list[dict[str, Any]] = []
    for topic in EVIDENCE_TOPICS:
        figures = len(fresh_names.intersection(topic.figures)) if topic.figures and figure_dates is not None else None
        if not known:
            status = status_for(
                known=False, reports_30d=0, focused_30d=0, publishers=0, shared_30d=0, own_any=0, figures=0
            )
            rows.append(
                {
                    "topic": topic.key,
                    "reports_30d": None,
                    "focused_30d": None,
                    "shared_30d": None,
                    "publishers": None,
                    "newest": None,
                    "official_figures": figures,
                    "status": status,
                }
            )
            continue

        own = [report for report in reports or [] if _is_own(report, names) and _matches(topic, report)]
        recent = [report for report in own if report.day is not None and _in_window(report.day, today)]
        shared = sum(
            1
            for report in reports or []
            if _shares(report, names)
            and _matches(topic, report)
            and report.day is not None
            and _in_window(report.day, today)
        )
        dated = [report.day for report in own if report.day is not None]
        reports_30d = len(recent)
        focused_30d = sum(1 for report in recent if _focused(topic, report))
        publishers = len({report.source.strip().casefold() for report in recent if report.source.strip()})
        status = status_for(
            known=True,
            reports_30d=reports_30d,
            focused_30d=focused_30d,
            publishers=publishers,
            shared_30d=shared,
            own_any=len(own),
            figures=figures or 0,
        )
        rows.append(
            {
                "topic": topic.key,
                "reports_30d": reports_30d,
                "focused_30d": focused_30d,
                "shared_30d": shared,
                "publishers": publishers,
                "newest": max(dated).isoformat() if dated else None,
                "official_figures": figures,
                "status": status,
            }
        )
    return rows

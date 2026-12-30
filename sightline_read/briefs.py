"""
sightline_read.briefs — country intelligence card for the MCP surface.

Wraps the existing product generator (`sitrep.country_summary`) in local-only
mode with a small TTL cache. The card is built from Sightline's own stores: the
report corpus, stored indicators and the local hazard store. It makes no
upstream calls; HDX and World Bank figures appear only when the product's
cached summary still holds them within their TTL.

Failures are returned as a structured error so an LLM can explain them instead
of seeing a stack trace.
"""

from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)

_CACHE: dict[str, tuple[float, dict]] = {}
_LOCK = threading.Lock()
_TTL_S = float(os.getenv("MCP_BRIEF_CACHE_TTL", "3600"))


def _cache_get(key: str):
    import time

    with _LOCK:
        hit = _CACHE.get(key)
        if hit and (time.time() - hit[0]) < _TTL_S:
            return hit[1]
        _CACHE.pop(key, None)
        return None


def _cache_set(key: str, value: dict) -> None:
    import time

    with _LOCK:
        _CACHE[key] = (time.time(), value)


# Brief sections that can be empty, with the reason a reader should be given.
# An empty section means "no data in Sightline's stores", never "zero".
_SECTOR_KEYS = ("sectors", "sectors_omitted", "sectors_shared_usd", "sectors_not_specified_usd")

_SECTION_REASONS = {
    "narrative": "no generated narrative in this brief; use search_evidence for the situation",
    "hdx_key_figures": "the live HDX snapshot is not part of this local-only brief; stored HDX figures are in indicators",
    "hdx_context_text": "the live HDX snapshot is not part of this local-only brief",
    "hdx_data": "the live HDX snapshot is not part of this local-only brief; stored HDX figures are in indicators",
    "hdx_data_sources": "the live HDX snapshot is not part of this local-only brief",
    "worldbank_indicators": "World Bank indicators are not stored locally",
    "gdacs_alerts": "no active GDACS alert stored for this country",
    "indicators": "no stored indicator rows for this country yet",
    "live_hazards": "no active live hazard signal stored for this country",
}
EMPTY_SECTIONS_NOTE = (
    "Sections listed in empty_sections have no data in Sightline's stores. Say that the data "
    "is not available here; do not fill them from memory or treat them as zero."
)


def empty_sections(brief: dict) -> list[dict]:
    """The known brief sections that are present but empty, each with a short reason."""
    out = []
    for section, reason in _SECTION_REASONS.items():
        if section in brief and not brief[section]:
            out.append({"section": section, "reason": reason})
    return out


def resolve_country(country: str) -> tuple[str, str]:
    """Return (ISO3, error) for an ISO3 code or an English country name ("Sudan", "DRC").

    A known ISO3 code (any case) is used as is; anything else is looked up by
    name (case-insensitive, aliases included).
    """
    raw = " ".join((country or "").split())
    if not raw:
        return "", "country is required: an ISO3 code (e.g. SDN) or an English country name (e.g. Sudan)"
    from sitrep.countries import _COUNTRY_TO_ISO3, COUNTRY_ABBREVIATIONS, COUNTRY_ALIASES

    if len(raw) == 3 and raw.upper() in set(_COUNTRY_TO_ISO3.values()):
        return raw.upper(), ""
    by_name = {name.lower(): code for name, code in _COUNTRY_TO_ISO3.items()}
    key = raw.lower()
    iso = by_name.get(key, "") or COUNTRY_ABBREVIATIONS.get(key, "")
    if not iso:
        alias = next((canonical for a, canonical in COUNTRY_ALIASES.items() if a.lower() == key), "")
        iso = by_name.get(alias.lower(), "") if alias else ""
    if not iso:
        # Both directions: "Swaziland" -> "Eswatini", "Macedonia" -> "North Macedonia", ...
        from sightline_read import corpus

        for variant in corpus.country_variants(raw):
            iso = by_name.get(variant.lower(), "")
            if iso:
                break
    if not iso:
        kind = "unknown ISO3 code or country name" if len(raw) == 3 else "unknown country"
        return "", f"{kind} {raw!r}: pass an ISO3 code (e.g. SDN) or an English country name (e.g. Sudan)"
    return iso, ""


def country_brief(country: str) -> dict:
    """Return {"ok": bool, "country":..., "brief": {...}|None, "error": str}.

    `country` is an ISO3 code or an English country name.
    """
    iso, error = resolve_country(country)
    if error:
        return {"ok": False, "country": (country or "").strip(), "brief": None, "error": error}
    cached = _cache_get(iso)
    if cached is not None:
        return {**cached, "cache_hit": True}
    try:
        from sitrep.countries import _COUNTRY_TO_ISO3
        from sitrep.country_summary import generate_country_summary

        # generate_country_summary expects a country NAME ("Ukraine"), not ISO3.
        name = next((n for n, code in _COUNTRY_TO_ISO3.items() if code == iso), "")
        if not name:
            return {
                "ok": False,
                "country": iso,
                "brief": None,
                "error": f"unknown ISO3 code {iso!r}",
            }
        # local_only: no upstream calls and no artifact write (the MCP
        # container mounts the output volume read-only).
        brief = generate_country_summary(name, local_only=True)
        if brief is None:
            return {
                "ok": False,
                "country": iso,
                "brief": None,
                "error": "no country summary could be generated (insufficient indexed data yet)",
            }
        if not isinstance(brief, dict):
            raise TypeError("country summary returned an unexpected shape")
        # Attach the tiered indicator readings (funding, IDPs, refugees,
        # returnees) so one call gives the model both the narrative card and the
        # numbers, each labelled with its tier and as-of date.
        brief = dict(brief)
        try:
            from sightline_read import indicators as _ind

            series = _ind.series(_ind.SeriesQuery(country_iso3=iso, limit=50))
            brief["indicators"] = series.get("points", [])
            brief["indicator_note"] = series.get("tier_note", "")
            if not series.get("points"):
                brief["indicators_empty_reason"] = (
                    "No stored indicator rows yet — daily FTS ingest and weekly HDX/DTM ingest fill this."
                )
        except Exception as exc:  # noqa: BLE001 — numbers are additive, never fatal
            logger.warning("brief indicators failed for %s: %s", iso, exc)
        try:
            from sightline_read import indicators as _ind

            funding = _ind.appeal_funding(iso)
            # Sector detail stays out of the brief; the appeal rows carry the totals.
            for key, rows in (
                ("funding_by_appeal", funding["appeals"]),
                ("regional_appeals", funding["regional_appeals"]),
            ):
                if rows:
                    brief[key] = [{k: v for k, v in r.items() if k not in _SECTOR_KEYS} for r in rows]
        except Exception as exc:  # noqa: BLE001 — appeal rows are additive, never fatal
            logger.warning("brief funding by appeal failed for %s: %s", iso, exc)
        try:
            from datasources.hazards import get_active_hazards

            brief["live_hazards"] = get_active_hazards(country_iso3=iso, limit=10)
            brief["live_hazards_note"] = "Live operational signals (tier_3_telemetry) — awaiting field verification."
        except Exception as exc:  # noqa: BLE001 — additive, never fatal
            logger.warning("brief live_hazards failed for %s: %s", iso, exc)

        gaps = empty_sections(brief)
        if gaps:
            brief["empty_sections"] = gaps
            brief["empty_sections_note"] = EMPTY_SECTIONS_NOTE
        payload = {"ok": True, "country": iso, "brief": brief, "error": ""}
    except ImportError:
        return {
            "ok": False,
            "country": iso,
            "brief": None,
            "error": "country brief generator is not available in this deployment",
        }
    except Exception as exc:  # noqa: BLE001 — upstream/network failures are data, not crashes
        logger.warning("country brief failed for %s: %s", iso, exc)
        return {
            "ok": False,
            "country": iso,
            "brief": None,
            "error": f"country brief unavailable right now ({type(exc).__name__})",
        }
    _cache_set(iso, payload)
    return {**payload, "cache_hit": False}


def proposal_country_context(country_iso3: str, evidence_limit: int = 5) -> dict:
    """A09 M2: Source-backed country context for Proposal Studio.

    Reuses the exact same `sightline_read.indicators` + `sightline_read.corpus`
    read contract as MCP and the Sightline agent. Fail-soft by design: an
    unavailable indicator store or corpus never raises and never blocks editing.
    """
    iso = (country_iso3 or "").strip().upper()
    if len(iso) != 3 or not iso.isalpha():
        return {
            "ok": False,
            "country_iso3": iso,
            "country_name": "",
            "indicators": [],
            "recent_evidence": [],
            "degraded": False,
            "warnings": ["country_iso3 must be a 3-letter ISO3 code"],
            "tier_note": "",
        }

    country_name = ""
    try:
        from sitrep.countries import _COUNTRY_TO_ISO3

        country_name = next((n for n, code in _COUNTRY_TO_ISO3.items() if code == iso), "")
    except Exception:  # noqa: BLE001
        country_name = ""

    warnings: list[str] = []
    indicators_list: list[dict] = []
    tier_note = ""
    try:
        from sightline_read import indicators as _ind

        res = _ind.series(_ind.SeriesQuery(country_iso3=iso, limit=30))
        indicators_list = res.get("points", [])
        tier_note = res.get("tier_note", "")
    except Exception as exc:  # noqa: BLE001 — fail-soft: never block Proposal editing
        logger.warning("proposal_country_context indicators degraded for %s: %s", iso, exc)
        warnings.append(f"indicators_unavailable:{type(exc).__name__}")

    evidence_list: list[dict] = []
    if country_name:
        try:
            from sightline_read import corpus as _corpus

            lim = max(1, min(int(evidence_limit or 5), 10))
            hits = _corpus.search(
                "humanitarian needs displacement funding",
                filters=_corpus.SearchFilters(
                    countries=[country_name],
                    soft_per_report=_corpus.soft_cap_for(lim),
                    boost_primary=True,
                    defer_references=True,
                ),
                limit=lim,
            )
            for h in hits.get("items", []):
                evidence_list.append(
                    {
                        "report_id": h.get("report_id"),
                        "title": h.get("title", ""),
                        "date": h.get("published_at") or "",
                        "source": h.get("source_name") or "",
                        "url": h.get("url", ""),
                        "snippet": (h.get("snippet") or "")[:400],
                        **({"primary_country": h["primary_country"]} if h.get("primary_country") else {}),
                    }
                )
        except Exception as exc:  # noqa: BLE001 — fail-soft: never block Proposal editing
            logger.warning("proposal_country_context corpus degraded for %s: %s", iso, exc)
            warnings.append(f"corpus_unavailable:{type(exc).__name__}")
    else:
        warnings.append("unknown_iso3_no_corpus_lookup")

    hazards_list: list[dict] = []
    try:
        from datasources.hazards import get_active_hazards

        hazards_list = get_active_hazards(country_iso3=iso, limit=5)
    except Exception as exc:  # noqa: BLE001 — fail-soft
        logger.warning("proposal_country_context hazards degraded for %s: %s", iso, exc)
        warnings.append(f"hazards_unavailable:{type(exc).__name__}")

    return {
        "ok": True,
        "contract_version": "a09.proposal_context.v1",
        "country_iso3": iso,
        "country_name": country_name,
        "indicators": indicators_list,
        "recent_evidence": evidence_list,
        "live_hazards": hazards_list,
        "degraded": bool(warnings),
        "warnings": warnings,
        "tier_note": tier_note,
    }

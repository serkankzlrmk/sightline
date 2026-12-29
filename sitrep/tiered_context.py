"""
tiered_context.py — tier-separated numbers for SITREPs.

Implements the data-integration contract (docs/DATA_INTEGRATION_PLAN.md §1):

- Only ``tier_1_core`` points from the indicator store may supply exact figures
  in a SITREP ("Verified figures").
- ``tier_3_telemetry`` points and active live hazards (GDACS, NASA EONET/FIRMS,
  USGS) go to a separate "Live operational signals" block, explicitly marked as
  awaiting field verification, and are never offered to the model as figures.
- ``tier_2_context`` is left out of the figures block on purpose.

Everything here is best-effort: a missing store or unknown country returns
``None`` so the pipeline keeps running without enrichment.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

LIVE_SIGNALS_HEADING = "Live operational signals (awaiting field verification)"
VERIFIED_HEADING = "Verified figures (tier 1)"

_MAX_FIGURES = 12
_MAX_SIGNALS = 8


def _iso3_for(country: str) -> str:
    try:
        from reliefweb_api.country_codes import get_iso_code

        return (get_iso_code(country) or "").upper()
    except Exception:
        return ""


def _verified_figures(iso3: str, limit: int, exclude_funding: bool = False) -> list[dict[str, Any]]:
    """Newest national tier-1 point per (source, indicator).

    With ``exclude_funding`` the appeal funding indicators are dropped before the limit,
    because the SITREP already carries them as per-appeal lines.
    """
    from datasources import indicators as ind
    from sightline_read.indicators import FUNDING_INDICATORS, drop_shadowed_funding

    rows = drop_shadowed_funding(ind.latest(country_iso3=iso3, tier="tier_1_core", limit=500), iso3)
    if exclude_funding:
        rows = [r for r in rows if r.get("indicator") not in FUNDING_INDICATORS]
    newest: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        if r.get("source_tier") != "tier_1_core":  # defensive: never blend tiers
            continue
        if (r.get("admin_pcode") or "") != "" or r.get("value") is None:
            continue
        key = (r.get("source") or "", r.get("indicator") or "")
        if key not in newest or (r.get("as_of_date") or "") > (newest[key].get("as_of_date") or ""):
            newest[key] = r
    figures = [
        {
            "source": r.get("source", ""),
            "indicator": r.get("indicator", ""),
            "value": r.get("value"),
            "unit": r.get("unit", ""),
            "measure_type": r.get("measure_type", ""),
            "as_of_date": r.get("as_of_date", ""),
            "round": r.get("round", ""),
        }
        for r in newest.values()
    ]
    figures.sort(key=lambda f: (f["as_of_date"], f["source"], f["indicator"]), reverse=True)
    return figures[:limit]


def _live_signals(iso3: str, limit: int) -> list[dict[str, Any]]:
    """Tier-3 indicator points plus active live hazards for the country."""
    signals: list[dict[str, Any]] = []
    try:
        from datasources import hazards

        for h in hazards.get_active_hazards(country_iso3=iso3, limit=limit):
            signals.append(
                {
                    "source": h.get("source", ""),
                    "label": h.get("title", ""),
                    "severity": h.get("severity", ""),
                    "date": h.get("event_date", ""),
                    "url": h.get("url", ""),
                }
            )
    except Exception as exc:
        logger.info("Tiered context: live hazards unavailable for %s: %s", iso3, exc)
    try:
        from datasources import indicators as ind

        for r in ind.latest(country_iso3=iso3, tier="tier_3_telemetry", limit=limit):
            value = r.get("value")
            shown = r.get("value_text") or ("" if value is None else f"{value:g}")
            signals.append(
                {
                    "source": r.get("source", ""),
                    "label": f"{r.get('indicator', '')}: {shown} {r.get('unit', '')}".strip(),
                    "severity": "",
                    "date": r.get("as_of_date", ""),
                    "url": "",
                }
            )
    except Exception as exc:
        logger.info("Tiered context: tier-3 indicators unavailable for %s: %s", iso3, exc)
    return signals[:limit]


def fetch_tiered_context(
    country: str,
    *,
    max_figures: int = _MAX_FIGURES,
    max_signals: int = _MAX_SIGNALS,
    exclude_funding: bool = False,
) -> dict[str, Any] | None:
    """Tier-1 figures and tier-3 signals for ``country``, or None if neither."""
    iso3 = _iso3_for(country)
    if not iso3:
        return None
    try:
        figures = _verified_figures(iso3, max_figures, exclude_funding=exclude_funding)
    except Exception as exc:
        logger.info("Tiered context: indicator store unavailable for %s: %s", iso3, exc)
        figures = []
    signals = _live_signals(iso3, max_signals)
    if not figures and not signals:
        return None
    return {"country": country, "country_iso3": iso3, "verified_figures": figures, "live_signals": signals}


def _fmt_value(fig: dict[str, Any]) -> str:
    value = fig.get("value")
    if isinstance(value, (int, float)):
        text = f"{value:,.0f}" if abs(value) >= 100 else f"{value:,.2f}".rstrip("0").rstrip(".")
    else:
        text = str(value)
    unit = fig.get("unit") or ""
    return f"{text} {unit}".strip()


def _figure_line(fig: dict[str, Any]) -> str:
    extra = f", round {fig['round']}" if fig.get("round") else ""
    return (
        f"- {fig['indicator']}: {_fmt_value(fig)} "
        f"(source: {fig['source']}, as of {fig['as_of_date']}, {fig['measure_type']}{extra})"
    )


def _signal_line(sig: dict[str, Any]) -> str:
    sev = f"[{sig['severity']}] " if sig.get("severity") else ""
    date = f", {sig['date']}" if sig.get("date") else ""
    return f"- {sev}{sig['label']} (source: {sig['source']}{date})"


def format_tiered_for_prompt(ctx: dict[str, Any] | None) -> str:
    """Prompt block: tier-1 figures usable as numbers; tier-3 kept apart."""
    if not ctx:
        return ""
    lines: list[str] = []
    figures = ctx.get("verified_figures") or []
    signals = ctx.get("live_signals") or []
    if figures:
        lines.append(f"## {VERIFIED_HEADING}")
        lines.append(
            "Together with any appeal funding lines above, these are the ONLY figures you may state as exact numbers. "
            "Quote them with their source and "
            "as-of date. Do not add, average or convert them (stocks and flows, rounds and units never combine)."
        )
        lines.extend(_figure_line(f) for f in figures)
        lines.append("")
    if signals:
        lines.append(f"## {LIVE_SIGNALS_HEADING}")
        lines.append(
            "Unverified early-warning telemetry. Do NOT use these as figures or as evidence in the narrative. "
            "If you mention them at all, say they are live signals awaiting field verification."
        )
        lines.extend(_signal_line(s) for s in signals)
        lines.append("")
    return "\n".join(lines) + ("\n" if lines else "")


def format_tiered_markdown(ctx: dict[str, Any] | None) -> str:
    """Markdown sections for the saved SITREP (figures and signals apart)."""
    if not ctx:
        return ""
    md = ""
    figures = ctx.get("verified_figures") or []
    signals = ctx.get("live_signals") or []
    if figures:
        md += f"## {VERIFIED_HEADING}\n\n"
        md += "".join(_figure_line(f) + "\n" for f in figures)
        md += "\n"
    if signals:
        md += f"## {LIVE_SIGNALS_HEADING}\n\n"
        md += "_Unverified telemetry. Not used as figures in this report._\n\n"
        md += "".join(_signal_line(s) + "\n" for s in signals)
        md += "\n"
    return md

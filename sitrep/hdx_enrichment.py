"""
sitrep/hdx_enrichment.py
========================
HDX data enrichment for SITREP pipeline and weekly bulletin.

Fetches quantitative humanitarian data from HDX HAPI API
and formats it for injection into LLM prompts.

Used by:
- pipeline.py (Stage 1.5: fetch HDX context)
- weekly_bulletin.py (crisis summaries + key figures)
- rag_answers.py (quantitative context in RAG answers)
- executive_summary.py (key figures in executive summary)
- narrative_report.py (key figures in narrative)
"""

import logging
import re
from typing import Any

logger = logging.getLogger("hdx_enrichment")


# ---------------------------------------------------------------------------
# Country name → ISO code
# ---------------------------------------------------------------------------

from reliefweb_api.country_codes import get_iso_code

# ---------------------------------------------------------------------------
# HDX data fetching
# ---------------------------------------------------------------------------


def fetch_hdx_context(country: str) -> dict[str, Any] | None:
    """
    Fetch HDX context data for a country.

    Uses the HDXClient singleton initialized in server.py.
    Falls back gracefully if HDX is not available.

    Args:
        country: Country name (e.g., "Sudan", "Syria")

    Returns:
        HDX context dict with 'summary' and 'data_sources' keys,
        or None if HDX is unavailable or country not found.
    """
    iso_code = get_iso_code(country)
    if not iso_code:
        logger.warning("HDX: No ISO code found for country '%s'", country)
        return None

    try:
        from reliefweb_api.hdx_tools import get_hdx_client

        client = get_hdx_client()
        if not client:
            logger.info("HDX: Client not initialized, skipping enrichment")
            return None

        context = client.get_sitrep_context_sync(iso_code)

        # Check if we got any useful data
        has_summary = bool(context.get("summary"))
        has_data = bool(context.get("data_sources"))
        has_funding = bool(context.get("funding_appeals"))

        if not has_summary and not has_data and not has_funding:
            logger.info("HDX: No data available for %s (%s)", country, iso_code)
            return None

        # Add country metadata
        context["country"] = country
        context["country_code"] = iso_code

        logger.info(
            "HDX: Enrichment data fetched for %s (%s) — summary keys: %s, data categories: %s",
            country,
            iso_code,
            list(context.get("summary", {}).keys()),
            list(context.get("data_sources", {}).keys()),
        )
        return context

    except Exception as exc:
        logger.warning("HDX: Failed to fetch context for %s: %s", country, exc)
        return None


# ---------------------------------------------------------------------------
# Appeal funding: one line per appeal (OCHA FTS first, HDX HAPI fallback)
# ---------------------------------------------------------------------------

_FUNDING_SOURCE_LABELS = {"fts": "OCHA FTS", "hdx": "HDX HAPI"}
_FUNDING_KEY_FIGURES = 3
_FUNDING_SUMMARY_INSTRUCTION = (
    "Cite HDX as the source for the other figures, and OCHA FTS (or the source named on the line) "
    "for appeal funding. Do not add up appeals or plan years."
)
# Legacy bulletin text ("Humanitarian funding: $1.2M funded of $3.4M required (35%)") and the
# " Appeal funding: ..." suffix are removed by refresh_bulletin_funding.
_LEGACY_FUNDING_TEXT = re.compile(r"(; )?Humanitarian funding: \$[\d.,]+M funded of \$[\d.,]+M required \(\d+%\)(; )?")
_APPEAL_FUNDING_SUFFIX = re.compile(r"(?:^| )Appeal funding: .*$")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _funding_coverage(row: dict[str, Any]) -> float | None:
    coverage = row.get("coverage_pct")
    if _is_number(coverage):
        return float(coverage)
    required, received = row.get("required_usd"), row.get("received_usd")
    if _is_number(required) and _is_number(received) and required > 0:
        return received / required * 100
    return None


def funding_lines(rows: list[dict[str, Any]] | None) -> list[str]:
    """One sentence per appeal, naming its source and plan year. Amounts are never summed."""
    lines: list[str] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("appeal_name") or row.get("appeal_code") or "Appeal").replace(";", ",")
        code = str(row.get("appeal_code") or "").strip()
        ident = f"{code}, plan year {row.get('year')}" if code else f"plan year {row.get('year')}"
        required = row.get("required_usd")
        received = row.get("received_usd")
        if _is_number(received):
            amounts = f"${received:,.0f} received"
            if _is_number(required):
                amounts += f" of ${required:,.0f} required"
                pct = _funding_coverage(row)
                if pct is not None:
                    amounts += f" ({pct:.1f}%)"
        else:
            amounts = "received not available"
            if _is_number(required):
                amounts += f" of ${required:,.0f} required"
        parts = [f"{name} ({ident}): {amounts}"]
        parts.append(f"source {_FUNDING_SOURCE_LABELS.get(str(row.get('source') or ''), 'unknown source')}")
        if row.get("as_of_date"):
            parts.append(f"as of {row['as_of_date']}")
        if row.get("fetched_at"):
            parts.append(f"retrieved {str(row['fetched_at'])[:10]}")
        lines.append(", ".join(parts))
    return lines


def _funding_key_figures(rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """One bulletin key figure per appeal, at most _FUNDING_KEY_FIGURES."""
    figures: list[dict[str, Any]] = []
    appeals = [r for r in rows or [] if isinstance(r, dict)][:_FUNDING_KEY_FIGURES]
    for row in appeals:
        source = _FUNDING_SOURCE_LABELS.get(str(row.get("source") or ""), "unknown source")
        ident = " ".join(str(p) for p in (row.get("year"), row.get("appeal_code") or row.get("appeal_name")) if p)
        pct = _funding_coverage(row)
        figures.append(
            {
                "label": f"Funding {ident} ({source})".replace(";", ","),
                "value": f"{pct:.0f}% funded" if pct is not None else "received not available",
                "icon": "attach_money",
            }
        )
    return figures


def _appeal_block(hdx_context: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in (hdx_context.get("funding_appeals") or []) if isinstance(r, dict)]


# ---------------------------------------------------------------------------
# HDX data formatting for LLM prompts
# ---------------------------------------------------------------------------


def format_hdx_summary_for_prompt(hdx_context: dict[str, Any] | None) -> str:
    """
    Format HDX summary data for injection into an LLM prompt.

    Produces a concise, human-readable summary of key humanitarian figures
    that can be prepended to any SITREP/bulletin prompt.

    Args:
        hdx_context: Output from fetch_hdx_context(), or None

    Returns:
        Formatted string for LLM prompt, or empty string if no data.
    """
    if not hdx_context:
        return ""

    summary = hdx_context.get("summary", {})
    appeals = _appeal_block(hdx_context)
    if not summary and not appeals:
        return ""

    lines = []
    lines.append("## Quantitative Humanitarian Data (HDX)")
    lines.append(
        f"Source: Humanitarian Data Exchange (HDX) — country: {hdx_context.get('country', 'Unknown')} ({hdx_context.get('country_code', '??')})"
    )
    lines.append("")

    # Refugees
    if "refugees_total" in summary:
        val = summary["refugees_total"]
        if val and val > 0:
            lines.append(f"- **Total Refugees**: {val:,.0f}")

    # IDPs
    if "idps_total" in summary:
        val = summary["idps_total"]
        if val and val > 0:
            lines.append(f"- **Total IDPs (Internally Displaced)**: {val:,.0f}")

    # Appeal funding: one line per appeal, never summed
    for line in funding_lines(appeals):
        lines.append(f"- **Appeal funding**: {line}")

    # Risk
    if "risk_class" in summary:
        risk = summary["risk_class"]
        rank = summary.get("global_rank", "?")
        lines.append(f"- **INFORM Risk Class**: {risk} (Global Rank: {rank})")

    lines.append("")
    lines.append(f"Use these figures to support your analysis. {_FUNDING_SUMMARY_INSTRUCTION}")
    lines.append("")

    return "\n".join(lines)


def format_hdx_for_rag_context(hdx_context: dict[str, Any] | None) -> str:
    """
    Format HDX data as a numbered source for RAG answer context.

    This creates a "Source N" entry that can be appended to the
    retrieved context in rag_answers.py.

    Args:
        hdx_context: Output from fetch_hdx_context(), or None

    Returns:
        Formatted source text, or empty string if no data.
    """
    if not hdx_context:
        return ""

    data_sources = hdx_context.get("data_sources", {})
    appeals = _appeal_block(hdx_context)
    if not data_sources and not appeals:
        return ""

    lines = []
    lines.append("[HDX Quantitative Data]")
    lines.append(f"Country: {hdx_context.get('country', 'Unknown')} ({hdx_context.get('country_code', '??')})")
    lines.append("")

    if appeals:
        lines.append("### Appeal funding (one line per appeal, not summed)")
        lines.extend(f"  - {line}" for line in funding_lines(appeals))
        lines.append("")

    for category, data in data_sources.items():
        if not data or not isinstance(data, dict):
            continue

        data.get("source", "HDX")
        record_count = data.get("record_count", 0)
        preview = data.get("data_preview", [])

        if record_count == 0:
            continue

        # Category label mapping
        category_labels = {
            "availability": "Data Availability",
            "refugees": "Refugees & Persons of Concern",
            "idps": "Internally Displaced Persons",
            "funding": "Humanitarian Funding",
            "conflict": "Conflict Events",
            "national_risk": "INFORM Risk Index",
            "population": "Baseline Population",
            "food_security": "Food Security (IPC)",
            "operational_presence": "Operational Presence",
        }

        label = category_labels.get(category, category.replace("_", " ").title())
        lines.append(f"### {label} ({record_count} records)")

        # Add preview data (first 3 records)
        for _i, record in enumerate(preview[:3]):
            if isinstance(record, dict):
                # Extract key fields based on category
                if category == "refugees":
                    pop = record.get("population", 0)
                    year = record.get("year", "?")
                    origin = record.get("origin_country_name", "?")
                    asylum = record.get("asylum_country_name", "?")
                    lines.append(f"  - {origin} → {asylum}: {pop:,.0f} persons ({year})")
                elif category == "idps":
                    pop = record.get("population", 0)
                    year = record.get("year", "?")
                    admin1 = record.get("admin1_name", "Unknown region")
                    lines.append(f"  - {admin1}: {pop:,.0f} IDPs ({year})")
                elif category == "funding":
                    req = record.get("requirements_usd", 0) or 0
                    fund = record.get("funding_usd", 0) or 0
                    plan = record.get("plan_name", "?")
                    lines.append(f"  - {plan}: ${fund:,.0f} funded / ${req:,.0f} required")
                elif category == "conflict":
                    events = record.get("events", 0)
                    fatalities = record.get("fatalities", 0)
                    year = record.get("year", "?")
                    admin1 = record.get("admin1_name", "?")
                    lines.append(f"  - {admin1}: {events} events, {fatalities} fatalities ({year})")
                elif category == "national_risk":
                    risk_class = record.get("risk_class", "?")
                    rank = record.get("global_rank", "?")
                    overall = record.get("overall_risk", "?")
                    lines.append(f"  - Risk class: {risk_class}, Global rank: {rank}, Overall risk: {overall}")
                else:
                    # Generic: show first 3 key-value pairs
                    kv_pairs = list(record.items())[:3]
                    kv_str = ", ".join(f"{k}: {v}" for k, v in kv_pairs)
                    lines.append(f"  - {kv_str}")

        lines.append("")

    if appeals:
        lines.append("Appeal funding sources: OCHA FTS, or HDX HAPI where the line says so.")
    lines.append("Source: Humanitarian Data Exchange (HDX) — https://data.humdata.org/")
    return "\n".join(lines)


def format_hdx_for_bulletin(hdx_context: dict[str, Any] | None) -> dict[str, Any]:
    """
    Format HDX data for inclusion in a weekly bulletin crisis entry.

    Returns a dict with:
    - key_figures: list of {label, value, icon} dicts for the bulletin
    - context_text: short text for the LLM crisis summary prompt
    - data_sources: raw data_sources dict for detailed view

    Args:
        hdx_context: Output from fetch_hdx_context(), or None

    Returns:
        Dict with key_figures, context_text, data_sources keys.
    """
    empty_result = {"key_figures": [], "context_text": "", "data_sources": {}, "funding_appeals": []}

    if not hdx_context:
        return empty_result

    summary = hdx_context.get("summary", {})
    data_sources = hdx_context.get("data_sources", {})
    appeals = _appeal_block(hdx_context)

    if not summary and not data_sources and not appeals:
        return empty_result

    key_figures = []
    context_parts = []

    # Refugees
    if "refugees_total" in summary:
        val = summary["refugees_total"]
        if val and val > 0:
            key_figures.append(
                {
                    "label": "Refugees",
                    "value": f"{val:,.0f}",
                    "icon": "people",
                }
            )
            context_parts.append(f"{val:,.0f} refugees")

    # IDPs
    if "idps_total" in summary:
        val = summary["idps_total"]
        if val and val > 0:
            key_figures.append(
                {
                    "label": "IDPs",
                    "value": f"{val:,.0f}",
                    "icon": "home",
                }
            )
            context_parts.append(f"{val:,.0f} internally displaced persons")

    # Funding: one key figure per appeal (see funding_lines for the text)
    key_figures.extend(_funding_key_figures(appeals))

    # Risk
    if "risk_class" in summary:
        risk = summary["risk_class"]
        rank = summary.get("global_rank", "?")
        key_figures.append(
            {
                "label": "Risk Level",
                "value": f"{risk} (#{rank})",
                "icon": "warning",
            }
        )
        context_parts.append(f"INFORM risk class: {risk}, global rank: {rank}")

    # Operational presence — active organizations working in the country.
    # This is HDX's most widely-available dataset (present for far more
    # countries than refugees/funding), so it fills the gap on cards where
    # the quantitative figures above are missing.
    op_presence = (data_sources or {}).get("operational_presence", {})
    if isinstance(op_presence, dict) and op_presence.get("record_count", 0):
        org_names = set()
        for rec in op_presence.get("data_preview", []) or []:
            if not isinstance(rec, dict):
                continue
            org = rec.get("org_name") or rec.get("organization") or rec.get("name") or rec.get("org_acronym")
            if org:
                org_names.add(str(org))
        if org_names:
            org_list = sorted(org_names)[:6]
            key_figures.append(
                {
                    "label": "Active Orgs",
                    "value": f"{len(org_names)}",
                    "icon": "groups",
                    "orgs": org_list,
                }
            )
            context_parts.append(f"active organizations: {', '.join(org_list[:4])}")

    context_text = ""
    if context_parts:
        context_text = "HDX data: " + "; ".join(context_parts) + "."
    if appeals:
        appeal_text = "Appeal funding: " + "; ".join(funding_lines(appeals)) + "."
        context_text = f"{context_text} {appeal_text}".strip()

    return {
        "key_figures": key_figures,
        "context_text": context_text,
        "data_sources": data_sources,
        "funding_appeals": appeals,
    }


def refresh_bulletin_funding(hdx_data: dict[str, Any], iso3: str) -> dict[str, Any]:
    """Replace the funding part of a bulletin HDX summary with the current per-appeal rows.

    Removes the summed funding figure of older summaries (key figures labelled "Funding...",
    data_sources["funding"], the legacy "Humanitarian funding" text and the appeal suffix).
    The rows come from the indicator store (current_funding), else the cached
    funding_appeals, else none. An empty summary is returned unchanged.
    """
    if not hdx_data:
        return hdx_data
    from sightline_read.indicators import current_funding

    appeals = list(current_funding(iso3) or hdx_data.get("funding_appeals") or [])

    figures: list[dict[str, Any]] = []
    insert_at: int | None = None
    for figure in hdx_data.get("key_figures") or []:
        if str(figure.get("label", "")).startswith("Funding"):
            if insert_at is None:
                insert_at = len(figures)
            continue
        figures.append(figure)
    new_figures = _funding_key_figures(appeals)
    if insert_at is None:
        figures.extend(new_figures)
    else:
        figures[insert_at:insert_at] = new_figures

    text = _LEGACY_FUNDING_TEXT.sub(
        lambda m: "; " if m.group(1) and m.group(2) else "", str(hdx_data.get("context_text") or "")
    )
    text = _APPEAL_FUNDING_SUFFIX.sub("", text).strip()
    text = re.sub(r"^HDX data: \.$", "", text).strip()
    if appeals:
        appeal_text = "Appeal funding: " + "; ".join(funding_lines(appeals)) + "."
        text = f"{text} {appeal_text}".strip()

    refreshed = dict(hdx_data)
    refreshed["key_figures"] = figures
    refreshed["context_text"] = text
    refreshed["data_sources"] = {k: v for k, v in (hdx_data.get("data_sources") or {}).items() if k != "funding"}
    refreshed["funding_appeals"] = appeals
    return refreshed


def format_hdx_for_narrative(hdx_context: dict[str, Any] | None) -> str:
    """
    Format HDX data for injection into the narrative report prompt.

    Produces a "Key Quantitative Data" section that can be added
    between the executive summary and cluster summaries.

    Args:
        hdx_context: Output from fetch_hdx_context(), or None

    Returns:
        Formatted string for narrative prompt, or empty string.
    """
    if not hdx_context:
        return ""

    summary = hdx_context.get("summary", {})
    appeals = _appeal_block(hdx_context)
    if not summary and not appeals:
        return ""

    lines = []
    lines.append("## Key Quantitative Data (HDX)")
    lines.append(f"Country: {hdx_context.get('country', 'Unknown')} ({hdx_context.get('country_code', '??')})")
    lines.append("")

    # Build a structured data section
    data_items = []

    if "refugees_total" in summary:
        val = summary["refugees_total"]
        if val and val > 0:
            data_items.append(f"- **Total Refugees**: {val:,.0f}")

    if "idps_total" in summary:
        val = summary["idps_total"]
        if val and val > 0:
            data_items.append(f"- **Total IDPs**: {val:,.0f}")

    for line in funding_lines(appeals):
        data_items.append(f"- **Appeal funding**: {line}")

    if "risk_class" in summary:
        risk = summary["risk_class"]
        rank = summary.get("global_rank", "?")
        data_items.append(f"- **INFORM Risk**: {risk} class, global rank #{rank}")

    if not data_items:
        return ""

    lines.extend(data_items)
    lines.append("")
    lines.append(f"Incorporate these figures into the report where relevant. {_FUNDING_SUMMARY_INSTRUCTION}")
    lines.append("")

    return "\n".join(lines)

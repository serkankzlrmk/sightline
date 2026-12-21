"""GDELT media-signal tool — local reads of the hourly news_signals store (tier_3, unverified)."""

from __future__ import annotations

import json
import logging

from langchain_core.tools import tool

logger = logging.getLogger(__name__)


@tool
def gdelt_news_signals(country_iso3: str, hours: int = 48, limit: int = 20) -> str:
    """List recent news headlines about a crisis country that mention humanitarian terms (GDELT).

    Reads Sightline's own store, refreshed hourly; it never calls GDELT live. Headlines are
    keyword-matched media coverage, not verified facts: present them in a separate
    "media signals, unverified" note, never quote them as casualties, displacement or damage,
    and confirm anything important with ReliefWeb reports or official sources. Only the
    countries in GDELT_COUNTRIES are tracked; ``tracked: false`` means no coverage, not no news.

    Args:
        country_iso3: ISO3 country code, e.g. "SDN".
        hours: look-back window in hours (1-336, default 48).
        limit: max headlines (1-100, default 20).
    """
    from datasources import gdelt

    try:
        result = gdelt.recent_signals(country_iso3, hours=hours, limit=limit)
    except Exception as exc:  # noqa: BLE001 — a store problem must not break the chat turn
        logger.warning("gdelt_news_signals failed: %s", exc)
        return json.dumps({"ok": False, "error": "media signal store unavailable"})
    return json.dumps({"ok": True, **result}, ensure_ascii=False)


GDELT_TOOLS = [gdelt_news_signals]

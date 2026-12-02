"""WHO GHO health-context tool."""

from __future__ import annotations

import json

from langchain_core.tools import tool

from reliefweb_api.who_gho_client import INDICATORS, get_who_client, init_who_client


@tool
def who_health_indicator(iso3: str, indicator: str = "WHOSIS_000001") -> str:
    """WHO health indicator for a country (life expectancy, under-5 mortality, physicians).

    Use for health-system context and baseline comparisons. tier_2_context: cite as
    context with the year, not as a crisis figure.

    Args:
        iso3: 3-letter country code, e.g. "SDN".
        indicator: WHOSIS_000001 (life expectancy), MDG_0000000001 (under-5 mortality),
            WHS4_100 (physicians per 10k), WHOSIS_000002 (healthy life expectancy).
    """
    client = get_who_client()
    if client is None:
        return json.dumps({"ok": False, "error": "WHO client not initialised"})
    result = client.indicator_data(indicator, iso3)
    if result.get("ok") and not result.get("latest"):
        result["note"] = "WHO has no row for this country/indicator pair."
    return json.dumps(result, ensure_ascii=False)


WHO_TOOLS = [who_health_indicator]


def init_who_tools(**kwargs) -> bool:
    return init_who_client(**kwargs)


__all__ = ["INDICATORS", "WHO_TOOLS", "init_who_tools", "who_health_indicator"]

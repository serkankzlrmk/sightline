"""IMF DataMapper tools — macro context (tier_2)."""

from __future__ import annotations

import json
import logging

from langchain_core.tools import tool

from reliefweb_api.imf_client import INDICATORS, get_imf_client, init_imf_client

logger = logging.getLogger(__name__)


@tool
def imf_indicator(iso3: str, indicator: str = "NGDP_RPCH") -> str:
    """Get an IMF macro indicator time series for a country (GDP growth, GDP, inflation, population).

    Use for economic context before or alongside humanitarian needs — e.g. currency pressure,
    inflation, GDP collapse. This is tier_2_context: cite it as context, not as a crisis figure.

    Args:
        iso3: 3-letter country code, e.g. "SDN".
        indicator: one of NGDP_RPCH (real GDP growth %), NGDPD (GDP USD bn),
            PCPIPCH (inflation %), LP (population millions). Default NGDP_RPCH.
    """
    client = get_imf_client()
    if client is None:
        return json.dumps({"ok": False, "error": "IMF client not initialised"})
    result = client.indicator_series(indicator, iso3)
    if result.get("ok") and not result.get("series"):
        result["note"] = "No IMF data for this country/indicator pair."
    return json.dumps(result, ensure_ascii=False)


IMF_TOOLS = [imf_indicator]


def init_imf_tools(**kwargs) -> bool:
    return init_imf_client(**kwargs)


__all__ = ["IMF_TOOLS", "INDICATORS", "imf_indicator", "init_imf_tools"]

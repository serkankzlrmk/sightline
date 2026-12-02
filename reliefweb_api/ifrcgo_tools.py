"""IFRC GO appeal tool (keyless)."""

from __future__ import annotations

import json

from langchain_core.tools import tool

from reliefweb_api.ifrcgo_client import get_ifrcgo_client, init_ifrcgo_client


@tool
def ifrc_appeals(country_iso3: str = "", keyword: str = "", limit: int = 10) -> str:
    """IFRC emergency appeals with requested/funded amounts and beneficiaries.

    Use to see active humanitarian appeals and their funding status for a country
    or a keyword (drought, flood, cholera). tier_1_core: cite with the appeal name
    and dates.

    Args:
        country_iso3: optional ISO3 filter, e.g. "SDN".
        keyword: optional name keyword, e.g. "drought".
        limit: max appeals (1-50, default 10).
    """
    client = get_ifrcgo_client()
    if client is None:
        return json.dumps({"ok": False, "error": "IFRC GO client not initialised"})
    return json.dumps(client.appeals(country_iso3=country_iso3, keyword=keyword, limit=limit), ensure_ascii=False)


IFRCGO_TOOLS = [ifrc_appeals]


def init_ifrcgo_tools(**kwargs) -> bool:
    return init_ifrcgo_client(**kwargs)

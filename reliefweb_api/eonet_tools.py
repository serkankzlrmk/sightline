"""NASA EONET tools — natural-event telemetry (tier_3, unverified signals)."""

from __future__ import annotations

import json
import logging

from langchain_core.tools import tool

from reliefweb_api.eonet_client import get_eonet_client, init_eonet_client

logger = logging.getLogger(__name__)


@tool
def eonet_events(category: str = "", days: int = 30, limit: int = 15) -> str:
    """List recent natural events detected by NASA satellites (wildfires, storms, volcanoes, floods).

    Use as an EARLY-WARNING signal layer only: events are satellite detections, not verified
    impacts. Present results in a separate "live operational signals" note labelled
    "awaiting field verification"; never quote them as casualties, damage or displacement.

    Args:
        category: optional EONET category id (e.g. "wildfires", "severeStorms", "volcanoes", "floods").
        days: look-back window in days (1-365, default 30).
        limit: max events (1-50, default 15).
    """
    from sightline_read.local_first import hazards_local

    local = hazards_local("eonet_events", event_type=category, days=days, limit=limit)
    if local is not None:
        return local
    client = get_eonet_client()
    if client is None:
        return json.dumps({"ok": False, "error": "EONET client not initialised"})
    result = client.get_events(category=category, days=days, limit=limit)
    return json.dumps(result, ensure_ascii=False)


EONET_TOOLS = [eonet_events]


def init_eonet_tools(**kwargs) -> bool:
    return init_eonet_client(**kwargs)

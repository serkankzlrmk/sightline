"""
Group D — account tools (spec §5).

`get_quota_status` is the user's self-service view: tier, remaining daily
quota per group, whether BYOK is active. Real counters land in T5; this module
already exposes the shape so clients can rely on it from day one.
"""

from __future__ import annotations

import json


def register(app, settings) -> None:
    @app.tool(
        description=(
            "Show this connection's Sightline tier, remaining daily quota for indexed "
            "and live tools, and whether bring-your-own-key is active. Use this when the "
            "user asks how much they can query today, or before heavy research batches."
        )
    )
    def get_quota_status() -> str:
        # T5 replaces these with real per-user counters from mcp_quota.
        payload = {
            "ok": True,
            "tier": "free",
            "quota": {
                "index": {"limit": 200, "used": 0, "remaining": 200, "group": "indexed evidence"},
                "live": {"limit": 10, "used": 0, "remaining": 10, "group": "live search"},
            },
            "burst": {"limit_per_minute": 30},
            "byok_active": False,
            "resets_at": "00:00 UTC",
            "note": "Read-only access. Sightline logs tool calls, never your chat.",
        }
        return json.dumps(payload)

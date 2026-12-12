"""
Group D — account tools (spec §5).

`get_quota_status` is the user's self-service view: tier, remaining daily quota
per group, whether BYOK is active. Counters come from the real quota store (T5),
so the answer matches what the gate actually enforces.
"""

from __future__ import annotations

import json

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

from mcp_server import quota as quota_store
from mcp_server.identity import context_identity
from mcp_server.settings import Settings
from mcp_server.tools._params import describe_params


def register(app, settings: Settings) -> None:
    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Show this connection's Sightline tier, remaining daily quota for indexed "
            "and live tools, and whether bring-your-own-key is active. Use this when the "
            "user asks how much they can query today, or before heavy research batches."
        ),
    )
    @describe_params
    def get_quota_status(ctx: Context) -> str:
        uid, _client, tier, byok = context_identity(ctx, settings)
        status = quota_store.status(uid, tier=tier, byok=byok)
        payload = {
            "ok": True,
            **status,
            "note": "Read-only access. Sightline logs tool calls, never your chat.",
        }
        return json.dumps(payload, ensure_ascii=False)

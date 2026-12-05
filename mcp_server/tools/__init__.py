"""MCP tool catalogue.

Each module exposes `register(app, settings)` and is imported here. Phases:
  quota.py   get_quota_status (Group D)        — ships with the skeleton (T2)
  index.py   Group A index tools               — T4
  live.py    Group C live tools (quota-gated)  — deferred (owner: plan costs)
  checks.py  Group B deterministic checks      — T6
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def register_all(app, settings) -> list[str]:
    """Register every available tool module; a broken module degrades gracefully."""
    registered: list[str] = []
    for module_name in ("quota", "index", "checks", "skills", "live"):
        try:
            module = __import__(f"mcp_server.tools.{module_name}", fromlist=["register"])
        except ImportError:
            continue  # phase not shipped yet
        except Exception as exc:  # noqa: BLE001
            logger.error("MCP: tool module %s failed to import: %s", module_name, exc)
            continue
        try:
            module.register(app, settings)
            registered.append(module_name)
        except Exception as exc:  # noqa: BLE001
            logger.error("MCP: tool module %s failed to register: %s", module_name, exc)
    logger.info("MCP: tool modules registered: %s", registered or "(none)")
    return registered

"""Sightline humanitarian skills & always-on ethics guardrail package.

Single source of truth shared between:
  - Sightline Chat (`agent/relief_agent.py`) via `SKILL_TOOLS` and compact catalog prompt
  - Sightline MCP (`mcp_server/tools/skills.py`, `mcp_server/resources.py`)
"""

from skills.ethics_guardrail import ETHICS_GUARDRAIL_PROMPT, check_ethics_guardrail
from skills.registry import (
    SKILL_TOOLS,
    get_skill,
    list_skills,
    load_reference,
    render_catalog_prompt,
)

__all__ = [
    "ETHICS_GUARDRAIL_PROMPT",
    "SKILL_TOOLS",
    "check_ethics_guardrail",
    "get_skill",
    "list_skills",
    "load_reference",
    "render_catalog_prompt",
]

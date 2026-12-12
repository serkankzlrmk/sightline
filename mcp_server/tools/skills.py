"""mcp_server.tools.skills — read-only humanitarian skills & always-on ethics guardrail.

Exposes Sightline's single-source `skills/` registry to external MCP clients
(Claude, ChatGPT, Gemini, IDEs) with progressive disclosure:
  - `list_skills`: lightweight catalog of available methodology skills & references
  - `get_skill`: full `SKILL.md` instructions or a specific `references/*.md` table
  - `check_ethics_guardrail`: deterministic Do No Harm & data-protection audit
"""

from __future__ import annotations

import json
import logging

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations

from mcp_server import audit, quota
from mcp_server.identity import context_identity
from mcp_server.settings import Settings
from mcp_server.tools._params import describe_params
from skills.ethics_guardrail import check_ethics_guardrail as _run_ethics_check
from skills.registry import get_skill as _get_skill
from skills.registry import list_skills as _list_skills
from skills.registry import load_reference as _load_reference

logger = logging.getLogger(__name__)

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)


def register(app, settings: Settings) -> None:
    @app.tool(
        annotations=READ_ONLY,
        description=(
            "List Sightline's humanitarian methodology skills (e.g. JIAF 2.0 SITREP synthesis, "
            "Sphere/CHS proposal auditing) and their optional reference tables. Call before drafting "
            "specialized humanitarian outputs to pick the right workflow."
        ),
    )
    @describe_params
    def list_skills(ctx: Context) -> str:
        uid, _client_id, tier, _byok = context_identity(ctx, settings)
        decision = quota.check_and_consume(uid, quota.GROUP_INDEX, tier=tier)
        if not decision.allowed:
            return json.dumps({"ok": False, "error": decision.message})
        items = _list_skills()
        audit.log_event(
            uid=uid,
            tool="list_skills",
            args={},
            quota_group=quota.GROUP_INDEX,
            status="ok",
        )
        return json.dumps({"ok": True, "skills": items}, ensure_ascii=False)

    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Load full instructions for a Sightline humanitarian skill by id (such as "
            "'sitrep-evidence-synthesis' or 'proposal-logframe-auditor'). Optionally pass "
            "`reference` (a filename from the skill's references list) to load detailed "
            "standards tables (e.g. Sphere 2018 minimums or CHS 2024 audit checks) on demand."
        ),
    )
    @describe_params
    def get_skill(ctx: Context, skill_id: str, reference: str = "") -> str:
        """Args:
        skill_id: Skill identifier from list_skills.
        reference: Optional reference markdown filename inside the skill's references/.
        """
        uid, _client_id, tier, _byok = context_identity(ctx, settings)
        decision = quota.check_and_consume(uid, quota.GROUP_INDEX, tier=tier)
        if not decision.allowed:
            return json.dumps({"ok": False, "error": decision.message})
        skill = _get_skill(skill_id)
        if not skill:
            available = [s["id"] for s in _list_skills()]
            audit.log_event(
                uid=uid,
                tool="get_skill",
                args={"skill_id": skill_id},
                quota_group=quota.GROUP_INDEX,
                status="error",
            )
            return json.dumps(
                {"ok": False, "error": f"Unknown skill '{skill_id}'. Available: {available}"},
                ensure_ascii=False,
            )
        if reference:
            content = _load_reference(skill_id, reference)
            if content is None:
                audit.log_event(
                    uid=uid,
                    tool="get_skill",
                    args={"skill_id": skill_id, "reference": reference},
                    quota_group=quota.GROUP_INDEX,
                    status="error",
                )
                return json.dumps(
                    {
                        "ok": False,
                        "error": f"Reference '{reference}' not found for '{skill_id}'. Available: {skill['references']}",
                    },
                    ensure_ascii=False,
                )
            audit.log_event(
                uid=uid,
                tool="get_skill",
                args={"skill_id": skill_id, "reference": reference},
                quota_group=quota.GROUP_INDEX,
                status="ok",
            )
            return json.dumps(
                {"ok": True, "skill_id": skill["id"], "reference": reference, "content": content},
                ensure_ascii=False,
            )
        audit.log_event(
            uid=uid,
            tool="get_skill",
            args={"skill_id": skill_id},
            quota_group=quota.GROUP_INDEX,
            status="ok",
        )
        return json.dumps({"ok": True, "skill": skill}, ensure_ascii=False)

    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Run Sightline's deterministic humanitarian ethics & Do No Harm guardrail on a draft "
            "SITREP, proposal, or brief. Flags personal PII (emails, phones, beneficiary IDs), "
            "high-precision GPS coordinates of camps/shelters/clinics, unverified 'Famine' / IPC Phase 5 "
            "declarations, and non-neutral wording. Always run before finalizing sensitive outputs."
        ),
    )
    @describe_params
    def check_ethics_guardrail(ctx: Context, text: str) -> str:
        """Args:
        text: Draft humanitarian text to audit for Do No Harm and data protection compliance.
        """
        uid, _client_id, tier, _byok = context_identity(ctx, settings)
        decision = quota.check_and_consume(uid, quota.GROUP_INDEX, tier=tier)
        if not decision.allowed:
            return json.dumps({"ok": False, "error": decision.message})
        result = _run_ethics_check(text)
        audit.log_event(
            uid=uid,
            tool="check_ethics_guardrail",
            args={"chars": len(text or ""), "findings": len(result["findings"])},
            quota_group=quota.GROUP_INDEX,
            status="ok",
        )
        return json.dumps({"ok": True, **result}, ensure_ascii=False)

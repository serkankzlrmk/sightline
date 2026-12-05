"""Single-source humanitarian skill registry (progressive disclosure).

Reads `skills/<slug>/SKILL.md` and optional `skills/<slug>/references/*.md`.
Exposes:
  - Python API (`list_skills`, `get_skill`, `load_reference`, `render_catalog_prompt`)
  - LangChain native tools (`SKILL_TOOLS`) for Sightline Chat (`agent/relief_agent.py`)
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

from langchain_core.tools import tool

from skills.ethics_guardrail import check_ethics_guardrail

logger = logging.getLogger(__name__)

SKILLS_ROOT = Path(__file__).resolve().parent


def _parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    """Parse simple YAML-like frontmatter delimited by `---` lines (stdlib only)."""
    text = raw.lstrip("\ufeff")
    if not text.startswith("---"):
        return {}, text.strip()
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text.strip()
    meta_block, body = parts[1], parts[2].strip()
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for line in meta_block.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key:
            meta.setdefault(current_list_key, []).append(stripped[2:].strip().strip("\"'"))
            continue
        current_list_key = None
        if ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        key = key.strip()
        val = val.strip()
        if not val:
            meta[key] = []
            current_list_key = key
        elif val.startswith("[") and val.endswith("]"):
            items = [x.strip().strip("\"'") for x in val[1:-1].split(",") if x.strip()]
            meta[key] = items
        else:
            meta[key] = val.strip("\"'")
    return meta, body


@lru_cache(maxsize=1)
def _load_all_skills() -> dict[str, dict[str, Any]]:
    registry: dict[str, dict[str, Any]] = {}
    if not SKILLS_ROOT.is_dir():
        return registry
    for entry in sorted(SKILLS_ROOT.iterdir()):
        if not entry.is_dir() or entry.name.startswith((".", "_")):
            continue
        skill_file = entry / "SKILL.md"
        if not skill_file.is_file():
            continue
        raw = skill_file.read_text(encoding="utf-8")
        meta, body = _parse_frontmatter(raw)
        skill_id = str(meta.get("id") or entry.name).strip()
        refs_dir = entry / "references"
        refs: list[str] = []
        if refs_dir.is_dir():
            refs = sorted(p.name for p in refs_dir.iterdir() if p.is_file() and p.suffix == ".md")
        registry[skill_id] = {
            "id": skill_id,
            "title": str(meta.get("title") or skill_id),
            "domain": str(meta.get("domain") or "humanitarian"),
            "when_to_use": str(meta.get("when_to_use") or ""),
            "required_tools": list(meta.get("required_tools") or []),
            "standards": list(meta.get("standards") or []),
            "references": refs,
            "body": body,
            "path": str(skill_file),
            "dir": entry,
        }
    return registry


def clear_cache() -> None:
    """Clear the cached skill registry (useful in tests)."""
    _load_all_skills.cache_clear()


def list_skills() -> list[dict[str, Any]]:
    """Return lightweight catalog entries for progressive disclosure."""
    out: list[dict[str, Any]] = []
    for s in _load_all_skills().values():
        out.append(
            {
                "id": s["id"],
                "title": s["title"],
                "domain": s["domain"],
                "when_to_use": s["when_to_use"],
                "required_tools": s["required_tools"],
                "standards": s["standards"],
                "references": s["references"],
            }
        )
    return out


def get_skill(skill_id: str) -> dict[str, Any] | None:
    """Return full metadata + markdown instructions for one skill."""
    key = (skill_id or "").strip().lower()
    skill = _load_all_skills().get(key)
    if not skill:
        return None
    return {
        "id": skill["id"],
        "title": skill["title"],
        "domain": skill["domain"],
        "when_to_use": skill["when_to_use"],
        "required_tools": skill["required_tools"],
        "standards": skill["standards"],
        "references": skill["references"],
        "instructions": skill["body"],
    }


def load_reference(skill_id: str, filename: str) -> str | None:
    """Load a specific reference markdown file inside `skills/<id>/references/`."""
    key = (skill_id or "").strip().lower()
    skill = _load_all_skills().get(key)
    if not skill:
        return None
    clean = Path(filename or "").name  # prevent path traversal
    if not clean or clean not in skill["references"]:
        return None
    ref_path = skill["dir"] / "references" / clean
    if not ref_path.is_file():
        return None
    return ref_path.read_text(encoding="utf-8")


def render_catalog_prompt() -> str:
    """Render a compact skill index for the agent system prompt (progressive disclosure)."""
    items = list_skills()
    if not items:
        return ""
    lines = [
        "## HUMANITARIAN SKILLS (LOAD ON DEMAND)",
        "For specialized humanitarian workflows, call `load_humanitarian_skill(skill_id)` BEFORE drafting so you follow the exact domain standard and tool sequence:",
    ]
    for item in items:
        refs = f" (references: {', '.join(item['references'])})" if item["references"] else ""
        lines.append(f"- `{item['id']}`: {item['when_to_use']}{refs}")
    lines.append(
        "Before finalizing any SITREP, proposal, or sensitive brief, call `check_humanitarian_ethics(text)` to catch PII, sensitive camp coordinates, unverified famine claims, or partisan phrasing."
    )
    return "\n".join(lines)


# ── LangChain native tools for Sightline Chat ─────────────────────────────────


@tool
def list_humanitarian_skills() -> str:
    """List available Sightline humanitarian methodology skills and their optional reference tables."""
    return json.dumps({"skills": list_skills()}, ensure_ascii=False)


@tool
def load_humanitarian_skill(skill_id: str, reference: str = "") -> str:
    """Load full instructions for a humanitarian skill (e.g. 'sitrep-evidence-synthesis', 'proposal-logframe-auditor').

    Optionally pass `reference` (a filename listed in the skill's `references` array) to load
    detailed standards tables (such as Sphere 2018 minimums or CHS 2024 audit checks) on demand.
    """
    skill = get_skill(skill_id)
    if not skill:
        available = [s["id"] for s in list_skills()]
        return json.dumps(
            {"error": True, "message": f"Unknown skill '{skill_id}'. Available: {available}"},
            ensure_ascii=False,
        )
    if reference:
        ref_text = load_reference(skill_id, reference)
        if ref_text is None:
            return json.dumps(
                {
                    "error": True,
                    "message": f"Reference '{reference}' not found for '{skill_id}'. Available: {skill['references']}",
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {"skill_id": skill["id"], "reference": Path(reference).name, "content": ref_text},
            ensure_ascii=False,
        )
    return json.dumps(skill, ensure_ascii=False)


@tool
def check_humanitarian_ethics(text: str) -> str:
    """Run the deterministic Do No Harm & Data Protection check on a draft report or proposal.

    Flags personal PII (emails, phones, beneficiary IDs), precise GPS coordinates of vulnerable
    sites (camps, clinics, shelters), unverified 'Famine' / IPC Phase 5 claims, and non-neutral wording.
    """
    return json.dumps(check_ethics_guardrail(text), ensure_ascii=False)


SKILL_TOOLS = [list_humanitarian_skills, load_humanitarian_skill, check_humanitarian_ethics]

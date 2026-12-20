"""
Composite chat tools: one call per question for displacement and funding.

``get_displacement`` and ``get_funding`` replace seven narrower tools in the
agent's tool set (HDX refugees / IDPs / funding, UNHCR population, IDMC
displacement, FTS plan and gap). They call those tools internally, so every
source keeps its local-first path (``LOCAL_FIRST_TOOLS``), its live fallback
and its provenance. Each source's answer is returned under its own name, so
the model can cite and compare them.

Only sources whose client initialised are used; ``build_composite_tools``
returns no composite at all when none of its sources is available.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool

logger = logging.getLogger(__name__)

# Inner tool name -> (kind, args builder). Kinds: "idps", "refugees".
_DISPLACEMENT_SOURCES: dict[str, tuple[str, Callable[[str, bool, int], dict]]] = {
    "hdx_get_idps": ("idps", lambda c, d, y: {"country_code": c, "detail": d}),
    "idmc_displacement": ("idps", lambda c, d, y: {"iso3": c}),
    "hdx_get_refugees": ("refugees", lambda c, d, y: {"country_code": c, "detail": d}),
    "unhcr_population": ("refugees", lambda c, d, y: {"iso3": c, "year": y}),
}

_FUNDING_SOURCES: dict[str, Callable[[str, int], dict]] = {
    "hdx_get_funding": lambda c, y: {"country_code": c},
    "fts_get_funding_plan": lambda c, y: {"country_code": c, "year": y},
}

#: Tools the composites replace in the agent's tool set.
REPLACED_TOOLS = frozenset({*_DISPLACEMENT_SOURCES, *_FUNDING_SOURCES, "fts_get_funding_gap"})

_KINDS = ("all", "idps", "refugees")


def _parse(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def _run(tool: BaseTool, args: dict) -> dict:
    """Invoke one source tool; a failure becomes data, with the stored fallback when there is one."""
    try:
        return {"source_tool": tool.name, "result": _parse(tool.invoke(args))}
    except Exception as exc:  # noqa: BLE001 — one source failing must not sink the others
        logger.warning("composite source %s failed: %s", tool.name, exc)
        try:
            from sightline_read.local_first import unavailable_fallback

            stored = unavailable_fallback(tool.name, args)
        except Exception:  # noqa: BLE001
            stored = None
        if stored is not None:
            return {"source_tool": tool.name, "result": _parse(stored)}
        return {"source_tool": tool.name, "error": f"{type(exc).__name__}: {exc}"[:300]}


def _country(value: str) -> str:
    return (value or "").strip().upper()


def build_composite_tools(available: dict[str, BaseTool]) -> list[BaseTool]:
    """Return the composite tools whose sources are registered in ``available``."""
    tools: list[BaseTool] = []

    displacement = {name: spec for name, spec in _DISPLACEMENT_SOURCES.items() if name in available}
    if displacement:

        def get_displacement(country_code: str, kind: str = "all", detail: bool = False, year: int = 0) -> str:
            country = _country(country_code)
            if not country:
                return json.dumps({"error": "country_code is required (ISO3, e.g. 'SDN')"})
            wanted = (kind or "all").strip().lower()
            if wanted not in _KINDS:
                wanted = "all"
            sources = [
                _run(available[name], build(country, bool(detail), int(year or 0)))
                for name, (source_kind, build) in displacement.items()
                if wanted in ("all", source_kind)
            ]
            return json.dumps(
                {"tool": "get_displacement", "country": country, "kind": wanted, "sources": sources},
                ensure_ascii=False,
                default=str,
            )

        tools.append(
            StructuredTool.from_function(
                func=get_displacement,
                name="get_displacement",
                description=(
                    "Displacement figures for one country in a single call: internally displaced people "
                    "(HDX/IOM DTM and IDMC) and refugees, asylum-seekers and returnees (HDX and UNHCR). "
                    "Answers come from Sightline's indicator store when fresh, otherwise from the live "
                    "source; each source is returned separately with its date and tier, so cite the source "
                    "you quote and say when sources disagree.\n\n"
                    "Args:\n"
                    "    country_code: ISO3 code, e.g. 'SDN'.\n"
                    "    kind: 'idps', 'refugees' or 'all' (default).\n"
                    "    detail: true adds admin-area and demographic breakdowns where available.\n"
                    "    year: 4-digit year for UNHCR figures; 0 uses the newest."
                ),
            )
        )

    funding = {name: build for name, build in _FUNDING_SOURCES.items() if name in available}
    if funding:

        def get_funding(country_code: str, year: int = 0) -> str:
            country = _country(country_code)
            if not country:
                return json.dumps({"error": "country_code is required (ISO3, e.g. 'SDN')"})
            plan_year = int(year or 0) or datetime.now(UTC).year
            sources = [_run(available[name], build(country, plan_year)) for name, build in funding.items()]
            return json.dumps(
                {"tool": "get_funding", "country": country, "year": plan_year, "sources": sources},
                ensure_ascii=False,
                default=str,
            )

        tools.append(
            StructuredTool.from_function(
                func=get_funding,
                name="get_funding",
                description=(
                    "Humanitarian funding for one country in a single call: requirements, funding received, "
                    "gap and coverage per appeal (HDX) and the response plans with their original and revised "
                    "requirements (OCHA FTS). Answers come from Sightline's indicator store when fresh, "
                    "otherwise from the live source; each source is returned separately with its date.\n\n"
                    "Args:\n"
                    "    country_code: ISO3 code, e.g. 'SDN'.\n"
                    "    year: plan year; 0 uses the current year."
                ),
            )
        )
    return tools


def consolidate(groups: list[list], labels: list[str]) -> tuple[list[list], list[str]]:
    """Swap the replaced tools in ``groups`` for the composites built from them.

    Returns new (groups, labels); empty groups are dropped and labels keep the
    "<count> <name>" form the agent uses for logging and tool group mapping.
    """
    available = {t.name: t for group in groups for t in group if getattr(t, "name", "") in REPLACED_TOOLS}
    composites = build_composite_tools(available)
    if not composites:
        return groups, labels
    new_groups: list[list] = []
    new_labels: list[str] = []
    for group, label in zip(groups, labels, strict=False):
        kept = [t for t in group if getattr(t, "name", "") not in REPLACED_TOOLS]
        if not kept:
            continue
        name = label.split(" ", 1)[1] if " " in label else label
        new_groups.append(kept)
        new_labels.append(f"{len(kept)} {name}")
    new_groups.append(composites)
    new_labels.append(f"{len(composites)} Displacement and funding")
    return new_groups, new_labels

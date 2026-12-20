"""
Composite chat tools: one tool per kind of question.

``get_displacement`` and ``get_funding`` replace seven narrower tools in the
agent's tool set (HDX refugees / IDPs / funding, UNHCR population, IDMC
displacement, FTS plan and gap). They call those tools internally, so every
source keeps its local-first path (``LOCAL_FIRST_TOOLS``), its live fallback
and its provenance. Each source's answer is returned under its own name, so
the model can cite and compare them.

``get_report``, ``get_recent_updates`` and a widened ``search_disasters``
replace eight ReliefWeb tools the same way: each dispatches to the existing
tool that matches its ``detail`` / ``kind`` / date arguments.

Only sources whose client initialised are used; ``build_composite_tools``
returns no composite at all when none of its sources is available.
"""

from __future__ import annotations

import json
import logging
import re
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

_REPORT_DETAIL = {
    "summary": "get_sitrep_summary",
    "full": "get_report_full_content",
    "pdf": "download_and_read_full_pdf",
}
_UPDATE_KINDS = {
    "headlines": "get_latest_headlines",
    "analysis": "get_latest_blog_posts",
    "summary": "get_recent_updates_summary",
}
_DISASTER_TOOLS = ("search_disasters", "search_disasters_by_date")
_URL_ID = re.compile(r"/(?:node|reports)/(\d+)")

#: Tools the composites replace in the agent's tool set.
REPLACED_TOOLS = frozenset(
    {
        *_DISPLACEMENT_SOURCES,
        *_FUNDING_SOURCES,
        "fts_get_funding_gap",
        *_REPORT_DETAIL.values(),
        "parse_reliefweb_url",
        *_UPDATE_KINDS.values(),
        *_DISASTER_TOOLS,
    }
)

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
    tools.extend(_reliefweb_composites(available))
    return tools


def _invoke(tool: BaseTool, args: dict) -> str:
    """Invoke one ReliefWeb tool and return its text; errors become a JSON error."""
    try:
        out = tool.invoke(args)
    except Exception as exc:  # noqa: BLE001 — a tool failure is data for the model
        logger.warning("composite call %s failed: %s", tool.name, exc)
        return json.dumps({"error": f"{tool.name} failed: {type(exc).__name__}: {exc}"[:300]})
    return out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)


def _report_id_from_url(url: str, available: dict[str, BaseTool]) -> int:
    match = _URL_ID.search(url or "")
    if match:
        return int(match.group(1))
    parser = available.get("parse_reliefweb_url")
    if parser is None:
        return 0
    parsed = _parse(_invoke(parser, {"url": url}))
    try:
        return int(parsed.get("id") or 0) if isinstance(parsed, dict) else 0
    except (TypeError, ValueError):
        return 0


def _reliefweb_composites(available: dict[str, BaseTool]) -> list[BaseTool]:
    tools: list[BaseTool] = []

    report_tools = {d: available[n] for d, n in _REPORT_DETAIL.items() if n in available}
    if report_tools:
        default_detail = "summary" if "summary" in report_tools else next(iter(report_tools))

        def get_report(report_id: int = 0, url: str = "", detail: str = "summary") -> str:
            level = (detail or "summary").strip().lower()
            if level not in report_tools:
                level = default_detail
            rid = int(report_id or 0)
            if not rid and url:
                if level == "summary" and "parse_reliefweb_url" in available:
                    return _invoke(available["parse_reliefweb_url"], {"url": url})
                rid = _report_id_from_url(url, available)
            if not rid:
                return json.dumps({"error": "pass a ReliefWeb report_id or a reliefweb.int report URL"})
            return _invoke(report_tools[level], {"report_id": rid})

        tools.append(
            StructuredTool.from_function(
                func=get_report,
                name="get_report",
                description=(
                    "Read one ReliefWeb report by id or URL.\n\n"
                    "Args:\n"
                    "    report_id: ReliefWeb report id from search results.\n"
                    "    url: a reliefweb.int report URL, used when no report_id is given.\n"
                    "    detail: 'summary' (default, about 700 characters with metadata), 'full' (complete "
                    "body text) or 'pdf' (text extracted from the PDF attachment, up to 5 MB). Use 'full' or "
                    "'pdf' whenever the user asks what a report says; never answer from the title alone."
                ),
            )
        )

    update_tools = {k: available[n] for k, n in _UPDATE_KINDS.items() if n in available}
    if update_tools:
        default_kind = "headlines" if "headlines" in update_tools else next(iter(update_tools))

        def get_recent_updates(kind: str = "headlines", limit: int = 15, days: int = 7) -> str:
            chosen = (kind or default_kind).strip().lower()
            if chosen not in update_tools:
                chosen = default_kind
            if chosen == "summary":
                args = {"days": max(1, min(int(days or 7), 365))}
            elif chosen == "analysis":
                args = {"limit": max(1, min(int(limit or 10), 30))}
            else:
                args = {"limit": max(1, min(int(limit or 15), 50))}
            return _invoke(update_tools[chosen], args)

        tools.append(
            StructuredTool.from_function(
                func=get_recent_updates,
                name="get_recent_updates",
                description=(
                    "Latest humanitarian updates from ReliefWeb across all crises.\n\n"
                    "Args:\n"
                    "    kind: 'headlines' (default, newest reports), 'analysis' (recent analysis and blog "
                    "posts) or 'summary' (disasters and headlines aggregated over the last `days`).\n"
                    "    limit: items to return (headlines up to 50, analysis up to 30).\n"
                    "    days: look-back window for 'summary' (1-365, default 7)."
                ),
            )
        )

    disaster_tools = {n: available[n] for n in _DISASTER_TOOLS if n in available}
    if disaster_tools:

        def search_disasters(
            country: str = "",
            status: str = "current",
            limit: int = 20,
            start_date: str = "",
            end_date: str = "",
        ) -> str:
            if start_date and "search_disasters_by_date" in disaster_tools:
                args: dict = {"start_date": start_date, "limit": limit}
                if country:
                    args["country"] = country
                if end_date:
                    args["end_date"] = end_date
                return _invoke(disaster_tools["search_disasters_by_date"], args)
            if "search_disasters" not in disaster_tools:
                return json.dumps({"error": "start_date (YYYY-MM-DD) is required"})
            args = {"status": status or "current", "limit": limit}
            if country:
                args["country"] = country
            return _invoke(disaster_tools["search_disasters"], args)

        tools.append(
            StructuredTool.from_function(
                func=search_disasters,
                name="search_disasters",
                description=(
                    "Search ReliefWeb disasters and emergencies, by status or by date range.\n\n"
                    "Args:\n"
                    "    country: optional country name, e.g. 'Syria'.\n"
                    "    status: 'current' (default), 'past' or 'all'; ignored when start_date is set.\n"
                    "    limit: number of disasters (max 50).\n"
                    "    start_date: YYYY-MM-DD; when set, returns disasters that started in the range.\n"
                    "    end_date: YYYY-MM-DD, defaults to today."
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
    data = [t for t in composites if t.name in ("get_displacement", "get_funding")]
    reports = [t for t in composites if t.name not in ("get_displacement", "get_funding")]
    if reports:
        # The ReliefWeb composites stay in the ReliefWeb group for tool labels.
        for i, label in enumerate(new_labels):
            if label.split(" ", 1)[-1] == "ReliefWeb":
                new_groups[i] = new_groups[i] + reports
                new_labels[i] = f"{len(new_groups[i])} ReliefWeb"
                break
        else:
            new_groups.append(reports)
            new_labels.append(f"{len(reports)} ReliefWeb")
    if data:
        new_groups.append(data)
        new_labels.append(f"{len(data)} Displacement and funding")
    return new_groups, new_labels

"""get_displacement / get_funding: one call that fans out to the per-source tools."""

from __future__ import annotations

import json

from langchain_core.tools import StructuredTool

from reliefweb_api import composite_tools as ct


def _stub(name: str, calls: list, payload=None, exc: Exception | None = None):
    def fn(**kwargs):
        calls.append((name, kwargs))
        if exc is not None:
            raise exc
        return json.dumps(payload if payload is not None else {"source": name})

    return StructuredTool.from_function(func=fn, name=name, description=name, infer_schema=False)


def _available(calls, **overrides):
    names = [
        "hdx_get_idps",
        "idmc_displacement",
        "hdx_get_refugees",
        "unhcr_population",
        "hdx_get_funding",
        "fts_get_funding_plan",
        "fts_get_funding_gap",
    ]
    return {n: overrides.get(n) or _stub(n, calls) for n in names}


def _tools(available):
    return {t.name: t for t in ct.build_composite_tools(available)}


def test_displacement_all_calls_every_source_with_its_own_args():
    calls: list = []
    tools = _tools(_available(calls))
    out = json.loads(tools["get_displacement"].invoke({"country_code": "sdn", "detail": True, "year": 2025}))
    assert out["country"] == "SDN" and out["kind"] == "all"
    assert [s["source_tool"] for s in out["sources"]] == [
        "hdx_get_idps",
        "idmc_displacement",
        "hdx_get_refugees",
        "unhcr_population",
    ]
    assert out["sources"][0]["result"] == {"source": "hdx_get_idps"}
    assert dict(calls) == {
        "hdx_get_idps": {"country_code": "SDN", "detail": True},
        "idmc_displacement": {"iso3": "SDN"},
        "hdx_get_refugees": {"country_code": "SDN", "detail": True},
        "unhcr_population": {"iso3": "SDN", "year": 2025},
    }


def test_displacement_kind_filters_sources():
    calls: list = []
    tools = _tools(_available(calls))
    out = json.loads(tools["get_displacement"].invoke({"country_code": "UKR", "kind": "idps"}))
    assert [s["source_tool"] for s in out["sources"]] == ["hdx_get_idps", "idmc_displacement"]
    out = json.loads(tools["get_displacement"].invoke({"country_code": "UKR", "kind": "bogus"}))
    assert out["kind"] == "all" and len(out["sources"]) == 4


def test_failing_source_is_reported_and_others_still_answer(monkeypatch):
    calls: list = []
    boom = _stub("idmc_displacement", calls, exc=RuntimeError("upstream down"))
    monkeypatch.setattr("sightline_read.local_first.unavailable_fallback", lambda name, args: None)
    tools = _tools(_available(calls, idmc_displacement=boom))
    out = json.loads(tools["get_displacement"].invoke({"country_code": "SDN", "kind": "idps"}))
    by_name = {s["source_tool"]: s for s in out["sources"]}
    assert "upstream down" in by_name["idmc_displacement"]["error"]
    assert by_name["hdx_get_idps"]["result"] == {"source": "hdx_get_idps"}


def test_failing_source_uses_stored_fallback(monkeypatch):
    calls: list = []
    boom = _stub("idmc_displacement", calls, exc=RuntimeError("upstream down"))
    monkeypatch.setattr(
        "sightline_read.local_first.unavailable_fallback",
        lambda name, args: json.dumps({"served_from": "local_stale", "tool": name}),
    )
    tools = _tools(_available(calls, idmc_displacement=boom))
    out = json.loads(tools["get_displacement"].invoke({"country_code": "SDN", "kind": "idps"}))
    assert out["sources"][1]["result"] == {"served_from": "local_stale", "tool": "idmc_displacement"}


def test_funding_defaults_to_current_year_and_skips_gap_tool():
    calls: list = []
    tools = _tools(_available(calls))
    out = json.loads(tools["get_funding"].invoke({"country_code": "AFG"}))
    assert [s["source_tool"] for s in out["sources"]] == ["hdx_get_funding", "fts_get_funding_plan"]
    assert dict(calls)["fts_get_funding_plan"]["year"] == out["year"] >= 2026


def test_missing_country_is_an_error_not_a_crash():
    tools = _tools(_available([]))
    assert "country_code is required" in tools["get_funding"].invoke({"country_code": " "})


def test_only_available_sources_are_used_and_none_means_no_tool():
    calls: list = []
    tools = _tools({"unhcr_population": _stub("unhcr_population", calls)})
    assert set(tools) == {"get_displacement"}
    out = json.loads(tools["get_displacement"].invoke({"country_code": "SYR"}))
    assert [s["source_tool"] for s in out["sources"]] == ["unhcr_population"]
    assert ct.build_composite_tools({}) == []


def test_consolidate_swaps_replaced_tools_and_keeps_labels():
    calls: list = []
    avail = _available(calls)
    other = _stub("hdx_get_ipc_phases", calls)
    groups = [
        [avail["hdx_get_idps"], avail["hdx_get_refugees"], avail["hdx_get_funding"], other],
        [avail["fts_get_funding_plan"], avail["fts_get_funding_gap"]],
        [avail["idmc_displacement"]],
    ]
    labels = ["4 HDX", "2 FTS", "1 IDMC"]
    new_groups, new_labels = ct.consolidate(groups, labels)
    assert new_labels == ["1 HDX", "2 Displacement and funding"]
    assert [t.name for t in new_groups[0]] == ["hdx_get_ipc_phases"]
    assert {t.name for t in new_groups[1]} == {"get_displacement", "get_funding"}


def test_agent_registers_composites_instead_of_per_source_tools():
    from agent.relief_agent import all_tools

    names = {t.name for t in all_tools}
    assert not names & ct.REPLACED_TOOLS
    assert {"get_displacement", "get_funding"} <= names

"""
Tool-definition quality: what assistants and MCP directories (Glama TDQS, the
Claude/ChatGPT directories) read before they ever call a tool.
"""

import asyncio

import pytest

from mcp_server.tools._params import describe_params, parse_args_section


@pytest.fixture(scope="module")
def tools():
    from mcp_server.app import create_app

    return asyncio.run(create_app().list_tools())


def test_every_tool_parameter_has_a_description(tools):
    missing = [
        f"{tool.name}.{name}"
        for tool in tools
        for name, spec in tool.inputSchema.get("properties", {}).items()
        if not spec.get("description")
    ]
    assert not missing, missing


def test_every_tool_is_read_only_and_described(tools):
    for tool in tools:
        assert tool.annotations and tool.annotations.readOnlyHint, tool.name
        assert tool.annotations.destructiveHint is False, tool.name
        assert len(tool.description or "") >= 120, tool.name


def test_schema_types_defaults_and_required_are_unchanged(tools):
    schema = next(t for t in tools if t.name == "search_evidence").inputSchema
    assert schema["required"] == ["query"]
    assert schema["properties"]["limit"]["type"] == "integer"
    assert schema["properties"]["limit"]["default"] == 5
    assert schema["properties"]["countries"]["default"] == ""


def test_overlapping_tools_point_to_each_other(tools):
    """Glama flagged these pairs as ambiguous; each description names the other."""
    by_name = {t.name: t.description for t in tools}
    assert "browse_corpus" in by_name["list_reports"]
    assert "list_reports" in by_name["browse_corpus"]
    assert "check_sitrep_citations" in by_name["score_sitrep_draft"]
    assert "score_sitrep_draft" in by_name["check_sitrep_citations"]
    assert "get_report_passages" in by_name["get_report"]
    assert "get_report_passages" in by_name["search_evidence"]
    assert "search_evidence" in by_name["get_report_passages"]


def test_parse_args_section_handles_shared_and_wrapped_lines():
    doc = """Args:
    query: keywords or a question,
        wrapped onto a second line.
    date_from / date_to: optional YYYY-MM-DD bounds.
    """
    parsed = parse_args_section(doc)
    assert parsed["query"] == "keywords or a question, wrapped onto a second line."
    assert parsed["date_from"] == parsed["date_to"] == "optional YYYY-MM-DD bounds."
    assert parse_args_section(None) == {}


def test_describe_params_leaves_undocumented_functions_alone():
    def no_doc(x: int) -> int:
        return x

    assert describe_params(no_doc) is no_doc
    assert not hasattr(no_doc, "__signature__")


def test_verify_claims_schema_requires_claims_json(tools):
    schema = next(t for t in tools if t.name == "verify_claims").inputSchema
    assert schema["required"] == ["claims_json"]
    assert schema["properties"]["claims_json"]["type"] == "string"


def test_verify_claims_overlap_points_to_each_other(tools):
    """verify_claims sits next to the citation checks and the search tools it depends on."""
    by_name = {t.name: t.description for t in tools}
    assert "verify_claims" in by_name["score_sitrep_draft"]
    assert "verify_claims" in by_name["check_sitrep_citations"]
    assert "check_sitrep_citations" in by_name["verify_claims"]
    assert "get_report_passages" in by_name["verify_claims"]

"""OpenAI app review: every MCP tool must carry explicit read-only annotations."""

import asyncio

import pytest

from mcp_server.app import create_app
from mcp_server.settings import Settings


@pytest.fixture()
def app(monkeypatch):
    monkeypatch.setenv("MCP_DEV_TOKEN", "test-dev-token-for-annotations")
    return create_app(Settings(dev_mode=True))


def test_all_tools_are_annotated_read_only(app):
    tools = asyncio.run(app.list_tools())
    assert len(tools) == 17, [t.name for t in tools]
    for tool in tools:
        ann = tool.annotations
        assert ann is not None, f"{tool.name} has no annotations"
        assert ann.readOnlyHint is True, tool.name
        assert ann.destructiveHint is False, tool.name
        # get_country_brief reaches live external services (HDX/World Bank/GDACS);
        # every other tool is closed-world.
        expected_open_world = tool.name == "get_country_brief"
        assert ann.openWorldHint is expected_open_world, (tool.name, ann.openWorldHint)

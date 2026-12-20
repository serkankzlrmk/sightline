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
    assert len(tools) == 21, [t.name for t in tools]
    for tool in tools:
        ann = tool.annotations
        assert ann is not None, f"{tool.name} has no annotations"
        assert ann.readOnlyHint is True, tool.name
        assert ann.destructiveHint is False, tool.name
        # Every tool answers from Sightline's own stores: closed-world.
        assert ann.openWorldHint is False, (tool.name, ann.openWorldHint)

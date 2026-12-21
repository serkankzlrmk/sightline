"""sightline_read — deterministic read layer shared by the MCP server and tools."""

from sightline_read import briefs, corpus, indicators, reports, response, verify  # noqa: F401
from sightline_read.corpus import (  # noqa: F401
    SearchFilters,
    ensure_fts,
    index_status,
    rebuild,
    search,
)
from sightline_read.response import (  # noqa: F401
    UNTRUSTED_NOTE,
    as_text,
    citation,
    decode_cursor,
    encode_cursor,
    envelope,
    snippet,
)

__all__ = [
    "SearchFilters",
    "UNTRUSTED_NOTE",
    "as_text",
    "briefs",
    "citation",
    "corpus",
    "decode_cursor",
    "encode_cursor",
    "ensure_fts",
    "envelope",
    "index_status",
    "indicators",
    "rebuild",
    "reports",
    "response",
    "search",
    "snippet",
    "verify",
]

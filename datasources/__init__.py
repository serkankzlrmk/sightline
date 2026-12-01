"""Sightline data-source platform (declarative registry)."""

from datasources.registry import (  # noqa: F401
    SOURCES,
    SourceSpec,
    all_sources,
    corpus_stats,
    get_source,
    health_report,
    is_configured,
    mcp_status,
    status,
)

__all__ = [
    "SOURCES",
    "SourceSpec",
    "all_sources",
    "corpus_stats",
    "get_source",
    "health_report",
    "is_configured",
    "mcp_status",
    "status",
]

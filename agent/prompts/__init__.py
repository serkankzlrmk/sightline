"""Prompt loader and versioning helpers for the Sightline agent."""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

PROMPTS_DIR = Path(__file__).parent
SYSTEM_BASE_PATH = PROMPTS_DIR / "system_base.md"


@lru_cache(maxsize=1)
def load_system_base() -> str:
    """Load the static base system prompt template from ``system_base.md``."""
    return SYSTEM_BASE_PATH.read_text(encoding="utf-8")


def get_prompt_version() -> str:
    """Return an 8-character lowercase hex SHA-256 fingerprint of ``system_base.md``."""
    return hashlib.sha256(load_system_base().encode("utf-8")).hexdigest()[:8]


__all__ = ["PROMPTS_DIR", "SYSTEM_BASE_PATH", "get_prompt_version", "load_system_base"]

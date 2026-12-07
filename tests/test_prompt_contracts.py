"""Contract tests for the externalized Sightline system prompt and prompt hygiene."""

from __future__ import annotations

import hashlib
import re
from datetime import date
from pathlib import Path

from agent.prompts import SYSTEM_BASE_PATH, get_prompt_version, load_system_base
from agent.relief_agent import _build_system_prompt


def test_prompt_version_is_8_char_hex_sha256():
    assert SYSTEM_BASE_PATH.is_file()
    version = get_prompt_version()
    assert re.fullmatch(r"[0-9a-f]{8}", version), f"Unexpected prompt version format: {version!r}"
    expected = hashlib.sha256(load_system_base().encode("utf-8")).hexdigest()[:8]
    assert version == expected


def test_system_prompt_sql_query_contract():
    prompt = _build_system_prompt()
    assert "sql_query(query, database)" not in prompt
    assert '"chats"' not in prompt
    assert "'chats'" not in prompt
    assert "sql_query(query)" in prompt
    # The tool is scoped to curated views; the prompt must not teach raw tables.
    assert "v_report_countries" in prompt
    assert "FROM reports" not in prompt


def test_system_prompt_renders_dynamic_sections_without_unfilled_placeholders():
    today = date.today()
    prompt = _build_system_prompt(
        use_sequential=True,
        mode="me_reviewer",
        memory_context="Prior discussion on Sudan displacement trends.",
        guest=False,
    )
    assert f"Today is {today.isoformat()}" in prompt
    assert f'date_from="{today.year}-01-01"' in prompt
    assert f'date_from="{today.year - 1}-01-01"' in prompt
    assert "## DEEP THINK MODE (ACTIVE)" in prompt
    assert "## AGENT MODE: M&E REVIEWER" in prompt
    assert "## MEMORY (FROM EARLIER CONVERSATIONS)" in prompt
    assert "Prior discussion on Sudan displacement trends." in prompt
    assert "Achievable değil" not in prompt
    assert not re.search(r"\{\{[a-z_]+\}\}", prompt), "Unfilled template placeholder remained in rendered prompt"


def test_system_prompt_guest_mode_contract():
    prompt = _build_system_prompt(guest=True)
    assert "## GUEST PREVIEW (ACTIVE — NO ACCOUNT)" in prompt
    assert not re.search(r"\{\{[a-z_]+\}\}", prompt)


def test_dockerignore_keeps_externalized_prompts():
    dockerignore = (Path(__file__).resolve().parent.parent / ".dockerignore").read_text(encoding="utf-8")
    assert "!agent/prompts/*.md" in dockerignore.splitlines()

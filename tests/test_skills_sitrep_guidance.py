"""The SITREP guidance (format guide, draft prompt, skill, client docs) teaches the
"Context from outside Sightline" section that score_sitrep_draft now requires, in the
same words the gate checks."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

from mcp_server import prompts, resources
from sightline_read.external_context import (
    ITEM_FORMAT,
    SECTION_NOTICE,
    SECTION_TITLE,
    STATUS_LINE,
    STATUSES,
    build_slot,
)
from sightline_read.external_draft import check_draft

ROOT = Path(__file__).resolve().parent.parent
TODAY = dt.date(2026, 12, 20)


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _skill() -> str:
    return _read("skills/sitrep-evidence-synthesis/SKILL.md")


def test_gate_constants_have_the_agreed_wording():
    assert STATUS_LINE == "Search status: not_searched"
    assert ITEM_FORMAT == "- Claim [n]. | Publisher: NAME | Published: YYYY-MM-DD | URL: https://..."


def test_build_slot_carries_status_line_and_item_format():
    slot = build_slot([])
    assert slot["status_line"] == STATUS_LINE
    assert slot["item_format"] == ITEM_FORMAT


def test_format_guide_teaches_the_section_between_operational_signals_and_sources():
    guide = resources.SITREP_FORMAT_GUIDE
    assert guide.index("**Operational signals**") < guide.index(SECTION_TITLE) < guide.index("**Sources**")
    assert SECTION_NOTICE in guide
    assert STATUS_LINE in guide
    assert ITEM_FORMAT in guide
    assert all(status in guide for status in STATUSES)
    assert "translation" in guide.lower()


def test_title_and_notice_appear_verbatim_in_guide_prompt_and_skill():
    for label, text in (
        ("format guide", resources.SITREP_FORMAT_GUIDE),
        ("draft prompt", prompts._SITREP_PROMPT),
        ("skill", _skill()),
    ):
        assert SECTION_TITLE in text, label
        assert SECTION_NOTICE in text, label


def test_draft_prompt_still_formats_and_runs_the_gate_last():
    text = prompts._SITREP_PROMPT.format(country="SDN", period="November 2026", country_iso3="SDN")
    assert "SDN" in text and "November 2026" in text
    assert "score_sitrep_draft" in text
    assert text.index("score_sitrep_draft") > text.index("verify_claims")


def test_skill_requires_the_gate_and_orders_the_section_before_sources():
    skill = _skill()
    assert "  - score_sitrep_draft" in skill
    tool_sequence = skill[skill.index("## 1. Mandatory Tool Sequence") : skill.index("## 2.")]
    assert "score_sitrep_draft" in tool_sequence
    structure = skill[skill.index("## 3. Required Output Structure") : skill.index("## 4.")]
    assert structure.index(SECTION_TITLE) < structure.index("**Sources**")


def test_skill_outside_context_guidance():
    skill = _skill()
    guidance = skill[skill.index("## 4.") :]
    for phrase in (
        "coverage_gaps",
        "Open the page",
        "primary sources over news reports",
        "never in Key Figures",
        "show both",
        "conflict parties",
        STATUS_LINE,
    ):
        assert phrase in guidance, phrase


def test_evidence_coverage_is_explained_to_the_writing_model():
    for label, text in (("draft prompt", prompts._SITREP_PROMPT), ("skill", _skill())):
        assert "evidence_coverage" in text, label
        assert "not severity" in text, label
        assert "evidence is limited" in " ".join(text.split()), label


def test_bundle_doc_names_every_evidence_coverage_column():
    from sightline_read.evidence_coverage import evidence_coverage

    doc = _read("docs/MCP_SITREP_BUNDLE.md")
    row = evidence_coverage(None, countries=[], country_name="", figure_dates=None, now=TODAY)[0]
    for column in row.keys() - {"topic"}:
        assert f"`{column}`" in doc, column


def test_figure_check_is_explained_to_the_writing_model():
    for label, text in (("draft prompt", prompts._SITREP_PROMPT), ("skill", _skill())):
        flat = " ".join(text.replace("`", "").split())
        assert "figure_check" in flat, label
        assert "not_checked means unknown, not wrong" in flat, label


def test_bundle_doc_names_every_figure_check_column():
    from sightline_read import figure_check

    doc = _read("docs/MCP_SITREP_BUNDLE.md")
    for column in figure_check._empty_counts():
        assert f"| `{column}` |" in doc, column
    assert f"{figure_check.MAX_CHECKS} checks per draft" in doc


def test_client_docs_teach_the_gate_in_short_form():
    gemini = _read("GEMINI.md")
    bundle_doc = _read("docs/MCP_SITREP_BUNDLE.md")
    clients = _read("docs/MCP_CLIENTS.md")
    for label, text in (("GEMINI.md", gemini), ("bundle doc", bundle_doc), ("clients doc", clients)):
        assert "score_sitrep_draft" in text, label
        assert SECTION_TITLE in text, label
    assert STATUS_LINE in bundle_doc
    assert "numeric score" in bundle_doc
    assert "not because of draft quality" in bundle_doc


def test_removal_rule_is_limited_to_sightline_figures():
    texts = {
        "draft prompt": prompts._SITREP_PROMPT,
        "skill": _skill(),
        "GEMINI.md": _read("GEMINI.md"),
        "verify overall": _read("sightline_read/verify.py"),
        "app instructions": _read("mcp_server/app.py"),
        "bundle instructions": _read("mcp_server/tools/index.py"),
    }
    for label, text in texts.items():
        assert "cited to Sightline" in text, label
        assert "outside Sightline" in text, label


def test_sample_draft_built_from_the_guide_constants_passes_the_gate():
    item = (
        ITEM_FORMAT.replace("Claim [n].", "Cholera cases rose 40% [1].")
        .replace("Publisher: NAME", "Publisher: OCHA")
        .replace("Published: YYYY-MM-DD", "Published: 2026-12-01")
        .replace("https://...", "https://www.unocha.org/cholera-update")
    )
    draft = (
        "## Situation\n\nDisplacement reached 8.9 million people [1].\n\n"
        f"## {SECTION_TITLE}\n\n{SECTION_NOTICE}\n\n"
        f"{STATUS_LINE.replace('not_searched', 'searched')}\n\n{item}\n"
    )
    result = check_draft(draft, sources=None, is_outside=lambda url: None, today=TODAY)
    assert result["passed"] is True, result["failures"]
    assert result["status"] == "searched"
    assert result["items"] == 1


def test_sample_not_searched_section_from_the_constants_passes_the_gate():
    draft = f"## {SECTION_TITLE}\n\n{SECTION_NOTICE}\n\n{STATUS_LINE}\n"
    result = check_draft(draft, sources=None, is_outside=lambda url: None, today=TODAY)
    assert result["passed"] is True, result["failures"]
    assert result["status"] == "not_searched"


ALWAYS = "always required, even when nothing was searched"
OPTIONAL_WORDING = ("only for information you took from outside", "Outside context (optional)")
ITEM_NUMBERING = "item n of the list is [n]"
FILLS = (
    ("Claim [n].", "Cholera cases rose 40% [1]."),
    ("[n]", "[1]"),
    ("NAME", "OCHA"),
    ("YYYY-MM-DD", "2026-12-01"),
    ("https://...", "https://www.unocha.org/cholera-update"),
)


def _guidance_texts() -> dict[str, str]:
    return {
        "format guide": resources.SITREP_FORMAT_GUIDE,
        "draft prompt": prompts._SITREP_PROMPT,
        "skill": _skill(),
        "GEMINI.md": _read("GEMINI.md"),
        "bundle doc": _read("docs/MCP_SITREP_BUNDLE.md"),
        "clients doc": _read("docs/MCP_CLIENTS.md"),
        "bundle instructions": _read("mcp_server/tools/index.py"),
    }


def _code_blocks(text: str) -> list[str]:
    return re.findall(r"```[^\n]*\n(.*?)```", text, re.S)


def _fill(block: str) -> str:
    for placeholder, value in FILLS:
        block = block.replace(placeholder, value)
    return block


def test_format_guide_samples_pass_the_gate_once_filled():
    blocks = _code_blocks(resources.SITREP_FORMAT_GUIDE)
    assert len(blocks) == 2
    not_searched, searched = blocks
    assert STATUS_LINE in not_searched
    assert "|" not in not_searched
    assert "Search status: searched" in searched
    assert searched.count("| Publisher:") == 1
    for block, status, items in ((not_searched, "not_searched", 0), (searched, "searched", 1)):
        result = check_draft(_fill(block), sources=None, is_outside=lambda url: None, today=TODAY)
        assert result["passed"] is True, result["failures"]
        assert result["status"] == status
        assert result["items"] == items


def test_section_is_always_required_in_every_guidance_text():
    for label, text in _guidance_texts().items():
        assert ALWAYS in text, label


def test_optional_wording_is_gone_from_every_guidance_text():
    for label, text in _guidance_texts().items():
        for phrase in OPTIONAL_WORDING:
            assert phrase not in text, (label, phrase)


def test_source_numbering_is_stated_where_the_model_reads_it():
    for label, text in _guidance_texts().items():
        if label in ("format guide", "clients doc"):
            continue
        assert ITEM_NUMBERING in text, label


def test_bundle_doc_pass_rate_wording_and_wrapped_paragraph():
    lines = _read("docs/MCP_SITREP_BUNDLE.md").splitlines()
    assert any("may fall" in line for line in lines)
    start = next(i for i, line in enumerate(lines) if line.startswith("The gate also checks the section"))
    paragraph = []
    for line in lines[start:]:
        if not line.strip():
            break
        paragraph.append(line)
    assert len(paragraph) > 1
    assert all(len(line) <= 100 for line in paragraph)


OUTSIDE_PHRASE = "not checked, neither supported nor false"
INDICATOR_PHRASE = "that alone is not a reason to remove its figure"


def _outside_guidance_texts() -> dict[str, str]:
    texts = {label: text for label, text in _guidance_texts().items() if label != "format guide"}
    texts["app instructions"] = _read("mcp_server/app.py")
    return texts


def _flat(text: str) -> str:
    return " ".join(text.replace("`", "").split())


def test_outside_guidance_names_outside_corpus_and_the_section_tool():
    for label, text in _outside_guidance_texts().items():
        flat = _flat(text)
        assert "outside_corpus" in flat, label
        assert OUTSIDE_PHRASE in flat, label
        assert "add_external_context" in flat, label


def test_no_guidance_text_expects_citation_not_found_for_outside_urls():
    for label, text in _outside_guidance_texts().items():
        assert re.search(r"citation_not_found[^.;]*\bexpected\b", _flat(text)) is None, label


def test_indicator_source_citation_not_found_is_explained_to_the_writer():
    for label, text in (
        ("draft prompt", prompts._SITREP_PROMPT),
        ("skill", _skill()),
        ("bundle doc", _read("docs/MCP_SITREP_BUNDLE.md")),
        ("clients doc", _read("docs/MCP_CLIENTS.md")),
    ):
        flat = _flat(text)
        assert "citation_not_found" in flat, label
        assert "indicator Sightline stores" in flat, label
        assert INDICATOR_PHRASE in flat, label

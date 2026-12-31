"""Reference lists and contents pages come after other matches in a corpus search."""

from __future__ import annotations

import pytest

from sightline_read import corpus
from tests.test_corpus_primary_per_report import _build

BIBLIOGRAPHY = (
    "IPC, Alert: Famine-Affected Areas in Sudan, 11 July 2025, "
    "https://www.example.org/fileadmin/user_upload/docs/Alert_Sudan_July2025.pdf, accessed 10 September 2026\n"
    "IPC, Special Brief Sudan {idx}, November 2025, available at: https://www.example.org/attachments/e81ab22e-ed3a, "
    "accessed 10 September 2026"
)
EVIDENCE = "Severe food insecurity (IPC Phase 3) remained high in Sudan, note {idx}, and the harvest had just begun."
OTHER = "Malaria weekly bulletin {idx}."
PROSE = (
    "Severe food insecurity remained high, affecting nearly 19.5 million people, although the harvest had only just "
    "taken place. The number of highly food insecure people had decreased by 3.4 million due to improved conditions "
    "in three states, whereas active conflict and restricted access made food insecurity worse in the west. "
    "Prices of food have risen sharply, and female-headed households were three times more at risk of extreme hunger "
    "than male-headed households. "
)
LONG_URL = "https://www.example.org/publications/report/sudan/sudan-humanitarian-update-12-december-2026"
CONTENTS = "1. Overview ........ 4\n2. Needs by sector ........ 9\n3. Response ........ 17\n4. Funding ........ 23"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (BIBLIOGRAPHY, True),
        (CONTENTS, True),
        (CONTENTS.replace("........", ". . . . . ."), True),
        ("https://www.example.org/news/one-long-address/ https://www.example.org/news/two/", True),
        (f"{PROSE}14 {LONG_URL} 15 {LONG_URL}", False),
        (f"14 {LONG_URL} 15 {LONG_URL} {PROSE}", False),
        (f"{PROSE}14 https://a.org/x accessed 3 May 2026. 15 https://b.org/y accessed 4 May 2026.", False),
        (f"Cholera cases ........ 1,200\nDeaths ........ 40\nStates ........ 12\nCamps ........ 7\n{PROSE}", False),
        ("Officials said .... the road was closed .... until further notice.", False),
        ("Read more at https://www.example.org/news/one-long-address/", False),
        ("Cholera spread to ten states.", False),
        ("", False),
    ],
)
def test_is_reference_text(text, expected):
    assert corpus.is_reference_text(text) is expected


def _search(tmp_path, monkeypatch, rows, **filters):
    path = tmp_path / f"reliefweb-{len(list(tmp_path.iterdir()))}.db"
    _build(path, with_fts=True, rows=[*rows, *[(rid, f"Other {rid}", ["Kenya"], 1, OTHER) for rid in range(50, 60)]])
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    corpus.configure(str(path))
    try:
        return corpus.search(
            "IPC Sudan", filters=corpus.SearchFilters(countries=["Sudan"], **filters), limit=4, offset=0
        )
    finally:
        corpus.configure("")


def _kinds(result) -> list[str]:
    return ["list" if "example.org" in item["snippet"] else "evidence" for item in result["items"]]


def test_evidence_replaces_reference_lists(tmp_path, monkeypatch):
    rows = [(1, "Long report", ["Sudan"], 6, BIBLIOGRAPHY), (2, "Food brief", ["Sudan"], 4, EVIDENCE)]
    assert "list" in _kinds(_search(tmp_path, monkeypatch, rows)), "the plain order shows the problem"
    assert _kinds(_search(tmp_path, monkeypatch, rows, defer_references=True)) == ["evidence"] * 4


def test_reference_lists_fill_places_that_stay_empty(tmp_path, monkeypatch):
    rows = [(1, "Long report", ["Sudan"], 6, BIBLIOGRAPHY), (2, "Food brief", ["Sudan"], 1, EVIDENCE)]
    result = _search(tmp_path, monkeypatch, rows, defer_references=True, soft_per_report=2)
    assert _kinds(result) == ["evidence", "list", "list", "list"]
    assert len({item["chunk_id"] for item in result["items"]}) == 4


def test_a_strict_match_is_not_lost_to_partial_matches(tmp_path, monkeypatch):
    rows = [(1, "Long report", ["Sudan"], 1, BIBLIOGRAPHY)]
    rows += [(rid, f"Note {rid}", ["Sudan"], 1, "Sudan weather bulletin {idx}: dry and hot.") for rid in range(2, 9)]
    result = _search(tmp_path, monkeypatch, rows, defer_references=True, soft_per_report=2)
    assert [item["match"] for item in result["items"]] == ["all_terms", "any_term", "any_term", "any_term"]
    assert result["items"][0]["report_id"] == 1

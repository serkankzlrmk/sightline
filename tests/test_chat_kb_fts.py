"""Chat knowledge-base search on the FTS5 corpus index (CHAT_KB_BACKEND)."""

from __future__ import annotations

import json
import sqlite3

import pytest

from reliefweb_api import reliefweb
from sightline_read import corpus
from tests.test_corpus_country_exact import _build_db


@pytest.fixture
def kb_db(tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    _build_db(path, with_fts=True)
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    monkeypatch.delenv("CHAT_KB_BACKEND", raising=False)
    corpus.configure(str(path))
    yield path
    corpus.configure("")


def _call(**kwargs):
    return json.loads(reliefweb.search_knowledge_base.invoke(kwargs))


def test_default_backend_is_fts(monkeypatch):
    monkeypatch.delenv("CHAT_KB_BACKEND", raising=False)
    assert reliefweb.kb_backend() == "fts"
    monkeypatch.setenv("CHAT_KB_BACKEND", "chroma")
    assert reliefweb.kb_backend() == "chroma"
    monkeypatch.setenv("CHAT_KB_BACKEND", "bogus")
    assert reliefweb.kb_backend() == "fts"


def test_fts_search_returns_cited_passages(kb_db, monkeypatch):
    monkeypatch.setattr(reliefweb, "_kb_visual_hits", lambda *a, **k: [])
    out = _call(query="cholera", country="Sudan", n_results=10)
    data = out.get("data", out)
    assert data["backend"] == "fts"
    ids = {r["report_id"] for r in data["text_results"]}
    assert ids == {1, 3, 5}
    first = data["text_results"][0]
    assert first["url"].startswith("https://rw.test/")
    assert first["chunk_preview"]
    assert data["total_chunks_in_db"] == 5


def test_results_mark_reports_mainly_about_another_place(kb_db, monkeypatch):
    monkeypatch.setattr(reliefweb, "_kb_visual_hits", lambda *a, **k: [])
    out = _call(query="cholera", country="Sudan", n_results=10)
    data = out.get("data", out)
    for result in data["text_results"]:
        first = result["countries"][0]
        assert result.get("primary_country") == (None if first == "Sudan" else first)
    assert any("primary_country" in r for r in data["text_results"])


def test_search_asks_for_a_spread_over_reports(kb_db, monkeypatch):
    monkeypatch.setattr(reliefweb, "_kb_visual_hits", lambda *a, **k: [])
    seen = []
    real = corpus.search
    monkeypatch.setattr(corpus, "search", lambda q, **kw: seen.append(kw["filters"]) or real(q, **kw))
    _call(query="cholera", country="Sudan", n_results=10)
    _call(query="cholera", country="Sudan")
    assert [f.soft_per_report for f in seen] == [3, 2]
    assert all(f.boost_primary for f in seen)


def test_source_filter(kb_db, monkeypatch):
    monkeypatch.setattr(reliefweb, "_kb_visual_hits", lambda *a, **k: [])
    out = _call(query="cholera", source_org="WHO")
    data = out.get("data", out)
    assert {r["report_id"] for r in data["text_results"]} == {3}


def test_empty_corpus_says_so(tmp_path, monkeypatch):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    corpus.configure(str(path))
    try:
        out = _call(query="cholera")
    finally:
        corpus.configure("")
    data = out.get("data", out)
    assert data["text_results"] == []
    assert "search_sitreps" in data["message"]


def test_visual_hits_are_optional(kb_db, monkeypatch):
    import reliefweb_api.vector_store as vector_store

    class Broken:
        def __init__(self, *a, **k):
            raise RuntimeError("chroma missing")

    monkeypatch.setattr(vector_store, "VectorStore", Broken)
    out = _call(query="cholera")
    data = out.get("data", out)
    assert data["visual_results"] == []
    assert data["text_results"]


def test_index_status_is_cached_between_searches(kb_db, monkeypatch):
    corpus.reset_index_status_cache()
    calls = {"n": 0}
    real = corpus.index_status

    def counting(conn):
        calls["n"] += 1
        return real(conn)

    monkeypatch.setattr(corpus, "index_status", counting)
    corpus.search("cholera")
    corpus.search("yemen")
    assert calls["n"] == 1
    monkeypatch.setenv("CORPUS_INDEX_STATUS_TTL_S", "0")
    corpus.search("cholera")
    assert calls["n"] == 2


def test_fts_text_results_carry_page_range_keys(kb_db, monkeypatch):
    monkeypatch.setattr(reliefweb, "_kb_visual_hits", lambda *a, **k: [])
    out = _call(query="cholera", country="Sudan", n_results=10)
    data = out.get("data", out)
    results = data.get("text_results") or []
    assert results
    for result in results:
        assert "page_start" in result and "page_end" in result
        assert result["page_start"] is None and result["page_end"] is None

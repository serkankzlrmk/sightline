"""
sitrep_eval — deterministic quality scoring for generated SITREP artifacts.

Roadmap Phase 4 ("SITREP uzmanlaşması + eval harness"). The point is a
**regression gate**: when prompts, retrieval or data change, the score tells us
whether report quality moved, without an LLM judge (cheap, reproducible, runs in
CI).

Supported artifact shapes:
* the production `*_report.json` (`summary`, `narrative_html`,
  `narrative_sources` dict of indexed `{title,url}`, `hdx_data`, `clusters`),
* a section-based shape (`sections: [{title, body}]`, optional `citations`).

Checks are evidence rules from the SITREP format guide (see
`docs/MCP_ONBOARDING.md` and `mcp_server/resources.py`):
    topics covered · inline citations · citation density · resolvable citations
    · numeric claims grounded in a citation · source list with URLs · length
    bounds · no placeholders · country context present.

Score is 0-100 (weighted); default pass threshold 70. Every check reports the
measured value, so a failing run is actionable, not just red.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

PASS_SCORE = 70

_TOPICS = {
    "displacement": ("displac", "idp", "refugee", "return"),
    "needs": ("need", "malnutrition", "food insecurity", "health", "water", "wash", "shelter"),
    "funding": ("fund", "usd", "appeal", "requirement", "gap", "donor"),
    "response": ("response", "assistance", "reach", "operation", "cluster"),
    "access": ("access", "constraint", "movement", "security incident"),
}
_PLACEHOLDERS = ("lorem ipsum", "todo", "[insert", "tbd", "xxx", "placeholder")
_NUM_RE = re.compile(r"\d[\d,\.]*")
_MARKER_RE = re.compile(r"\[([0-9]{1,3}|[A-Za-z][A-Za-z0-9 &\-\.]{1,40})\]")
_SENTENCE_RE = re.compile(r"[^.!?]+[.!?]?")


@dataclass
class Check:
    name: str
    ok: bool
    weight: int
    score: float
    detail: str


@dataclass
class Report:
    score: float
    passed: bool
    checks: list[Check] = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "score": round(self.score, 1),
            "passed": self.passed,
            "checks": [
                {
                    "name": c.name,
                    "ok": c.ok,
                    "weight": c.weight,
                    "score": round(c.score, 1),
                    "detail": c.detail,
                }
                for c in self.checks
            ],
            "stats": self.stats,
        }


# ── Extraction ─────────────────────────────────────────────────────────────


def extract_text(artifact: dict) -> str:
    """Flatten an artifact to the analyst prose that users actually read."""
    parts: list[str] = []
    summary = artifact.get("summary")
    if isinstance(summary, str) and summary.strip():
        parts.append(summary.strip())
    for section in artifact.get("sections") or []:
        if isinstance(section, dict):
            body = section.get("body") or section.get("content") or ""
            if body:
                parts.append(str(body))
        elif isinstance(section, str):
            parts.append(section)
    if not parts:
        html = artifact.get("narrative_html")
        if isinstance(html, str) and html:
            parts.append(re.sub(r"<[^>]+>", " ", html))
    # Collapse the whitespace introduced by tag stripping so metrics are stable.
    return "\n\n".join(" ".join(part.split()) for part in parts if part and part.strip())


def extract_sources(artifact: dict) -> dict[str, dict]:
    """Indexed sources with URLs (production shape) or a citations list."""
    sources: dict[str, dict] = {}
    raw = artifact.get("narrative_sources")
    if isinstance(raw, dict):
        for key, value in raw.items():
            if str(key).isdigit() and isinstance(value, dict):
                sources[str(key)] = {
                    "title": str(value.get("title") or ""),
                    "url": str(value.get("url") or ""),
                }
    for item in artifact.get("citations") or []:
        if isinstance(item, dict) and item.get("url"):
            sources[str(item.get("id") or len(sources))] = {
                "title": str(item.get("title") or ""),
                "url": str(item.get("url")),
            }
    return sources


# ── Checks ─────────────────────────────────────────────────────────────────


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_RE.findall(text or "") if s.strip()]


def evaluate(artifact: dict) -> Report:
    text = extract_text(artifact)
    sources = extract_sources(artifact)
    words = text.split()
    checks: list[Check] = []

    def add(name: str, weight: int, ratio: float, detail: str) -> None:
        ratio = max(0.0, min(1.0, ratio))
        checks.append(Check(name=name, ok=ratio >= 0.999, weight=weight, score=ratio * weight, detail=detail))

    # 1. Topic coverage (structure).
    lowered = text.lower()
    covered = [topic for topic, keys in _TOPICS.items() if any(k in lowered for k in keys)]
    add(
        "topic_coverage",
        20,
        len(covered) / len(_TOPICS),
        f"{len(covered)}/{len(_TOPICS)} topics: {', '.join(covered) or 'none'}",
    )

    # 2. Inline citations present.
    markers = _MARKER_RE.findall(text)
    add(
        "citations_present",
        20,
        1.0 if len(markers) >= 3 else len(markers) / 3,
        f"{len(markers)} inline citation markers",
    )

    # 3. Citation density (at least one marker per 150 words).
    density = (len(markers) / max(1, len(words))) * 150
    add(
        "citation_density",
        10,
        min(1.0, density),
        f"{len(markers)} markers / {len(words)} words (target >= 1 per 150)",
    )

    # 4. Resolvable numeric citations.
    numeric = [m for m in markers if m.isdigit()]
    unresolved = sorted({m for m in numeric if m not in sources})
    add(
        "citations_resolved",
        15,
        1.0 if not numeric else 1 - (len(unresolved) / len(set(numeric))),
        "no numeric markers"
        if not numeric
        else (
            "all numeric markers resolve to a source"
            if not unresolved
            else f"{len(unresolved)} unresolved marker(s): {', '.join(unresolved[:6])}"
        ),
    )

    # 5. Numeric claims grounded in a citation (same sentence).
    numeric_sentences = [s for s in _sentences(text) if _NUM_RE.search(s)]
    grounded = [s for s in numeric_sentences if _MARKER_RE.search(s)]
    ratio = (len(grounded) / len(numeric_sentences)) if numeric_sentences else 1.0
    add(
        "numeric_grounding",
        20,
        ratio,
        f"{len(grounded)}/{len(numeric_sentences)} sentences with numbers carry a citation",
    )

    # 6. Source list with URLs.
    with_url = [s for s in sources.values() if s.get("url", "").startswith("http")]
    add(
        "source_list",
        5,
        min(1.0, len(with_url) / 3),
        f"{len(with_url)} source(s) with http(s) URLs",
    )

    # 7. Length bounds.
    words_n = len(words)
    add(
        "length_bounds",
        5,
        1.0 if 250 <= words_n <= 1500 else 0.0,
        f"{words_n} words (expected 250-1500)",
    )

    # 8. No placeholders.
    found = [p for p in _PLACEHOLDERS if p in lowered]
    add("no_placeholders", 5, 0.0 if found else 1.0, f"placeholders: {', '.join(found) or 'none'}")

    # 9. Country context present.
    country = str(artifact.get("country") or "")
    hdx = artifact.get("hdx_data") or {}
    has_context = bool(country) or bool(hdx) or bool(artifact.get("narrative_sources"))
    add(
        "country_context",
        5,
        1.0 if has_context else 0.0,
        f"country={country or 'n/a'}, hdx={'yes' if hdx else 'no'}",
    )

    total_weight = sum(c.weight for c in checks) or 1
    score = sum(c.score for c in checks) / total_weight * 100
    return Report(
        score=score,
        passed=score >= PASS_SCORE,
        checks=checks,
        stats={
            "words": words_n,
            "markers": len(markers),
            "numeric_markers": len(numeric),
            "unresolved": unresolved,
            "sources": len(sources),
            "sources_with_url": len(with_url),
            "numeric_sentences": len(numeric_sentences),
        },
    )


def evaluate_file(path: str) -> Report:
    with open(path, encoding="utf-8") as fh:
        return evaluate(json.load(fh))


def evaluate_dir(directory: str, pattern: str = "*_report.json") -> dict:
    """Score every artifact in a directory (for regression runs)."""
    import glob
    import os

    results = {}
    for path in sorted(glob.glob(os.path.join(directory, pattern))):
        try:
            report = evaluate_file(path)
        except (OSError, ValueError) as exc:
            results[os.path.basename(path)] = {"error": str(exc)}
            continue
        results[os.path.basename(path)] = report.as_dict()
    scores = [r["score"] for r in results.values() if isinstance(r, dict) and "score" in r]
    return {
        "files": results,
        "count": len(results),
        "mean_score": round(sum(scores) / len(scores), 1) if scores else 0.0,
        "passed": sum(1 for s in scores if s >= PASS_SCORE),
        "threshold": PASS_SCORE,
    }

"""
mcp_server.tools.checks — Group B: deterministic templates and rule-based checks.

Spec §5 Group B and §7. Nothing here calls an LLM: SMART scoring, section
consistency and donor templates are rule-based/text-based so Sightline never
pays inference cost and the results are auditable and reproducible.

If a future requirement needs LLM judgement, it belongs in an MCP **prompt**
(the user's own model does the judging), not in a tool.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Literal

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations

from mcp_server import audit, quota
from mcp_server.identity import context_identity
from mcp_server.settings import Settings
from mcp_server.tools._params import describe_params
from sightline_read import figure_check, source_scope
from sightline_read.external_draft import check_draft, strip_external
from sightline_read.external_section import MAX_ITEMS_JSON_CHARS, build_section

logger = logging.getLogger(__name__)

# OpenAI app review: tools are read-only and closed-world; without explicit
# annotations the scanner treats them as potentially destructive.
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

Donor = Literal["ECHO", "USAID", "OCHA", "Generic", "USAID_BHA", "OCHA_CBPF"]
# Programme names the tool accepts -> the agency key the template is stored under.
_DONOR_TEMPLATE_KEYS = {"USAID_BHA": "USAID", "OCHA_CBPF": "OCHA"}

# Deterministic SMART heuristics — presence/shape checks, not prose judgement.
# A longer draft is refused before any scoring or storing.
MAX_DRAFT_CHARS = 200_000
_NUMBER_RE = re.compile(r"\d[\d,\.]*")
_PERCENT_RE = re.compile(r"\d[\d,\.]*\s*%")
_TIMEFRAME_WORDS = (
    "month",
    "months",
    "week",
    "weeks",
    "quarter",
    "quarters",
    "year",
    "years",
    "by ",
    "end of",
    "q1",
    "q2",
    "q3",
    "q4",
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_RESULT_WORDS = ("outcome", "impact", "result", "objective", "reduce", "increase", "improve")


def _numbers(text: str) -> list[float]:
    out = []
    for raw in _NUMBER_RE.findall(text or ""):
        try:
            out.append(float(raw.replace(",", "")))
        except ValueError:
            continue
    return out


def check_smart(indicators: list[dict]) -> dict:
    """Deterministic SMA RT assessment for structured indicators."""
    results = []
    for idx, item in enumerate(indicators or []):
        text = (item.get("text") or "").strip()
        baseline = item.get("baseline")
        target = item.get("target")
        timeframe = (item.get("timeframe") or "").strip()
        checks: dict[str, dict] = {}

        specific = bool(text) and (bool(_NUMBER_RE.search(text)) or target is not None)
        checks["specific"] = {
            "pass": specific,
            "reason": "Names a concrete quantity/condition"
            if specific
            else "No concrete quantity or condition — add a number or a measurable state",
        }

        measurable = (baseline is not None and target is not None) or bool(_PERCENT_RE.search(text))
        checks["measurable"] = {
            "pass": measurable,
            "reason": "Baseline and target (or a percentage) are present"
            if measurable
            else "Missing baseline and target — a measurable indicator needs both",
        }

        base_val = None
        target_val = None
        if baseline is not None:
            nums = _numbers(str(baseline))
            base_val = nums[0] if nums else None
        if target is not None:
            nums = _numbers(str(target))
            target_val = nums[0] if nums else None
        achievable = True
        reason = "Target magnitude is plausible relative to the baseline"
        if base_val and target_val and base_val > 0:
            ratio = target_val / base_val
            if ratio > 20 or ratio < 0.05:
                achievable = False
                reason = f"Target is {ratio:.1f}x the baseline — justify the scaling or split it into phases"
        checks["achievable"] = {"pass": achievable, "reason": reason}

        lower = text.lower()
        relevant = any(word in lower for word in _RESULT_WORDS) or bool(target is not None)
        checks["relevant"] = {
            "pass": relevant,
            "reason": "Ties to an outcome/result or a defined target"
            if relevant
            else "Does not reference a result or need — link it to the assessed need",
        }

        has_timeframe = bool(timeframe) or any(w in lower for w in _TIMEFRAME_WORDS)
        checks["time_bound"] = {
            "pass": has_timeframe,
            "reason": "A timeframe is stated" if has_timeframe else "No timeframe — add a period/deadline",
        }

        passed = sum(1 for c in checks.values() if c["pass"])
        results.append(
            {
                "index": idx,
                "text": text,
                "score": passed,
                "total": len(checks),
                "overall": "pass" if passed == len(checks) else ("partial" if passed else "fail"),
                "checks": checks,
            }
        )

    total = len(results)
    fully = sum(1 for r in results if r["overall"] == "pass")
    return {
        "ok": True,
        "method": "rule_based",
        "indicators": results,
        "summary": {
            "count": total,
            "fully_smart": fully,
            "needs_work": total - fully,
            "note": "Deterministic checks — a model should still review the wording.",
        },
    }


def _extract_metrics(sections: dict[str, str]) -> dict:
    metrics: dict[str, list] = {"numbers": [], "percents": [], "dates": []}
    for name, body in (sections or {}).items():
        text = str(body or "")
        for value in _numbers(text):
            metrics["numbers"].append((name, value))
        for match in _PERCENT_RE.findall(text):
            metrics["percents"].append((name, match.strip()))
        for match in re.findall(r"\b20\d{2}-\d{2}(?:-\d{2})?\b", text):
            metrics["dates"].append((name, match))
    return metrics


def check_consistency(sections: dict[str, str]) -> dict:
    """Deterministic cross-section consistency checks (numbers, dates, targets)."""
    issues = []
    if not isinstance(sections, dict) or len(sections) < 2:
        return {
            "ok": True,
            "method": "rule_based",
            "issues": [],
            "note": "Provide at least two named sections to compare.",
        }

    metrics = _extract_metrics(sections)
    # Same metric phrased with different values in different sections is the
    # most common proposal defect: same count, different number.
    seen: dict[float, str] = {}
    for name, value in metrics["numbers"]:
        if value < 10:  # ignore section numbering/footnote markers
            continue
        prev = seen.get(value)
        if prev and prev != name:
            issues.append(
                {
                    "type": "duplicate_number",
                    "severity": "info",
                    "detail": f"Value {value:g} also appears in '{prev}' — verify both refer to the same metric",
                }
            )
        seen[value] = name

    dates = sorted({d for _name, d in metrics["dates"]})
    if len(dates) > 8:
        issues.append(
            {
                "type": "date_spread",
                "severity": "info",
                "detail": f"{len(dates)} distinct dates found — check the implementation timeline is coherent",
            }
        )

    totals = [
        (name, value)
        for name, value in metrics["numbers"]
        if value >= 1000 and any("total" in str(body).lower() for _n, body in [(name, sections[name])])
    ]
    if len({value for _n, value in totals}) > 1:
        issues.append(
            {
                "type": "total_mismatch",
                "severity": "warning",
                "detail": "Multiple 'total' figures differ across sections — a reviewer will flag this",
            }
        )

    return {
        "ok": True,
        "method": "rule_based",
        "issues": issues,
        "counts": {
            "numbers": len(metrics["numbers"]),
            "percents": len(metrics["percents"]),
            "dates": len(metrics["dates"]),
        },
        "note": "Deterministic checks only; wording quality is not judged here.",
    }


# ── Citation discipline (deterministic, no LLM) ────────────────────────────
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_CITATION_RE = re.compile(r"\[\d+\]|https?://|reliefweb\.int/|hdx|source:", re.IGNORECASE)


def citation_audit(text: str) -> dict:
    """Flag numeric sentences that carry no citation ([n] or URL).

    The product contract is that any figure in a SITREP must be traceable. This
    is a deterministic heuristic: it counts sentences containing numbers and
    checks for a citation marker in the same sentence.
    """
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text or "") if s.strip()]
    numeric: list[dict] = []
    uncited: list[dict] = []
    for sentence in sentences:
        numbers = [m.group(0) for m in _NUMBER_RE.finditer(sentence)]
        if not numbers:
            continue
        entry = {"sentence": sentence[:240], "numbers": len(numbers)}
        numeric.append(entry)
        if not _CITATION_RE.search(sentence):
            uncited.append(entry)
    ratio = 1.0 - (len(uncited) / len(numeric)) if numeric else 1.0
    score = round(100 * ratio)
    return {
        "sentences": len(sentences),
        "numeric_sentences": len(numeric),
        "uncited": uncited[:10],
        "citation_ratio": round(ratio, 3),
        "score": score,
        "pass": score >= 80,
        "note": "Deterministic citation heuristic; a human still judges the report.",
    }


def register(app, settings: Settings) -> None:
    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Get a donor proposal template (section structure + word limits). Use it before "
            "drafting a proposal section so the structure matches the donor's expectations. "
            "Templates are rule-based data, not model output."
        ),
    )
    @describe_params
    def get_proposal_template(ctx: Context, donor: Donor = "ECHO") -> str:
        """Args:
        donor: ECHO | USAID_BHA (same template as USAID) | OCHA_CBPF (same as OCHA) | Generic.
        """
        uid, _client, tier, _byok = context_identity(ctx, settings)
        decision = quota.check_and_consume(uid, quota.GROUP_INDEX, tier=tier)
        if not decision.allowed:
            return json.dumps({"ok": False, "error": decision.message})
        try:
            from agent.donor_templates import DONOR_TEMPLATES

            # The tool accepts the donor programme names (USAID_BHA, OCHA_CBPF);
            # the stored templates are keyed by agency. Never fall back to Generic
            # silently: an unknown key is an error the caller can act on.
            template_key = _DONOR_TEMPLATE_KEYS.get(donor, donor)
            template = DONOR_TEMPLATES.get(template_key)
            if not template:
                return json.dumps(
                    {
                        "ok": False,
                        "error": f"unknown donor {donor!r}",
                        "available": sorted(set(DONOR_TEMPLATES) | set(_DONOR_TEMPLATE_KEYS)),
                    }
                )
            payload = {
                "ok": True,
                "donor": donor,
                "template_key": template_key,
                "name": template.get("name"),
                "full_name": template.get("full_name"),
                "sections": template.get("sections", []),
                "budget_categories": template.get("budget_categories", []),
                "method": "rule_based",
            }
            if template.get("status") == "legacy":
                payload["status"] = "legacy"
                payload["status_note"] = template.get("status_note", "")
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"ok": False, "error": f"templates unavailable ({type(exc).__name__})"})
        audit.log_event(
            uid=uid,
            tool="get_proposal_template",
            args={"donor": donor},
            quota_group=quota.GROUP_INDEX,
            status="ok",
        )
        return json.dumps(payload, ensure_ascii=False)

    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Score a draft SITREP end-to-end: structural coverage via Sightline's SITREP eval "
            "harness plus citation discipline (every number needs a source). Returns the combined "
            "score (0-100), both components, the uncited sentences to fix and a pass flag "
            "(>=70, citations >=80 and a valid 'Context from outside Sightline' section). Pass sources_json with the URLs you used so the citation "
            "checks can verify them; item n of the list is [n]. Use this for the final quality gate on a finished draft; "
            "for a quick citations-only pass while drafting, use check_sitrep_citations. "
            "figure_check counts, per section, the figures found in the source they cite; it does not affect the "
            "score, and verify_claims shows the excerpt behind a figure. "
            "The tool returns advice only; it does not change any data."
        ),
    )
    @describe_params
    def score_sitrep_draft(ctx: Context, text: str, sources_json: str = "") -> str:
        """Args:
        text: the drafted SITREP (markdown or plain text).
        sources_json: optional JSON array of source URLs used, e.g. ["https://reliefweb.int/node/1"]; item n of the list is [n] (1-based).
        """
        uid, client, tier, _byok = context_identity(ctx, settings)
        if len(text) > MAX_DRAFT_CHARS:
            return json.dumps(
                {"ok": False, "error": f"draft is longer than {MAX_DRAFT_CHARS} characters; split it into sections"}
            )
        decision = quota.check_and_consume(uid, quota.GROUP_INDEX, tier=tier)
        if not decision.allowed:
            return json.dumps({"ok": False, "error": decision.message})
        try:
            import json as _json

            from mcp_server import quality_log
            from sitrep_eval.harness import evaluate

            # Item n of the list is [n]; an entry that is not a string is skipped but keeps its number.
            numbered: dict[str, str] = {}
            if sources_json.strip():
                parsed = _json.loads(sources_json)
                if isinstance(parsed, list):
                    numbered = {str(i): u for i, u in enumerate(parsed, 1) if isinstance(u, str)}
            # The outside-context section is not scored; its form is checked by the gate below.
            body = strip_external(text)
            artifact = {
                "summary": body,
                # Key sources 1-based: the harness resolves numeric [n]
                # markers against these keys, and drafts cite [1], [2], ...
                # (0-based keys left [1] against a single URL unresolved).
                "narrative_sources": {number: {"url": url} for number, url in numbered.items()},
            }
            report = evaluate(artifact)
            audit = citation_audit(body)
            is_outside = source_scope.outside_checker()
            today = datetime.now(UTC).date()
            external = check_draft(text, sources=numbered, is_outside=is_outside, today=today)
            harness_score = round(float(report.score), 1)
            citation_score = float(audit["score"])
            final = round(0.5 * harness_score + 0.5 * citation_score, 1)
            passed = final >= 70.0 and audit["pass"] and external["passed"]
            try:
                quality_log.record(
                    uid=uid,
                    client=client,
                    score=final,
                    harness_score=harness_score,
                    citation_score=citation_score,
                    numeric_sentences=audit["numeric_sentences"],
                    uncited_sentences=len(audit["uncited"]),
                    passed=passed,
                )
            except Exception as exc:  # noqa: BLE001 — scoring must not fail on logging
                logger.warning("quality score not stored: %s", exc)
            try:
                figures = figure_check.check_figures(text, sources=numbered, is_outside=is_outside, today=today)
            except Exception as exc:  # noqa: BLE001 — advice must not break the score
                logger.warning("figure check failed: %s", type(exc).__name__)
                figures = {"status": "unavailable"}
            return json.dumps(
                {
                    "ok": True,
                    "score": final,
                    "passed": passed,
                    "components": {
                        "structure_score": harness_score,
                        "citation_score": citation_score,
                    },
                    "uncited_sentences": audit["uncited"],
                    "numeric_sentences": audit["numeric_sentences"],
                    "structure": report.as_dict(),
                    "external_context": external,
                    "figure_check": figures,
                    "note": "Deterministic scoring of the submitted text; advice only.",
                },
                ensure_ascii=False,
            )
        except Exception as exc:  # noqa: BLE001
            # Never echo exception details to the client; only the class name
            # (matches the pattern used by the other tools in this module).
            return json.dumps({"ok": False, "error": f"scoring failed: {type(exc).__name__}"})

    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Check a draft SITREP for citation discipline: every sentence containing a number "
            "must carry a citation ([n] or a URL). Returns the uncited sentences, a citation "
            "ratio and a pass/fail score (>=80). Fast and citations-only: use it repeatedly "
            "while drafting; use score_sitrep_draft once for the full structure + citation "
            "score. Fix flagged sentences rather than deleting the numbers. It checks only that a citation "
            "is present; to check that the cited source actually contains each figure, use verify_claims."
        ),
    )
    @describe_params
    def check_sitrep_citations(ctx: Context, text: str) -> str:
        """Args:
        text: the drafted SITREP text (markdown or plain).
        """
        uid, _client, tier, _byok = context_identity(ctx, settings)
        decision = quota.check_and_consume(uid, quota.GROUP_INDEX, tier=tier)
        if not decision.allowed:
            return json.dumps({"ok": False, "error": decision.message})
        try:
            result = citation_audit(text)
        except Exception as exc:  # noqa: BLE001 — never crash a check
            return json.dumps({"ok": False, "error": f"citation check failed: {type(exc).__name__}"})
        return json.dumps({"ok": True, **result}, ensure_ascii=False)

    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Rule-based SMART assessment of proposed indicators. Pass a list of indicators "
            "(JSON array with text/baseline/target/timeframe) and get per-indicator pass/fail "
            "for Specific, Measurable, Achievable, Relevant, Time-bound with reasons. "
            "No model is used — use this to self-check before submitting a proposal. "
            "If you need judgement on wording, ask the user's model to critique the text."
        ),
    )
    @describe_params
    def check_smart_indicators(ctx: Context, indicators_json: str) -> str:
        """Args:
        indicators_json: JSON array, e.g.
            [{"text":"500 households have safe water","baseline":"0","target":"500","timeframe":"6 months"}]
        """
        uid, _client, tier, _byok = context_identity(ctx, settings)
        decision = quota.check_and_consume(uid, quota.GROUP_INDEX, tier=tier)
        if not decision.allowed:
            return json.dumps({"ok": False, "error": decision.message})
        try:
            parsed = json.loads(indicators_json or "[]")
        except ValueError:
            return json.dumps({"ok": False, "error": "indicators_json must be a JSON array of indicator objects"})
        if not isinstance(parsed, list):
            return json.dumps({"ok": False, "error": "indicators_json must be a JSON array"})
        if len(parsed) > 50:
            return json.dumps({"ok": False, "error": "at most 50 indicators per call"})
        result = check_smart(parsed)
        audit.log_event(
            uid=uid,
            tool="check_smart_indicators",
            args={"limit": len(parsed)},
            result_count=len(parsed),
            quota_group=quota.GROUP_INDEX,
            status="ok",
        )
        return json.dumps(result, ensure_ascii=False)

    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Rule-based consistency check across proposal sections: duplicate/conflicting "
            "numbers, implausible date spreads and mismatched totals. Pass a JSON object of "
            "section name -> text. Use it as a last pass before sharing a draft."
        ),
    )
    @describe_params
    def check_section_consistency(ctx: Context, sections_json: str) -> str:
        """Args:
        sections_json: JSON object, e.g. {"background":"...", "budget":"..."}.
        """
        uid, _client, tier, _byok = context_identity(ctx, settings)
        decision = quota.check_and_consume(uid, quota.GROUP_INDEX, tier=tier)
        if not decision.allowed:
            return json.dumps({"ok": False, "error": decision.message})
        try:
            parsed = json.loads(sections_json or "{}")
        except ValueError:
            return json.dumps({"ok": False, "error": "sections_json must be a JSON object"})
        if not isinstance(parsed, dict):
            return json.dumps({"ok": False, "error": "sections_json must be a JSON object"})
        if len(parsed) > 30:
            return json.dumps({"ok": False, "error": "at most 30 sections per call"})
        result = check_consistency(parsed)
        audit.log_event(
            uid=uid,
            tool="check_section_consistency",
            args={"limit": len(parsed)},
            quota_group=quota.GROUP_INDEX,
            status="ok",
        )
        return json.dumps(result, ensure_ascii=False)

    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Build the SITREP section 'Context from outside Sightline' from web findings you already hold: "
            "each item's claim, URL, publisher, publication date and how you read the page. Returns the section "
            "text, the citation number of each item and a sources list to add to sources_json. It neither fetches "
            "nor verifies any URL or claim; read_as and party_claim are your own statements. Use score_sitrep_draft "
            "to check the finished draft and verify_claims to check figures from Sightline sources."
        ),
    )
    @describe_params
    def add_external_context(
        ctx: Context,
        status: Literal["searched", "searched_no_results", "not_searched"],
        items_json: str = "",
        first_citation_number: int = 0,
    ) -> str:
        """Args:
        status: searched (items required) | searched_no_results | not_searched (no items).
        items_json: JSON array of items, each with claim, url, publisher, published_at (YYYY-MM-DD), read_as ("page" or "extract"), party_claim (true or false) and conflicts_with_sightline (text or null).
        first_citation_number: number of the first item, 1 to 999; required when status is searched. Use the first number the draft does not use yet.
        """
        uid, _client, tier, _byok = context_identity(ctx, settings)
        if len(items_json) > MAX_ITEMS_JSON_CHARS:
            return json.dumps(
                {"ok": False, "error": f"items_json is longer than {MAX_ITEMS_JSON_CHARS} characters; send fewer items"}
            )
        decision = quota.check_and_consume(uid, quota.GROUP_INDEX, tier=tier)
        if not decision.allowed:
            return json.dumps({"ok": False, "error": decision.message})
        try:
            parsed = json.loads(items_json) if items_json.strip() else []
        except (ValueError, RecursionError):
            return json.dumps({"ok": False, "error": "items_json must be a JSON array of items"})
        if not isinstance(parsed, list):
            return json.dumps({"ok": False, "error": "items_json must be a JSON array of items"})
        result = build_section(
            status,
            parsed,
            first_number=first_citation_number,
            is_outside=source_scope.outside_checker(),
            today=datetime.now(UTC).date(),
        )
        text = json.dumps(result, ensure_ascii=False)
        too_long = len(text) > settings.max_response_chars
        audit.log_event(
            uid=uid,
            tool="add_external_context",
            args={"limit": len(parsed)},
            result_count=len(result.get("accepted", [])),
            quota_group=quota.GROUP_INDEX,
            status="ok" if result["ok"] and not too_long else "error",
        )
        if too_long:
            return json.dumps(
                {
                    "ok": False,
                    "error": "the section is longer than one response allows; send fewer or shorter items",
                }
            )
        return text

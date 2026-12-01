# SITREP quality evaluation

Deterministic regression gate for generated situation reports
(`sitrep_eval/harness.py`, CLI `scripts/sitrep_eval.py`). No LLM judge: the same
artifact always gets the same score, so a prompt/retrieval/data change shows up
as a score delta in CI instead of a subjective review.

## What is measured (0-100, weighted)

| Check | Weight | Rule |
|---|---|---|
| `topic_coverage` | 20 | displacement, needs, funding, response, access all discussed |
| `citations_present` | 20 | at least 3 inline markers (`[12]`, `[HDX]`) |
| `citation_density` | 10 | ≥ 1 marker per 150 words |
| `citations_resolved` | 15 | every numeric marker resolves to a source with a URL |
| `numeric_grounding` | 20 | sentences containing numbers also carry a citation |
| `source_list` | 5 | ≥ 3 sources with http(s) URLs |
| `length_bounds` | 5 | 250-1500 words |
| `no_placeholders` | 5 | no "TODO", "lorem ipsum", "[insert" |
| `country_context` | 5 | country/HDX/narrative sources present |

Pass threshold: **70**.

Supported shapes: the production `*_report.json`
(`summary`, `narrative_sources` indexed `{title,url}`, `hdx_data`) and a
section-based artifact (`sections: [{title, body}]`, optional `citations`).

## Usage

```bash
python scripts/sitrep_eval.py --file output/reports/Sudan_report.json
python scripts/sitrep_eval.py --dir output/reports --json --write
python scripts/sitrep_eval.py --dir output/reports --min-score 85
```

Exit code 1 when an artifact is below threshold — usable as a post-generation
check in the SITREP job or CI. Failing checks always include the measured value
(e.g. `22/26 sentences with numbers carry a citation`).

## Baseline (2026-12-01)

The production Afghanistan artifact
(`output/reports/Afghanistan_Afghanistan_report.json`) scores **97.1/100**:
24 inline markers across 440 words, 16 sources with URLs, 5/5 topics; the only
imperfect check is `numeric_grounding` at 22/26 (84%). Track this number when
changing SITREP prompts, retrieval or cluster input — a drop below ~90 means
grounding regressed.

## Known limits (intentional)

- It cannot judge whether a cited source *supports* the claim (that needs a
  model or human review). This is a hygiene gate, not a fact-checker.
- Tier discipline (tier_1 numbers vs tier_3 telemetry) is enforced in the
  prompt/guide and verified on the indicator store side
  (`docs/DATA_INTEGRATION_PLAN.md`), not by parsing prose.
- Turkish/non-English artifacts are not scored yet (topic keywords are English).

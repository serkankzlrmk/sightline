# SITREP bundles: the user's own model writes, Sightline supplies the evidence

Third-party assistants (Claude, ChatGPT, Gemini) can now assemble a **complete
SITREP for any country** without Sightline paying for inference. The server's job
is evidence, structure and verification; the report is written by the assistant's
own model.

## The flow (visible to the user)

`build_sitrep_bundle(country_iso3, focus?, sections?)` and the assistant shows its
work through the returned `pipeline` array:

1. **resolve country** — ISO3 → country name
2. **retrieve section evidence** — cited passages per section (situation, needs,
   displacement/protection, funding/access by default), each with title, source,
   date, URL and snippet
3. **attach tiered indicators** — funding requirements, IDPs, refugees
   hosted/origin, returnees, each with `source_tier` and `as_of_date`
4. **load SITREP format + SMART rubric** — the same deterministic guide used in
   the app
5. **write** — by the assistant's model, following the citation contract
6. **check_sitrep_citations(draft)** — deterministic scan for numeric sentences
   without a citation; score ≥80 passes
7. **verify_claims(claims)** — each figure with the chunk_id or url it cites (and the
   page, when it cites one); the source must contain it (textual presence, rounding
   tolerated) and the words next to it must agree with the claim. A `context_conflict`
   figure is not supported: check its row

The bundle carries `citation_required: true` and `server_llm_used: false`, so the
client cannot mistake it for a finished report.

## The citation contract (anti-hallucination)

- Every number and factual claim needs `[n]` with the URL list or the URL itself.
- Empty sections must be declared empty, never filled with invented figures.
- Tier rules: `tier_1_core` may be quoted as fact, `tier_2_context` as context,
  `tier_3_telemetry` only as "live operational signals — awaiting field
  verification".
- `check_sitrep_citations` returns the flagged sentences so the model fixes them
  instead of deleting numbers.
- Evidence items carry `report_id` and `chunk_id`; cite with them so `verify_claims`
  can check each figure against the exact passage. A `supported` result still needs
  a read of the excerpt.
- Evidence items also carry `page_start` and `page_end` (1-based PDF pages; `null`
  for HTML text and for PDF reports not yet backfilled). Cite `p. N` only when set.

## Score the draft (quality tracking)

`score_sitrep_draft(text, sources_json?)` runs two deterministic layers and
records only the numbers (never the draft text):

- **structure** — the SITREP eval harness (topic coverage, citations present,
  numeric grounding, sections)
- **citations** — every sentence containing a number must carry `[n]` or a URL

Combined score = 50/50, passes at ≥70 with citations ≥80. Uncited sentences are
returned so the model fixes them. Scores land in `sitrep_quality_scores` and are
summarised for admins at `/api/admin/mcp/sitrep-quality` (average, median, pass
rate, uncited count) so quality drift is visible over time.

## Quotas (defaults, env-tunable)

| Tier | Indexed reads/day | Live reads/day | SITREP bundles/day |
|---|---|---|---|
| free | 500 | 30 | **1** |
| verified_org | 2000 | 120 | 5 |
| sponsored | 2000 | 120 | 5 |
| byok | 2000 | unlimited (your key) | 10 |

Reading is quasi-free (local FTS/SQLite, no upstream cost), so limits are
generous on purpose. The bundle is capped because it is the front door to a full
report; a second attempt returns the quota message and suggests using
`search_evidence` + `get_country_brief` for ad-hoc evidence, or contacting
Sightline for a higher limit.

Cached responses do not consume quota; a quota denial is audited.

## Requesting a higher limit

The /connect page carries a short request form (name, email, organisation,
role, what you produce, how much you need). Requests are stored in the growth DB
and listed at `/api/admin/access-requests`; no call is required, and the free
1/day limit stays in place until a request is approved.

## Read everything, write nothing

Full read access is intentional and safe: `browse_corpus` enumerates all reports,
`search_evidence` searches every chunk, `get_report_passages` pages through the stored text of any report, in order,
and `list_indicators` returns every indicator row. All of it is opened read-only
and every response carries `read_only: true` plus the citation requirement. What
is not exposed is any write/update/delete path or raw SQL — the risk there is
silent mutation and unverifiable output, not reading.

## Why not raw SQL

Hallucination and cost. A model with raw SQL drifts from sourced fact, and
unbounded scans are both a security and a quality risk. The curated tool surface
plus mandatory citations produces better reports than open access would.

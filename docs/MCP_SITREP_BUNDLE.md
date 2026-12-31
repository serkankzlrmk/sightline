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
3. **check coverage gaps** — topics the local corpus covers poorly for this country
   (see below), returned as `coverage_gaps`
4. **rate evidence coverage** — how much evidence Sightline holds per topic (see
   below), returned as `evidence_coverage`
5. **attach tiered indicators** — funding requirements, IDPs, refugees
   hosted/origin, returnees, each with `source_tier` and `as_of_date`. Up to 200 `tier_1_core` rows are read, and up to 50 rows each for `tier_2_context` and `tier_3_telemetry`
6. **load SITREP format** — the format guide used in the app ("format guide")
7. **write** — by the assistant's model, following the citation contract
8. **check_sitrep_citations(draft)** — deterministic scan for numeric sentences
   without a citation; score ≥80 passes
9. **verify_claims(claims)** — each figure with the chunk_id or url it cites (and the
   page, when it cites one); the source must contain it (textual presence, rounding
   tolerated) and the words next to it must agree with the claim. A `context_conflict`
   figure is not supported: check its row. Only figures cited to Sightline are checked
   here: `outside_corpus` is expected for URLs outside Sightline (not checked, neither
   supported nor false). The URL of an indicator Sightline stores (such as an OCHA FTS or IDMC
   page it returned) gives `citation_not_found` with a reason; that alone is not a reason to
   remove its figure: check it with `get_funding_and_displacement` or `list_indicators`
10. **score_sitrep_draft(text, sources_json?)** — the final gate: structure, citations and
   the outside-context section (see below)

The bundle carries `citation_required: true`, `server_llm_used: false` and
`bundle_version: 2`, so the client cannot mistake it for a finished report.

## Coverage gaps and external context

Each bundle carries two keys that describe what Sightline can and cannot say
about the country:

- `coverage_gaps` lists topics the local corpus covers poorly, each with a
  `topic`, a `reason`, the number of `matching_reports`, the `newest_date` and a
  suggested search. Reasons (defined in `sightline_read/external_context.py`):
  `corpus_unavailable` (the corpus could not be read), `country_name_unresolved`
  (the ISO3 code has no known country name, so no reports can be matched),
  `no_indexed_source` (no report from the publisher or title terms expected for the
  topic), `stale` (the newest matching report is more than 30 days old),
  `thin_coverage` (fewer than five matching reports in the last 30 days) and
  `no_matching_passages` (a requested section returned no passage).
- `last_72_hours` is the latest-news check. It is `thin_coverage` when fewer than
  three reports are dated within the last three days (today and the three days
  before it); its `matching_reports` counts only those reports.
- `external_context` is the SITREP section reserved for anything taken from outside
  Sightline. It carries a fixed `title` and `notice`, and `status` is
  `not_searched` because the bundle never searches the web. A client that adds
  outside information must keep it in that section, under its title and notice,
  and apart from the cited sections.

Evidence always comes from the requested country (ISO3 and its country name); a
report tagged only with another country is never included. Section evidence prefers
passages from the last 90 days and fills any shortfall with older passages.

Each section searches the requested country's own reports first. A passage is "primary" when the requested country is the first country listed on its report. Up to five passages come from these. Only if places remain does a second pass search reports that list another country first, such as a global report that also covers Sudan. These "shared" passages fill the places the primary passages leave, and each carries `primary_country` (the first country listed on its report). Primary passages do not carry that key. A client must check a passage with `primary_country` that it is about the requested country before using it. A section runs at most eight searches (four query variants, each in both passes). Each search returns up to ten hits with at most four chunks per report, and the bundle keeps at most two passages per report. Low-value passages (contents pages, bibliographies) are used only when nothing else is found, and then primary passages come first.

The bundle is fitted to the response size limit (`MCP_MAX_RESPONSE_CHARS`, 24,000
characters by default), minus the size of the envelope extras (the bundle's own keys such as `quota` and `sections`, and the untrusted-data note) and a 200-character margin. The bundle itself is never fitted below 6,000 characters.
The limit is a target. When the bundle is too large, the cuts happen in this order,
each one only while the bundle is still too large:

1. extra passages per section, down to three per section;
2. `tier_3_telemetry` indicator rows, from the end of the list;
3. `tier_2_context` indicator rows, from the end of the list;
4. `tier_1_core` market price rows (WFP prices, `measure_type` "index"), from the end
   of the list;
5. passages, down to one per section.

Other `tier_1_core` rows are never cut, and every section keeps at least one passage.
A country with very many `tier_1_core` rows can still exceed the limit. The response carries
`oversized: true` when the bundle alone is larger than the full limit.

What was cut is reported in `omitted`: `evidence_passages` and `indicator_rows` count
the passages and indicator rows removed (market prices are included in
`indicator_rows`). A note points to `search_evidence`, `get_report_passages` and
`list_indicators`. More than 12 requested sections are not searched: `omitted.sections`
lists the first five of their names, `omitted.sections_count` gives the total, and a
note says that at most 12 sections are kept.

## Evidence coverage per topic

`evidence_coverage` is a table with one row per topic, always in the same order:
food security, health, nutrition, WASH, shelter and NFI, protection, displacement,
education, funding, access and security. It shows how much evidence Sightline holds
before the report is written. A report matches a topic by its ReliefWeb theme, by words
in its title or, for some topics, by its publisher. Fixed rules in `sightline_read/evidence_coverage.py`
set the status; no model is involved. It rates evidence, not how severe a situation is.

| Column | Meaning |
|---|---|
| `reports_30d` | matching reports of the last 30 days that list the country first |
| `focused_30d` | those of them that are mainly about the topic: a title or publisher match, or a theme match on a report with at most two themes (not for food security, whose theme also covers nutrition) |
| `shared_30d` | matching reports that list another country first |
| `publishers` | distinct publishers of `reports_30d` |
| `newest` | date of the newest matching report that lists the country first |
| `official_figures` | number of indicators with a recent `tier_1_core` value; `null` when the topic has no such indicator or the store cannot be read |

The first rule that holds sets `status`:

1. `unknown`: the corpus cannot be read, or the country code has no known name and no reports.
2. `strong`: at least 10 reports, 3 publishers and 3 focused reports.
3. `partial`: at least 5 reports from 2 publishers, or a recent report plus an official figure.
4. `weak`: any report of any date, a shared report of the last 30 days, or an official figure.
5. `none`: nothing found.

A topic that rests on one publisher is therefore never `strong`. Only three
topics have official figures: food security (IPC phase 3 and above), displacement
(IOM DTM, HDX, IDMC, UNHCR) and funding (FTS, HDX). A figure counts as recent for the same
number of days as in the stale-source check (45 for FTS, 420 for the annual and HDX
sources, `DQ_SOURCE_STALE_DAYS`) and for 180 days otherwise. WFP market prices do not count. `coverage_gaps` stays separate: it covers politics, front
lines, civilian harm and people reached, and suggests searches. The table is never cut to
fit the response size limit.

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
- Evidence items also carry `page_start` and `page_end` (1-based PDF pages), but only
  when the page is known. For HTML text and for PDF reports not yet backfilled the keys
  are absent. Cite `p. N` only when they are present.

## Score the draft (quality tracking)

`score_sitrep_draft(text, sources_json?)` runs two deterministic layers and
records only the numbers (never the draft text):

- **structure** — the SITREP eval harness (topic coverage, citations present,
  numeric grounding, sections)
- **citations** — every sentence containing a number must carry `[n]` or a URL

Combined score = 50/50, passes at ≥70 with citations ≥80. Uncited sentences are
returned so the model fixes them.

The gate also checks the section "Context from outside Sightline", which the numeric score
ignores but the pass flag does not. The section is
always required, even when nothing was searched. Its heading and notice must appear verbatim
(the bundle's `external_context` carries both, with `status_line` and `item_format`). It needs
one line `Search status:` with the value `searched`, `searched_no_results` or `not_searched`;
`Search status: not_searched` passes. With `searched` the section lists items, each with a URL,
a Publisher and a real Published date (YYYY-MM-DD) not in the future.
In `sources_json`, item n of the list is [n]. Key Figures may not cite a source outside
Sightline; a URL the gate cannot check only produces a warning.

Build the section with `add_external_context`: it takes the findings the client opened
as items and returns the section text, the sources and the next citation number. It neither
fetches nor verifies them, and `read_as` is the client's own statement.

### Figures found in their source, per section

`figure_check` shows, for each section of the draft, how many figures were found in the source
they cite. It uses the rules of `verify_claims`, changes neither the score nor the pass flag, and
stores nothing.

| Column | Meaning |
|---|---|
| `figures` | figures read in the section; years, dates, page numbers, citation markers and labels such as "Phase 3" are not figures |
| `confirmed` | found as text in at least one cited source |
| `conflicting` | found, but next to a different group, period or row |
| `not_found` | not in any cited source, and every one of them was read in full |
| `outside` | cited to a page outside Sightline |
| `uncited` | no citation in the sentence, list item or table row |
| `not_checked` | unknown, not wrong: a limit was reached, the source is not held, or the unit or country is unclear |
| `page_mismatch` | confirmed figures found on a page other than the cited one |

The columns from `confirmed` to `not_checked` add up to `figures`. `problems` lists up to 15
sentences to look at, with a `reason`; `totals` covers the whole draft.

- **Sections:** the highest heading level that holds more than one section. Sub-headings count
  towards the section above them. Sources, outside context and code blocks are left out.
- **Citations:** a figure takes every citation of its own sentence, list item or table row, so two
  figures in one sentence with one source each are not told apart. A table row without a citation
  takes those of the table header, or of a `Source:` line under the table.
- **Indicator sources:** a figure that cites FTS, DTM, HDX, IDMC or UNHCR is compared with recent
  stored values from that address. When the address covers many countries, the sentence, or
  else its paragraph and nearest heading together, must name exactly one. Less common names of a
  country may not be recognised. A value that is not stored is `not_checked`.
- **Number formats:** `55 300` is read as one figure in the draft. In a source it is read as one
  figure between two lower-case words of a sentence, or alone in a `|` cell. Elsewhere, as in a
  flattened table row, it can be two cells, so it is not joined and the figure can be reported as
  `not_found`. `1.500` can mean 1,500 or 1.5 and is `not_checked`.
- **Limits:** 150 checks per draft (one sentence and one source each), Key Figures first,
  8 sources per sentence, and 12 figures per sentence.
- `numeric_sentences` can differ: it counts sentences by full stops only, while this check also
  separates list items and table rows.

The pass rate recorded from this version on may fall because of this new rule,
not because of draft quality, so compare it with earlier periods with care. Scores land in
`sitrep_quality_scores` and are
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

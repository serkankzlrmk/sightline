# Sightline — humanitarian evidence for Gemini

This extension connects Gemini CLI to Sightline's read-only MCP server.

- Endpoint: `https://sightlinehumanitarian.com/mcp`
- Auth: OAuth 2.1 (the CLI opens the browser) or a `sk_sl_…` API key for scripts.
- Data: 5,000+ humanitarian reports, tiered funding/displacement indicators
  (OCHA FTS, IOM DTM, HDX, UNHCR), country briefs and SITREP bundles.

## How to use it well

1. Ask for evidence, not opinions: "What changed in Sudan's displacement
   situation this month? Cite the reports."
2. Every number must carry a source. Use `search_evidence`, `browse_corpus`,
   `get_country_brief`, `get_funding_and_displacement` and `list_indicators`.
3. For a full situation report, call `build_sitrep_bundle` (one per day on the
   free tier), write the report yourself from the returned evidence, then run
   `check_sitrep_citations` and fix uncited numeric sentences (score ≥ 80), then run
   `verify_claims` on each figure with the chunk_id or url it cites (and the page, when you
   cite one; for a figure from `get_report_tables` the table_id, row and column) and fix any figure cited to Sightline that is not `supported`; a `context_conflict`
   figure is not supported, so check its row. `outside_corpus` is expected for URLs outside Sightline:
   not checked, neither supported nor false. The URL of an indicator Sightline stores (such as an OCHA FTS or
   IDMC page it returned) gives `citation_not_found` with a reason; that alone is not a reason to remove its
   figure: check it with `get_funding_and_displacement` or `list_indicators`. Then run `score_sitrep_draft` on the final draft, with the URLs you used in
   `sources_json` (item n of the list is [n]), and fix what it reports. Web material goes only in
   a section titled "Context from outside Sightline" (its notice and a `Search status:` line), never
   in Key Figures. That section is always required, even when nothing was searched; build it with
   `add_external_context` from the pages you opened.
4. Tier labels: `tier_1_core` may be quoted as fact, `tier_2_context` as context,
   `tier_3_telemetry` only as "live operational signals — awaiting field
   verification".
5. Reads are generous (500 indexed + 30 live per day on the free tier); the
   SITREP bundle is capped at one per day. There is no write or raw-SQL path.

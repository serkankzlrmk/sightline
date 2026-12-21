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
   cite one) and fix any figure that is not `supported`; a `context_conflict` figure is not
   supported, so check its row.
4. Tier labels: `tier_1_core` may be quoted as fact, `tier_2_context` as context,
   `tier_3_telemetry` only as "live operational signals — awaiting field
   verification".
5. Reads are generous (500 indexed + 30 live per day on the free tier); the
   SITREP bundle is capped at one per day. There is no write or raw-SQL path.

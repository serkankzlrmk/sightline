# MCP quotas and limits

Quotas are per authenticated account, per UTC day, and reset at **00:00 UTC**.
Cache hits do not consume quota. There is also a rolling burst limit to keep the
service fair (**30 requests/minute** across all groups).

## Free tier (default for every account)

| Group | Daily limit | What it covers |
|---|---|---|
| `index` | **500** | `search_evidence`, `list_reports`, `get_report`, `get_report_passages`, `get_report_tables`, `browse_corpus`, `list_indicators`, `get_country_brief`, `get_funding_and_displacement`, `list_sitreps`, `get_sitrep`, `check_sitrep_citations`, `score_sitrep_draft`, `verify_claims`, `add_external_context`, donor templates and SMART checks |
| `live` | **30** | upstream live lookups (news/HDX live tools) |
| `generate` | **1** | `build_sitrep_bundle` — the front door to a full SITREP |

Reading is deliberately generous on the free tier: indexed evidence is served
from Sightline's own store, so a read costs no upstream call and no LLM tokens.
The single daily bundle is the product contract for "one deliberate report a
day"; the assistant writes it, Sightline only supplies the evidence.

## Other tiers

| Tier | index/day | live/day | generate/day | How it is set |
|---|---|---|---|---|
| `free` | 500 | 30 | 1 | default |
| `verified_org` | 2000 | 120 | 5 | verified organisation affiliation |
| `sponsored` | 2000 | 120 | 5 | sponsored account |
| `byok` | 2000 | unlimited | 10 | user supplies their own upstream key |
| `premium` | **5000** | **300** | **10** | administrator assigns it per account |
| `admin` | unlimited | unlimited | unlimited | operator account, never metered |

Every number above is env-tunable (`MCP_QUOTA_FREE_INDEX`,
`MCP_QUOTA_PREMIUM_INDEX`, ...), so limits can change without a code change.

## Admin panel (no curl needed)

The app's admin tab has a **Quotas & access** block: tier limits table, a "assign
tier" form (uid + tier), a per-group limit override form, the quota-increase
request list and the SITREP draft quality summary. The API calls are the same
ones documented below; the panel is the operator's shortcut.

## Admins are never metered — automatically

Two mechanisms keep operators unmetered, because bearer tokens carry no role:

1. **Role mirroring at consent**: when a signed-in admin (or premium/verified
   user) approves a connector, the consent endpoint records their tier in
   `mcp_user_tiers`. Every later call for that uid resolves to the admin tier.
2. **`MCP_ADMIN_UIDS`**: a comma-separated uid allowlist in the environment as a
   belt-and-braces fallback for operators (works even before any consent).

If an admin still sees a quota message, either their tier was not recorded yet
(re-approve the connector once, or set it from the admin panel), or the uid does
not match. The admin panel shows assigned tiers.

## Raising a limit for one account (premium)

An administrator can do either of these — no deployment needed:

```bash
# 1) Assign the premium tier (raises all three groups at once)
curl -X POST https://sightlinehumanitarian.com/api/admin/mcp/user-tier \
  -H "Authorization: Bearer <admin-id-token>" \
  -H "Content-Type: application/json" \
  -d '{"uid":"<firebase-uid>","tier":"premium"}'

# 2) Or set an explicit limit for one group only
curl -X POST https://sightlinehumanitarian.com/api/admin/mcp/quota-overrides \
  -H "Authorization: Bearer <admin-id-token>" \
  -H "Content-Type: application/json" \
  -d '{"uid":"<firebase-uid>","group":"generate","limit":5}'

# Inspect
curl https://sightlinehumanitarian.com/api/admin/mcp/quotas \
  -H "Authorization: Bearer <admin-id-token>"
```

Precedence: **admin > assigned tier > explicit per-group override > token tier >
free**. Clearing is `DELETE /api/admin/mcp/user-tier/<uid>` and
`DELETE /api/admin/mcp/quota-overrides/<uid>/<group>`.

## What the client sees

- `get_quota_status` and every `build_sitrep_bundle` response include
  `limit / used / remaining` per group and `resets_at: 00:00 UTC`.
- A denial returns a message explaining which group is exhausted and what to do
  next (never a bare error), and the denial is audited.
- Unauthenticated calls are rejected before any quota logic runs.

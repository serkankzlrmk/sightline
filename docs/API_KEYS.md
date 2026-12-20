# API keys (programmatic MCP access)

OAuth is for interactive connectors (Claude, ChatGPT). API keys are for
**scripts, CLIs and integrations** that cannot run a browser consent flow.

## Getting a key

1. Sign in at https://sightlinehumanitarian.com/app
2. Open **Profile → API keys**, enter an optional name, and select **Create key**.
   On mobile, tap your account in the bottom navigation. Programmatic clients may
   instead call `POST /api/keys` with `{"label": "my-laptop"}`.
3. The response contains the plaintext key **once**:

```json
{
  "key": "sk_sl_…",
  "id": 3,
  "prefix": "sk_sl_ab12cd",
  "scopes": ["sightline:read"],
  "usage": {"endpoint": "/mcp", "header": "Authorization: Bearer <key>"}
}
```

## Using it

```bash
curl -s https://sightlinehumanitarian.com/mcp \
  -H "Authorization: Bearer sk_sl_…" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

MCP clients that accept a bearer header (Inspector, Cursor, custom agents) work
the same way — point them at `https://sightlinehumanitarian.com/mcp` and set the
header.

## Managing keys

| Action | Endpoint |
|---|---|
| List (prefix only, never the secret) | `GET /api/keys` |
| Create | `POST /api/keys` `{"label": "...", "scopes": ["sightline:read"]}` |
| Revoke | `DELETE /api/keys/<id>` |
| Available scopes | `GET /api/keys/scopes` |

Limits: **5 active keys per user** (`MCP_MAX_KEYS_PER_USER`). Revocation is
immediate — the next request with that key gets 401.

## Scopes

| Scope | Grants |
|---|---|
| `sightline:read` | cited report search, country briefs, indicators, SITREPs (default) |
| `sightline:proposal` | rule-based donor templates, SMART and consistency checks |
| `sightline:write` | reserved — no write tools exist in v1 |

In v1 both read scopes are accepted by every read-only tool; scope-level tool
gating (e.g. proposal checks requiring `sightline:proposal`) lands with the
first write/paid tools, when least-privilege actually matters.

## Security

- Only a SHA-256 hash is stored, in the `mcp_state` volume; the plaintext is
  shown once at creation and never returned again.
- Keys are bound to one user and to their scope set; tool calls never accept a
  user id from arguments.
- Usage is quota-limited and audited exactly like OAuth calls
  (`mcp_events`, visible to admins at `GET /api/admin/mcp/usage`).
- Rotate by creating a new key and revoking the old one; audit rows keep
  `last_used_at` so you can spot stale keys.
- Treat keys as passwords: environment variables or a secret manager, never
  committed to a repository.

## Verification

```bash
# full OAuth + API-key smoke against a running service
python scripts/mcp_e2e_smoke.py --mcp https://sightlinehumanitarian.com
python scripts/mcp_e2e_smoke.py --mcp https://sightlinehumanitarian.com --api-key sk_sl_...
```

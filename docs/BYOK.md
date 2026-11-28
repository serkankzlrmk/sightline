# BYOK — Bring Your Own Key (user LLM credentials) + Dynamic MCP

Operational documentation for the per-user LLM credential layer and the
dynamic MCP registry. User-facing roadmap/feasibility notes are kept in
`docs/BYOK_ROADMAP_TR.md` / `docs/BYOK_FEASIBILITY_TR.md` (untranslated,
untracked by design); this file is the committed, ops-facing reference.

Last updated: 28 November 2026

---

## 1. What it does

Registered users can connect a personal AI provider key (OpenRouter / OpenAI
Platform / Google AI Studio). While connected:

- every model call for that user — main agent loop, memory gate/consolidation,
  chat-title generation — runs on their key (server token cost ≈ 0);
- their daily message quota no longer applies (the cost is theirs); capacity
  guards (per-user busy flag, global stream semaphore) still apply;
- premium models unlock (their key, their cost);
- the model menu filters to what their provider can serve.

Failure of any credential step degrades silently to the server key — chat
never breaks because of BYOK.

| Segment | Credential | Premium models | Daily quota |
|---|---|---|---|
| Guest (anonymous) | server | locked | 3-message preview |
| Registered, no key | server | locked | `DAILY_MESSAGE_LIMIT` |
| Registered, BYOK key | **user key** | unlocked | skipped |
| Premium (granted role) | server | unlocked | `PREMIUM_MESSAGE_LIMIT` |
| Admin | server | unlocked | unlimited |

## 2. Architecture

```
/api/agent/chat ──► resolve_credential(uid)            agent/credentials.py
                      │  priority: stored BYOK key → server
                      ▼
               CredentialContext {source, provider, base_url, api_key}
                      ▼
          build_chat_model(model, credential=ctx)      agent/model.py
                      ▼
          relief_agent loop unchanged (tools, memory, citations, obs)
```

- **Storage:** `user_llm_credentials` table in the chats DB
  (`blueprints/helpers.py:init_chats_db`); keys stored AES-256-GCM encrypted
  (`agent/credentials.py:encrypt_secret`), plaintext never logged, never
  returned by any API (only `key_last4`).
- **Master key:** `CREDENTIAL_MASTER_KEY` env (recommended in production);
  if unset, a random 0600 key file is auto-generated at
  `data/credential_master.key` (persisted via the `/app/data` compose volume).
  Rotating the master key makes stored credentials undecryptable — users see a
  "re-enter your key" path (`resolve_credential` returns None on failure).
- **Secondary calls:** the memory pipeline and title generation use the user's
  key only when their provider can serve the small/title model id
  (`secondary_credential()`: OpenRouter and Google qualify; a direct OpenAI
  key falls back to the server key for these small calls).
- **Validation:** keys are validated at save time against an **authenticated**
  endpoint — OpenRouter `GET /api/v1/key` (its `/models` endpoint is public and
  would accept any string), OpenAI/Gemini `GET /models` — and can be
  re-validated via `POST /api/credentials/validate` (cached 24 h).
- **Errors:** mid-stream provider auth/limit/credit failures are surfaced as
  targeted SSE errors (`ERR-byok-auth` / `ERR-byok-limit` / `ERR-byok-quota`)
  with `open_byok: true`; the chat UI shows an "Open AI Key settings" action.

## 3. Configuration

| Variable | Default | Notes |
|---|---|---|
| `CREDENTIAL_MASTER_KEY` | *(unset → key file)* | AES master key; set explicitly in production so deploys survive volume changes |
| `DAILY_MESSAGE_LIMIT` | 10 | Free (no key) daily messages |
| `PREMIUM_MESSAGE_LIMIT` | 100 | Premium-role daily messages |
| `MCP_SERVERS_JSON` | *(unset)* | Custom MCP servers, inline JSON or file path (see §5) |

## 4. Endpoints

| Route | Auth | Purpose |
|---|---|---|
| `GET /api/credentials` | user | Status echo (provider + last4, never the key) |
| `POST /api/credentials` | user | `{provider, api_key}` → validate + store encrypted |
| `DELETE /api/credentials` | user | Remove |
| `POST /api/credentials/validate` | user | Re-validate the stored key |
| `GET /api/agent/api/chat/models` | user | Catalog filtered by the active credential; `credential` field reports connection state |
| `GET /api/admin/mcp/status` | admin | Configured MCP servers + loaded tools + readiness |
| `POST /api/admin/mcp/reload?wait=N` | admin | Reload MCP servers; with `wait` returns the agent tool-registry diff `{added, removed}` |

## 5. Dynamic MCP

Adding an MCP server is a configuration change, not a code change:

```bash
# .env — inline JSON or a path to a JSON file
MCP_SERVERS_JSON={"myserver": {"command": "npx", "args": ["-y", "my-mcp"], "env": {"MY_KEY": "..."}, "transport": "stdio"}}
```

Then apply without a restart:

```bash
curl -X POST "https://<host>/api/admin/mcp/reload?wait=60" -H "Authorization: Bearer <admin-token>"
```

The reload atomically replaces the MCP tool set; the agent registry resyncs
(`agent/relief_agent.py:resync_mcp_tools`): new servers' tools appear, removed
servers' tools disappear, and the model is re-bound only when the set changed.
In-flight tool calls are unaffected. The built-in env-driven servers (arxiv,
sequential-thinking, brave-search, tavily) are unchanged; custom entries
override built-ins on key clash.

## 6. Verification

```bash
# full unit/endpoint coverage
pytest tests/test_credentials.py tests/test_mcp_dynamic.py -q

# end-to-end against a running server (dev bypass or --token):
SERVER_DEBUG=true SERVER_HOST=127.0.0.1 DEV_AUTH_BYPASS=true python server.py
OPENROUTER_TEST_KEY=sk-or-... python scripts/byok_smoke.py
```

`scripts/byok_smoke.py` walks the whole chain over live HTTP — connect
(key-never-echoed check), status, filtered catalog, a premium-model chat turn
on the user's key, re-validation, cleanup — and exits non-zero on any
failure.

## 7. Deploy checklist

1. Set `CREDENTIAL_MASTER_KEY` (32+ chars) in the production `.env` **before
   the first user connects a key** — changing it later invalidates stored keys.
2. Verify the `/app/data` volume is mounted (chats DB + master key file).
3. Run `scripts/byok_smoke.py` against prod (with an admin token and a
   disposable test key).
4. Privacy/Terms must include the "Your own AI key" / "Connected AI keys"
   sections (`templates/legal.html`) before enabling the UI in production.

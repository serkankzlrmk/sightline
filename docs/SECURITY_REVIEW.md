# Security review pack

One page for reviewers and programme security questionnaires. Verified against
release 7a74c27 on 2026-12-03.

## Architecture

```
Claude / ChatGPT / Gemini / scripts
        │  HTTPS (Caddy, TLS 1.2+, HSTS)
        ▼
Caddy ──► Flask app (gunicorn, 5001)          ── product UI, consent, admin
      └─► sightline-mcp (uvicorn, 8000)       ── /mcp, /oauth/*, /.well-known/*
              │  read-only SQLite (corpus, indicators)
              │  read-write only for MCP state (oauth, quota, audit)
              ▼
        Docker volumes (SQLite, FTS, backups)
```

The MCP service is a separate container. The evidence volume is mounted
writable only because SQLite WAL readers must create `-shm`; the application
opens the corpus `mode=ro` and contains no write path.

## Authentication and authorization

- OAuth 2.1 authorization code, **PKCE S256 mandatory**, rotating refresh tokens,
  single-use codes, RFC 7009 revocation that kills the whole token family.
- Metadata: `/.well-known/oauth-authorization-server` (RFC 8414) and
  `/.well-known/oauth-protected-resource` (RFC 9728).
- Dynamic client registration (RFC 7591) restricted to Claude/ChatGPT hosts and
  a static client for Google callbacks; unknown hosts rejected.
- API keys: `sk_sl_` + 32 random bytes, SHA-256 at rest, shown once, scopes,
  5 active per account, instant revocation.
- Identity never comes from tool arguments; the bearer token is the only source.

## Data handling

| Data | Stored? | Where | Retention |
|---|---|---|---|
| Conversation text | **never** | — | — |
| Draft SITREP text | **never** (only scores) | mcp_events.db | 90 days (scores) |
| Tool calls (name, args lengths/filters, counts, latency) | yes | mcp_events.db | 90 days |
| uid, OAuth client ids, hashed tokens | yes | mcp_oauth.db | until revoke/expiry |
| API key hashes | yes | mcp_oauth.db | until revoked |
| Corpus/indicators (public data) | yes | SQLite volumes | indefinite |

## Controls

- **Network**: only 80/443 public; MCP port bound to 127.0.0.1; private Docker
  network; no shell or raw-SQL exposure through tools.
- **Headers/CSP**: strict CSP on public pages (`script-src 'self'`), frame denial,
  nosniff, referrer policy.
- **Rate limiting**: per-account daily quotas (index/live/generate), 30 req/min
  burst, upstream budget breaker at 90%/100%, cached responses don't consume quota.
- **Input handling**: tool inputs are typed and validated; the MCP SDK ignores
  unknown arguments; no SQL is accepted as an argument. Retrieved text is wrapped
  as untrusted data in every response.
- **Secrets**: environment file on the host (mode 600) and GitHub Actions
  secrets; no secret in the repository. BYOK keys encrypted with a master key.
- **Supply chain**: partially pinned requirements (LangChain packages pinned; full
  lockfile planned in Faz 3), CI runs lint + ~970+ tests + build on every push,
  images built in GitHub Actions, deploys serialized by a concurrency group.
- **Backups**: nightly host backup of the corpus, indicators, MCP state and .env;
  restore procedure documented in `docs/SRE_RUNBOOK.md`.
- **Monitoring**: `/api/health` and `/mcp` 401 assertion every 15 minutes via
  GitHub Actions; failure notifies the owner.

## Known limitations (stated honestly)

- All quotas and audit data are per-account; there is no per-IP rate limit for
  OAuth-authenticated clients beyond the burst limiter.
- The static Gemini client secret is shared per installation (organisation-level);
  it can be rotated through `MCP_OAUTH_STATIC_CLIENT_SECRET`.
- No third-party penetration test yet; no bug bounty.
- Draft scoring is heuristic (`score_sitrep_draft`), not a human review.

## Contact

`security@sightlinehumanitarian.com` · `/.well-known/security.txt`

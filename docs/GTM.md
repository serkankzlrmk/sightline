# Sightline — go-to-market for the assistant connection

The product change: Sightline is no longer a content site. It is the **evidence and
SITREP layer that plugs into the AI assistant an analyst already uses**. Nobody has
to learn a new tool, install anything, or trust a chatbot's memory — they connect once
and their assistant can cite humanitarian sources.

## Positioning (one sentence)

> **Your AI assistant, with humanitarian evidence it can cite.**
> Connect Claude, ChatGPT or Gemini to Sightline and ask about a crisis; every figure
> comes back with a source you can open.

Supporting lines:

- "No new app. No API key for non-technical users. One paste in the assistant you already pay for."
- "Read-only, revocable, and it never sees your conversation."
- "Tiered sources: official figures are labelled, satellite signals are labelled, and
  nothing is invented."

## Who it is for (in order)

| Segment | Pain today | Why they connect |
|---|---|---|
| **Humanitarian analysts** (NGO, UN agency, donor) | hours reconciling ReliefWeb/FTS/HDX by hand | ask their assistant; get cited answers + a SITREP draft |
| **Programme / MEAL staff** | need country context fast, not a data course | country brief + funding gap + displacement in one question |
| **Proposal writers** | donor templates, needs figures, logframes | SMART checks, template, cited needs figures |
| **Consultants / researchers** | no institutional data access | free tier + their own assistant subscription |
| **Small national NGOs** | no analyst, no licence | free tier, one conversation at a time |

Out of scope for now: teams that need dashboards, offline use, or write access.

## The non-technical journey (what we ship, in plain words)

The `/connect` page is now a **wizard, not documentation**: four tabs (Claude, ChatGPT,
Gemini, Scripts), numbered steps, copy buttons, and a "how do I know it worked?" test
question with what a good answer looks like.

**Claude (2 minutes, zero typing except one paste)**
1. Settings → Connectors → Add custom connector
2. Paste `https://sightlinehumanitarian.com/mcp` (Copy button)
3. Sign in with Google → Allow access → done

**ChatGPT** — same three steps behind Settings → Connectors → Advanced → Developer mode.

**Gemini** — one organisation-level step: the Sightline administrator copies the client
id/secret from the admin panel once; users then just paste both fields. This is the
enterprise motion, not the default self-serve one.

**Scripts** — API key from the app (`sk_sl_…`), Bearer header, JSON-RPC.

Design rules we follow: no jargon ("OAuth" only inside the step where the assistant
actually says it), no screenshots that go stale, a single primary action per step, and a
visible answer to "what does Sightline see?".

## Objection handling (the four that actually come up)

| Objection | Answer |
|---|---|
| "Will it make things up?" | Every figure arrives with a source URL; tier labels say what is official, context, or unverified telemetry. Ask "which source supports that?" and the assistant must point at a Sightline citation. |
| "Is my data safe?" | Read-only. Sightline sees tool calls, never the conversation text. Revoke by deleting the connector. |
| "We already have ReliefWeb" | ReliefWeb is a website; this is your assistant reading ReliefWeb, FTS, HDX and DTM together and citing them inside your draft. |
| "Who pays / is it expensive?" | Free tier is enough to try it; premium is invite-only today, and you use your own assistant subscription so there is no second AI bill. |

## Channels (cheap, credible, humanitarian-first)

1. **HDX community & ReliefWeb-adjacent newsletters** — short post: "Connect Claude to
   cited humanitarian data in two minutes", with the demo prompt.
2. **Network webinars** (ICVA, ALNAP, NHWG, localisation groups) — 10-minute live demo:
   one question, one SITREP draft, sources visible.
3. **LinkedIn/YouTube 90-second demo** — screen recording of the three steps plus a
   30-second answer with citations. This single asset carries the funnel.
4. **Existing app users** — in-app banner + email: "Your assistant can now use Sightline".
5. **Partner co-marketing** — a national NGO network or a university humanitarian course
   as the first case study ("no analyst, still cited answers").
6. **Directory surfaces** — the ChatGPT connector directory when accessible to us, and
   MCP server lists; not a launch dependency.

## First 90 days (concrete)

**Days 0–30 — make the first 20 successful connections**
- Ship the wizard (done), the demo video, and three prompt cards.
- Recruit 10 analysts + 5 small NGOs by direct ask; sit with 5 of them on a call.
- Instrument: `/connect` visits, copy clicks, consent allows, first tool call, second week return.

**Days 31–60 — turn usage into proof**
- Two case studies: time saved on a SITREP draft; a proposal section with cited needs figures.
- Add the "SITREP quality harness" output as a public trust page (scored, not hidden).
- Publish a short methods note: what tier_1/2/3 mean and why it matters.

**Days 61–90 — scale what works**
- Webinar series with a partner network; publish the recording.
- Invite-only premium for teams asking for higher quotas.
- Decide on the monthly country report as a **paid add-on**, not the front door.

## Metrics that matter (not vanity)

```
connect_page_view → copy_click → consent_allow → first_tool_call → week_2_retention
```
Targets for the first quarter: 40% of copy clicks reach consent, 70% of allows make a
real query, 25% of those come back in week two. Source mix: partner > LinkedIn > search.

Tracked today: GA4 events `connect_tab` and `connect_copy` on the wizard (consent-gated),
plus server-side `mcp_events` audit rows per tool call.

## What we deliberately do not do

- No ads, no SEO content farms — the site is landing + app + connect + legal.
- No "download our app" step; the assistant is the app.
- No data science required from the user; tier labels do the explaining.
- No promises about ChatGPT directory placement (plan- and region-dependent).

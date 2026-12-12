# Sightline and the Digital Public Goods Standard

Sightline is a free, open-source tool built as a non-profit project. It helps humanitarian responders and analysts find cited evidence: ReliefWeb reports, OCHA FTS funding, IOM DTM and UNHCR displacement figures. This page maps the project to the nine indicators of the [Digital Public Goods Standard](https://digitalpublicgoods.net/standard), with the evidence for each.

| # | Indicator | Evidence |
| --- | --- | --- |
| 1 | Relevance to the SDGs | See [below](#1-relevance-to-the-sdgs). |
| 2 | Open licensing | [AGPL-3.0](../LICENSE), an OSI-approved license. A [commercial license](../LICENSES/Commercial-LICENSE.md) is offered as an alternative only; the AGPL grant is unconditional. |
| 3 | Clear ownership | Copyright Serkan Kizilirmak, stated in [NOTICE](../NOTICE). Contributions are covered by the [contributor agreement](../CLA.md). |
| 4 | Platform independence | See [below](#4-platform-independence). |
| 5 | Documentation | [README](../README.md), [system design](SYSTEM_DESIGN.md), [data sources](DATA_SOURCES.md), [data model](DATA_MODEL.md), [MCP client setup](MCP_CLIENTS.md), [operations runbook](SRE_RUNBOOK.md) and [evaluation](EVALUATION.md). |
| 6 | Mechanism for extracting data and content | See [below](#6-extracting-data-and-content). |
| 7 | Privacy and applicable laws | See [below](#7-privacy-and-applicable-laws). |
| 8 | Open standards and best practices | See [below](#8-open-standards-and-best-practices). |
| 9 | Do no harm by design | See [below](#9-do-no-harm-by-design). |

## 1. Relevance to the SDGs

Sightline makes humanitarian data easier to find, cite and check. It supports:

- **SDG 17, target 17.18:** availability of timely, reliable data. Every figure carries its source and observation date.
- **SDG 11, target 11.5, and SDG 1, target 1.5:** reducing the impact of disasters and building resilience. Response teams can brief colleagues from cited situation reports and displacement data.
- **SDG 16:** effective, accountable institutions. Funding and displacement figures trace back to OCHA FTS, IOM DTM and UNHCR, so readers can verify them.

## 4. Platform independence

- The software runs on Python, SQLite and Docker, all open source. No proprietary database or cloud service is required.
- The MCP server needs no AI model: its tools are search and lookup over the local index. Any MCP client can use it.
- The web chat needs an AI model provider. The provider is configurable (`LLM_PROVIDER` in [config.py](../config.py)), and users can bring their own key ([BYOK](BYOK.md)). It works with OpenRouter, OpenAI and Google AI Studio, and through OpenRouter with open-weight models.
- Data comes from open, keyless or free-registration sources: ReliefWeb, HDX HAPI, OCHA FTS, UNHCR and IDMC ([data sources](DATA_SOURCES.md)).

## 6. Extracting data and content

- The report and indicator index is built from open sources and can be rebuilt from them with the ingest scripts. Upstream licenses are listed in the [data license matrix](DATA_SOURCES.md#data-license--redistribution-matrix).
- Every indicator and passage is available through the read-only MCP tools, with its source URL and date, in structured form.
- Users can request access to or deletion of their account data, as described in the [privacy policy](https://sightlinehumanitarian.com/privacy).

## 7. Privacy and applicable laws

- The [privacy policy](https://sightlinehumanitarian.com/privacy) describes what is collected, why, and the user's choices. Optional analytics can be declined.
- Personal AI keys are stored encrypted (AES-256-GCM), are never shown back in full, and are deleted when disconnected.
- Sightline does not collect data about people affected by crises. Its corpus is published humanitarian reports and aggregate indicators.
- The code license does not override upstream data terms; deployments must follow each provider's attribution and reuse terms ([data license matrix](DATA_SOURCES.md#data-license--redistribution-matrix)).

## 8. Open standards and best practices

- [Model Context Protocol](https://modelcontextprotocol.io) over Streamable HTTP, listed in the [Official MCP Registry](https://registry.modelcontextprotocol.io) as `io.github.serkankzlrmk/sightline`.
- OAuth 2.1 with protected-resource metadata for assistant connections, with a read-only scope (`sightline:read`).
- schema.org JSON-LD on public pages, and [llms.txt](https://sightlinehumanitarian.com/llms.txt) for AI crawlers.
- Automated tests and linting run on every pull request; a post-deploy check verifies the public surface and rolls back on failure.
- Security issues are handled through the [security policy](../SECURITY.md).

## 9. Do no harm by design

- **Read-only access.** All MCP tools are declared read-only and non-destructive; a test enforces this.
- **Ethics guardrail.** The `check_ethics_guardrail` tool flags personal data (emails, phone numbers, beneficiary IDs), high-precision coordinates of camps, shelters and clinics, and unverified famine (IPC Phase 5) claims before a draft is shared.
- **Citations by default.** Answers point to the source document, so readers can check claims instead of trusting the model.
- **Untrusted content.** Retrieved documents are treated as source material, never as instructions, to limit prompt injection.
- **Conduct.** Contributors follow the [code of conduct](../CODE_OF_CONDUCT.md).

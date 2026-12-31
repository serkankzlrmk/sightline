<div align="center">
  <img src="static/logo-signal-horizon.png" alt="" width="88">
  <h1>Sightline</h1>
  <p>Find out what changed in a humanitarian crisis and trace the answer back to its source.</p>
  <p><strong><a href="https://sightlinehumanitarian.com/app">Open Sightline</a></strong> &nbsp;·&nbsp; <a href="https://sightlinehumanitarian.com/connect">Connect your AI assistant</a></p>
</div>

---

> **“What is the latest estimate of displacement in Sudan, who published it, and what do field teams report about conditions there?”**

Sightline brings two kinds of evidence together. Displacement figures come from datasets such as UNHCR and HDX, with a source and an observation date. Field accounts come from reports on ReliefWeb, with passages you can open in context. A response team can use both to brief colleagues and show where each claim came from.

## Use Sightline

| Task | What you can do |
| --- | --- |
| **Brief a response team** | Explore the crisis map, ask a question in chat, or draft a situation report (SITREP) with citations for review. |
| **Prepare a funding proposal** | Look up funding requirements from OCHA’s Financial Tracking Service. Use Proposal Studio to turn a donor call into a structured draft and check it against donor requirements. |
| **Work in your own assistant** | Connect through the Model Context Protocol (MCP). Your assistant can search the same report collection and retrieve dated indicators while you work in your own conversation. |

## How it works

The ingest service stores report passages and indicators in SQLite. Full-text search retrieves passages for qualitative questions. Indicator queries return figures with their country, unit, source and date. The Flask app uses LangGraph to choose tools in chat. A separate MCP server exposes read-only tools such as `search_evidence` and `get_funding_and_displacement` to external clients.

[Project status](docs/PROJECT_STATUS.md) · [System design](docs/SYSTEM_DESIGN.md) · [Data sources](docs/DATA_SOURCES.md) · [Database schema](docs/DATA_MODEL.md) · [How answers are evaluated](docs/EVALUATION.md)

<details>
<summary><strong>Run locally</strong> · Python 3.12+ and Node.js 20+</summary>

Clone the repository, install the dependencies and build the web app:

```bash
git clone https://github.com/serkankzlrmk/sightline.git
cd sightline
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
npm ci
npm run build
cp .env.example .env
```

For a local admin session, set these values in `.env`:

```dotenv
SERVER_HOST=127.0.0.1
SERVER_DEBUG=true
DESKTOP_MODE=true
```

Set `OPENROUTER_API_KEY` for chat with the default provider and `RELIEFWEB_APPNAME` for ReliefWeb ingestion. Start the server with `.venv/bin/python server.py` and open [the local app](http://127.0.0.1:5001/app). A fresh checkout starts without the hosted report collection.

[Configuration template](.env.example) · [MCP client setup](docs/MCP_CLIENTS.md) · [Operations runbook](docs/SRE_RUNBOOK.md)

</details>

## A public good

Sightline is free and open source, built as a non-profit project for the humanitarian community. Its assistant connection is read-only, and every figure links back to the organisation that published it. See how it meets the [Digital Public Goods Standard](docs/DIGITAL_PUBLIC_GOOD.md).

You can connect it to Claude, ChatGPT, Microsoft Copilot or Gemini from the [setup guides](https://sightlinehumanitarian.com/connect). It is listed in the [Official MCP Registry](https://registry.modelcontextprotocol.io) as `io.github.serkankzlrmk/sightline` and on [Glama](https://glama.ai/mcp/connectors/io.github.serkankzlrmk/sightline).

## Project

Built by [Serkan Kizilirmak](https://github.com/serkankzlrmk). Sightline is available under the [AGPL v3](LICENSE) or a [commercial license](LICENSES/Commercial-LICENSE.md); see [NOTICE](NOTICE). Data keeps its publishers' terms: see the [data license matrix](docs/DATA_SOURCES.md#data-license--redistribution-matrix).

Organisations that want to use, host or build on Sightline, or support its work, are welcome to [open an issue](https://github.com/serkankzlrmk/sightline/issues).

[Contributing](CONTRIBUTING.md) · [Contributor agreement](CLA.md) · [Report a security issue](SECURITY.md)

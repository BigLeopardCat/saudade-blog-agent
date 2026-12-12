<div align="center">

# Saudade Blog Agent v2

**English** · [简体中文](README.zh-CN.md)

[![v2 Python CI](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/v2-ci.yml/badge.svg?branch=main)](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/v2-ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat&logo=python&logoColor=white)](pyproject.toml)
[![Code license: MIT](https://img.shields.io/badge/code-MIT-64748B?style=flat)](LICENSE)

[![Live demo](https://img.shields.io/badge/-Live_demo-7C3AED?style=for-the-badge)](https://saudade.site/)
[![Architecture ADR-0040](https://img.shields.io/badge/-ADR--0040-4F46E5?style=for-the-badge)](docs/adr/adr-0040-v2-architecture.md)
[![v2 Benchmark Report](https://img.shields.io/badge/-Eval_45%2F45-059669?style=for-the-badge)](docs/v2/eval-report-v2.md)

</div>

A clean, production-oriented **LangGraph v2** blog assistant (**泠月喵 / Lingyue**), paired with a Live2D chat widget and a unified **Rust BFF** ([Saudade-Blog](https://github.com/BigLeopardCat/Saudade-Blog)).

- **Visitors**: natural navigation, site Q&A, Hybrid RAG article search & section-level deep reading, and direct browser actions (`page_action`).
- **Signed-in Users**: personal inbox, favorites/likes/comments history, and one-step idempotent actions.
- **Admins**: consolidated blog management (`admin_overview`, `admin_list`, articles, moderation, taxonomy, announcements, todos, accounts) + optional scheduled tasks and standalone **MCP Servers** (ESP32 IoT showcase).

---

## Architecture (v2)

Built strictly on **textbook native LangGraph** (`StateGraph` 3-node topology + `AsyncPostgresSaver` + native parallel `ToolNode` + native `interrupt()` / `Command(resume=...)`), eliminating custom middleware stacks and dynamic tool menus:

```mermaid
flowchart LR
    Widget["Live2D Widget (/api/v1/chat/*)"] --> RustBFF["Rust BFF (/api/v1/* + Idempotency-Key + RBAC)"]
    RustBFF -->|"POST /v2/chat/stream & /approval (SSE)"| API["FastAPI v2 Router"]
    API --> Graph["LangGraph 3-Node StateGraph"]
    subgraph Graph ["Native LangGraph Core (agent/v2/)"]
        Agent["agent node (Static Role Prompt Prefix + KV Cache)"]
        Tools["ToolNode (Tier 0 Reads + Tier 1 Idempotent Writes, Parallel)"]
        Approval["approval node (Tier 2 interrupt() -> Confirmation Card)"]
        Agent -->|"Tier 0 / Tier 1"| Tools --> Agent
        Agent -->|"Tier 2 High Risk"| Approval
        Approval -->|"approve"| Tools
        Approval -->|"reject + feedback"| Agent
    end
    Graph <-->|"AsyncPostgresSaver"| PG[(Agent PostgreSQL)]
    Tools -->|"Unified REST"| RustBFF
    Tools -->|"BM25 + pgvector (RRF)"| RAG["Hybrid RAG + HMAC Webhook Sync"]
    Tools -.->|"JSON-RPC 2.0 stdio"| MCP["Standalone MCP Server (mcp_servers/iot/)"]
```

### Three-Tier Risk-Based HITL

| Tier | Policy | Examples | Behavior |
| :--- | :--- | :--- | :--- |
| **Tier 0** | Read-only & transient UI | `search_articles`, `read_article`, `browse_site`, `page_action` | Parallel execution, zero popups |
| **Tier 1** | Low-risk reversible writes | Favorite/unfavorite, mark read, single todo create/complete, single-article pin/tags, new tag/category | Immediate execution with `Idempotency-Key` & receipt |
| **Tier 2** | High-risk / irreversible / batch > 1 | Delete articles, bulk edits (`len > 1`), public broadcast/publish, account freeze/mute/role, moderation, unknown MCP tools (fail-closed) | Native `interrupt()` confirmation card before any write |

---

## v0.3 Production Baseline vs. v2 Measured Benchmark

Both runs evaluated on the **same model (`deepseek-v4.1-flash`)** — comparing 3,685 real v0.3 production traces ([baseline-v0.3.md](docs/v2/baseline-v0.3.md)) against our 45-case golden evaluation suite ([eval/v2/cases.jsonl](eval/v2/cases.jsonl)):

| Metric | v0.3 Production (3,685 sessions) | v2 Benchmark (45 golden cases) | Delta |
| :--- | :---: | :---: | :--- |
| **Core agent codebase** | 18,152 LoC (`runtime` + `domains`, 11 middlewares) | **~3,100 LoC (`agent/v2/`)** | **~-83%** |
| **Pass rate** | Interrupted by `reply_withdrawn` / `tool_skipped` | **45 / 45 (100.0%)** | Visitor 12/12 · RAG 12/12 · Admin HITL 12/12 · Security 9/9 |
| **Bound tools per LLM call** | Avg 28.3 / Max 52 (150 registered) | **Avg 7.8 / Max 15** (0–15 per role) | **-72.5%**, static prefix preserves KV Prompt Cache |
| **`load_*` loader wasted turns** | **57.8%** of tool sessions | **0 (0%)** | Eliminated completely |
| **Tool-trace E2E latency** | Avg **11.79s** (P50 10.28s / P90 17.67s) | Avg **7.46s** (P50 7.36s / P90 9.99s) | **-36.7%** faster |

### Hybrid RAG Single-Track Ablation (`eval/v2/rag_eval.py`)

Measured directly on the live production corpus (`bge-small-zh-v1.5-q8_0` + `bm25s` + PostgreSQL `pgvector`, 18 exact/paraphrase/multi-doc/negative cases):

| Retriever | Hit@1 | Hit@3 | Recall@5 | MRR@10 | NDCG@5 | Negative Rejection | P50 / P95 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `bm25` | 85.7% | 85.7% | 92.9% | 0.8816 | 0.8790 | 0.0% | 79.9 / 99.2 |
| `vector` | 85.7% | 92.9% | 100.0% | 0.9107 | 0.9272 | 0.0% | 136.2 / 169.6 |
| `hybrid` (RRF) | 85.7% | 92.9% | 100.0% | 0.9071 | 0.9298 | 0.0% | 192.3 / 242.8 |
| **`hybrid_gated` (prod)** | **85.7%** | **92.9%** | **100.0%** | **0.9071** | **0.9298** | **100.0%** | **190.6 / 224.6** |

---

## 5-Minute Quickstart

Requires **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/):

```sh
git clone https://github.com/BigLeopardCat/saudade-blog-agent.git
cd saudade-blog-agent
uv sync --locked --group dev

# 1. Run offline contract tests, ASGI smoke & link checks (no API key needed)
uv run --frozen pytest -q tests/v2 tests/test_docs_links.py

# 2. Strict static quality gates (C901<=12, PLR0915<=50, mypy --strict)
uv run --frozen ruff check --select E,F,I,W,B,UP,SIM,ASYNC,C901,PLR0915 \
  --config 'lint.mccabe.max-complexity=12' --config 'lint.pylint.max-statements=50' \
  agent/v2 mcp_servers eval/v2 tests/v2
uv run --frozen mypy --strict --explicit-package-bases --ignore-missing-imports agent/v2 mcp_servers eval/v2

# 3. Start the v2 ASGI server
cp .env.example .env  # configure LLM_* and AGENT_ASSERTION_SECRET
uv run uvicorn agent.main:app --host 127.0.0.1 --port 8010
```

Run the 45-case end-to-end golden evaluation or single-track RAG retrieval ablation:

```sh
uv run python -m eval.v2.run --concurrency 6 --report-md docs/v2/eval-report-v2.md
uv run python -m eval.v2.rag_eval --report-md docs/v2/rag-ablation.md
```

---

## Pluggable MCP Server Example (ESP32 IoT)

External showcase capabilities live cleanly outside the core graph under [mcp_servers/iot/](mcp_servers/iot/README.md) via standard JSON-RPC 2.0 stdio transport (`iot_list_devices`, `iot_device_telemetry`, `iot_oled_display`, `iot_send_command`), auto-mounted into `V2Runtime` when `IOT_ENABLED=1` and also usable directly in Claude Desktop / Cursor:

```json
{
  "mcpServers": {
    "saudade-iot": {
      "command": "python3",
      "args": ["-m", "mcp_servers.iot.server"],
      "env": {
        "DEVICE_SERVICE_URL": "http://127.0.0.1:3000/api/device-gateway",
        "IOT_DELEGATION_TOKEN": "<scoped-jwt>"
      }
    }
  }
}
```

Hardware control calls (`iot_send_command`) and any unknown external MCP tools default **fail-closed** to **Tier 2 HITL** via [agent/v2/policy.py](agent/v2/policy.py). See [agent/v2/extensions/iot_mcp.py](agent/v2/extensions/iot_mcp.py) and [agent/v2/extensions/mcp_client.py](agent/v2/extensions/mcp_client.py) to mount any stdio MCP server into the v2 runtime.

---

## Documentation

- [Documentation Index](docs/README.md) · [Architecture ADR-0040](docs/adr/adr-0040-v2-architecture.md) · [PRD v2](docs/v2/prd.md)
- [Engineering Standards](docs/v2/engineering-standards.md) · [Code Reading Guide](docs/code-reading.md)
- [Unified `/api/v1/` Contract](docs/v2/api-v1-contract.md) · [Staging Cutover & Rollback Checklist](docs/cutover-checklist.md)
- [Live2D Chat Widget](frontend/README.md) (MIT code; character assets under [CC BY-NC-SA 4.0](frontend/ASSETS-LICENSE.md))

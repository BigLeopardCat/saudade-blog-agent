<div align="center">

# Saudade Blog Agent v2

**English** · [简体中文](README.zh-CN.md)

[![v2 Python CI](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/v2-ci.yml/badge.svg?branch=main)](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/v2-ci.yml)
[![Eval Gate](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/eval.yml/badge.svg?branch=main)](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/eval.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat&logo=python&logoColor=white)](pyproject.toml)
[![Code license: MIT](https://img.shields.io/badge/code-MIT-64748B?style=flat)](LICENSE)

[![Live demo](https://img.shields.io/badge/-Live_demo-7C3AED?style=for-the-badge)](https://saudade.site/)
[![Architecture ADR-0040](https://img.shields.io/badge/-ADR--0040-4F46E5?style=for-the-badge)](docs/adr/adr-0040-v2-architecture.md)
[![Wiki tutorials](https://img.shields.io/badge/-Wiki_Tutorials-0D9488?style=for-the-badge)](https://github.com/BigLeopardCat/saudade-blog-agent/wiki)
[![Golden Eval 52/52](https://img.shields.io/badge/-Eval_52%2F52-059669?style=for-the-badge)](docs/v2/eval-report-v2.md)

</div>

A pragmatic, production-hardened **native LangGraph v2** AI assistant (**泠月喵 / Lingyue**) for self-hosted blogs, paired with a Live2D chat widget and a unified **Rust BFF** ([Saudade-Blog](https://github.com/BigLeopardCat/Saudade-Blog)).

- **Visitors (4 tools)**: natural conversation, site navigation, Hybrid RAG (`bm25s` + `pgvector` RRF) article search & section-level deep reading, and instant browser actions (`page_action`).
- **Signed-in Users (7 tools)**: personal inbox, favorites/guestbook history, and idempotent one-step actions (`my_action`).
- **Administrators (19 core tools + optional extensions)**: site overview, host diagnostics & traffic/user reports, article lifecycle & draft writing/polishing (`admin_edit_article`), gallery & album curation (`admin_manage_gallery`), comment/guestbook moderation, taxonomy, announcements, todos, accounts, plus pluggable **DBOS background scheduling** (`manage_schedule`) and a standalone **IoT MCP Server** (`mcp_servers/iot/`).

---

## Architecture (v2)

Built strictly on **textbook native LangGraph** (`StateGraph` 3-node topology + `AsyncPostgresSaver` + native parallel `ToolNode` + native `interrupt()` / `Command(resume=...)`), with zero custom middleware stacks and zero dynamic `load_*` loader menus:

```mermaid
flowchart LR
    Widget["Live2D Widget (/api/v1/chat/*)"] --> RustBFF["Rust BFF (/api/v1/* + Idempotency-Key + RBAC)"]
    RustBFF -->|"POST /v2/chat/stream & /approval (SSE)"| API["FastAPI v2 Router + Slot Pool"]
    API --> Graph["LangGraph 3-Node StateGraph"]
    subgraph Graph ["Native LangGraph Core (agent/v2/)"]
        Agent["agent node (Static Role Prompt Prefix + Stride Window -> KV Cache)"]
        Tools["ToolNode (Tier 0 Reads + Tier 1 Idempotent Writes, Parallel)"]
        Approval["approval node (Tier 2 interrupt() -> Chinese Confirmation Card)"]
        Agent -->|"Tier 0 / Tier 1"| Tools --> Agent
        Agent -->|"Tier 2 High Risk"| Approval
        Approval -->|"approve"| Tools
        Approval -->|"reject + feedback"| Agent
    end
    Graph <-->|"AsyncPostgresSaver"| PG[("Agent PostgreSQL")]
    Tools -->|"Unified REST + Scoped Delegation"| RustBFF
    Tools -->|"BM25 + pgvector (RRF)"| RAG["Hybrid RAG + HMAC Webhook Sync"]
    Tools -.->|"JSON-RPC 2.0 stdio"| MCP["Standalone MCP Server (mcp_servers/iot/)"]
    Tools -.->|"DBOSClient"| DBOS["DBOS Scheduler Worker (agent/scheduling/)"]
    API -.->|"Non-blocking Sanitized JSONL"| Trace["SLO Trace & Daily Digest"]
```

### Three-Tier Risk-Based HITL (`agent/v2/policy.py`)

| Tier | Policy | Examples | Behavior |
| :--- | :--- | :--- | :--- |
| **Tier 0** | Read-only & transient UI | `search_articles`, `read_article`, `browse_site`, `page_action`, `admin_overview`, `admin_list` (incl. `gallery`), `admin_diagnostics`, `admin_report`, `manage_schedule(list)` | Parallel execution, zero popups |
| **Tier 1** | Low-risk reversible writes | Favorites, mark read, single todo create/complete/reschedule, single-article pin/tags, new category/tag, new gallery folder, single image move/rename/cover | Immediate execution with deterministic `Idempotency-Key` |
| **Tier 2** | Destructive / batch > 1 / public broadcast / content writes / permissions / scheduled / external | Delete articles/images/folders, bulk ops (`len > 1`), `admin_edit_article` (create draft / update body), publish/unpublish, moderation, announcements, account freeze/mute/role, `manage_schedule` writes, `iot_send_command`, unknown MCP tools (fail-closed) | Native `interrupt()` structured confirmation card before any write |

---

## v0.3 Production Baseline vs. v2 Measured Results

Evaluated on the **same model (`deepseek-v4.1-flash`)**, comparing 3,685 real v0.3 production sessions ([baseline-v0.3.md](docs/v2/baseline-v0.3.md)) against the expanded **52-case golden suite** ([eval/v2/cases.jsonl](eval/v2/cases.jsonl)):

| Metric | v0.3 Production (3,685 sessions) | v2 Live Baseline (52 golden cases) | Improvement |
| :--- | :---: | :---: | :--- |
| **Core agent codebase** | 18,152 LoC (11 middlewares + 30 domains) | **~3,600 LoC (`agent/v2/` + `scheduling/`)** | **~-80%** |
| **Golden pass rate** | Interrupted by `reply_withdrawn` / `tool_skipped` | **52 / 52 (100.0%)** | Visitor 14/14 · RAG 12/12 · Admin 16/16 · Security 10/10 |
| **Bound tools per LLM call** | Avg 28.3 / Max 52 (150 registered) | **Avg 9.1 / Max 19** (+ optional extensions) | Static prefix preserves **KV Prompt Cache** |
| **`load_*` wasted turns** | **57.8%** of tool sessions | **0 (0%)** | Eliminated completely |
| **TTFT / E2E latency** | E2E Avg **9.44s** (P50 8.09s / P90 16.05s) | TTFT P50 **2.41s** · E2E Avg **6.43s** (P50 **5.79s** / P90 **10.41s**) | **-31.9%** faster overall |

- **Observability & SLOs**: Every turn writes sanitized metrics to `v2-traces.jsonl`, aggregated daily by `scripts/ops/trace_slo_report.py` and gated for release via `scripts/ops/v1_readiness_check.py` (see [v1-release-checklist.md](docs/v2/v1-release-checklist.md)).
- **Single-track Hybrid RAG evaluation**: 36-case exact/paraphrase/multi-doc/hard-negative suite in [eval/v2/rag_cases.jsonl](eval/v2/rag_cases.jsonl) (`bm25` / `vector` / `hybrid` / `hybrid_gated` RRF ablation).
- **Cross-repo E2E contract gate**: `scripts/ci/chat_stack.py` runs 8 end-to-end contracts against the real Rust binary and disposable PostgreSQL 16.

---

## 5-Minute Quickstart

Requires **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/):

```sh
git clone https://github.com/BigLeopardCat/saudade-blog-agent.git
cd saudade-blog-agent
uv sync --locked --group dev

# 1. Offline unit/contract tests & documentation link checks (no API key required)
uv run --frozen pytest -q tests/v2 tests/test_docs_links.py

# 2. Strict static quality gates (C901<=12, PLR0915<=50, mypy --strict)
uv run --frozen ruff check --select E,F,I,W,B,UP,SIM,ASYNC,C901,PLR0915 \
  --config 'lint.mccabe.max-complexity=12' --config 'lint.pylint.max-statements=50' \
  agent/v2 agent/scheduling mcp_servers eval/v2 tests/v2
uv run --frozen mypy --strict --explicit-package-bases --ignore-missing-imports \
  agent/v2 agent/scheduling mcp_servers eval/v2

# 3. Start the v2 ASGI server
cp .env.example .env  # configure LLM_* and AGENT_ASSERTION_SECRET
uv run uvicorn agent.main:app --host 127.0.0.1 --port 8010

# 4. Optional: start the DBOS background scheduler worker (requires SCHEDULING_ENABLED=true & PostgreSQL DSN)
uv run python -m agent.scheduling.worker
```

Run live evaluations or generate an SLO digest:

```sh
uv run python -m eval.v2.run --concurrency 6 --report-md docs/v2/eval-report-v2.md
uv run python -m eval.v2.rag_eval --report-md docs/v2/rag-ablation.md
uv run python scripts/ops/trace_slo_report.py --days 7
```

---

## Pluggable Extensions

1. **DBOS Background Scheduler (`agent/scheduling/`)**: Opt-in via `SCHEDULING_ENABLED=true` + dedicated `saudade-scheduler` worker. Persists cron schedules (`Asia/Shanghai`, >= 5 min interval) in PostgreSQL `saudade_automations`, runs read-only site digests & reminders with 30-day `Scope::Background` delegation tokens (`0600` file store), and delivers idempotent in-app notifications via `/api/protected/automation-results`. See [docs/scheduling.md](docs/scheduling.md).
2. **Standalone IoT MCP Server (`mcp_servers/iot/`)**: Standard JSON-RPC 2.0 stdio MCP server (`iot_list_devices`, `iot_device_telemetry`, `iot_oled_display`, `iot_send_command`), mounted when `IOT_ENABLED=true` and usable directly in Claude Desktop / Cursor. Unknown MCP tools default **fail-closed** to Tier 2 HITL. See [mcp_servers/iot/README.md](mcp_servers/iot/README.md).

---

## Documentation & Community

- **Core Guides**: [Documentation Index](docs/README.md) · [Architecture ADR-0040](docs/adr/adr-0040-v2-architecture.md) · [PRD v2](docs/v2/prd.md) · [Wiki Tutorials (中文)](https://github.com/BigLeopardCat/saudade-blog-agent/wiki)
- **Engineering & Operations**: [Code Reading Guide](docs/code-reading.md) · [Engineering Standards](docs/v2/engineering-standards.md) · [DBOS Scheduling](docs/scheduling.md) · [v1.0 Release Checklist](docs/v2/v1-release-checklist.md) · [Cutover & Rollback](docs/cutover-checklist.md)
- **Widget & Host**: [Live2D Chat Widget](frontend/README.md) (MIT code; art under [CC BY-NC-SA 4.0](frontend/ASSETS-LICENSE.md)) · [Saudade-Blog Host](https://github.com/BigLeopardCat/Saudade-Blog)
- **Contribute**: [CONTRIBUTING.md](CONTRIBUTING.md) · [ROADMAP.md](ROADMAP.md) · [CHANGELOG.md](CHANGELOG.md) · [SECURITY.md](SECURITY.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

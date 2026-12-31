<div align="center">

# Saudade Blog Agent

**English** · [简体中文](README.zh-CN.md)

[![CI](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat&logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-64748B?style=flat)](LICENSE)

[Live Demo](https://saudade.site/) · [Docs](docs/README.md) · [Architecture (ADR-0041)](docs/adr/adr-0041-v2.1-runtime-convergence.md) · [Eval Report](docs/v2/eval-report-v2.md) · [Wiki](https://github.com/BigLeopardCat/saudade-blog-agent/wiki)

</div>

A production **LangGraph v2.1** AI Agent runtime powering [saudade.site](https://saudade.site/) — paired with a Live2D chat widget, a unified **Rust/Axum host gateway** ([Saudade-Blog](https://github.com/BigLeopardCat/Saudade-Blog)), an Outbox-driven **Hybrid RAG** pipeline, and an **OAuth 2.1 MCP Server** that turns external clients (such as mobile/web Gemini) into a guarded blog operator.

- **Visitors (4 tools)**: natural conversation, multimodal image input, IP location/weather awareness, Hybrid RAG (`PostgreSQL tsvector` + `pgvector` RRF + dual-signal relevance gate) article search & section-level reading, business playbook (`kb`), and instant browser actions (`page_action`).
- **Signed-in Users (11 tools)**: personal inbox, favorites, guestbook & fishing activity, idempotent self-service actions (`my_action`), HITL-guarded bulk notification/message deletion, support tickets (`my_support`), and async operator escalation (`request_operator_decision`).
- **Administrators (29 core tools + extensions)**: site overview, host diagnostics & reports, article drafting/editing, talks, gallery & album management, two-stage AI image generation, moderation & comment replies, taxonomy, announcements, todos, accounts, **Autonomous Steward ops**, **DBOS background scheduling**, **0-token `HealthWatchdog`**, and **IoT MCP** (`mcp_servers/iot/`).
- **External MCP Clients (up to 32 blog operator tools across `read_only` / `standard` / `full`)**: Streamable HTTP `/mcp` with standard **OAuth 2.1 Discovery & PKCE** and single-use signed multipart gallery upload tickets (`/mcp/uploads/*`), exposing guarded blog operations, content health audits, and daily SLO digests.

---

## Architecture (v2.1)

Built on **native LangGraph (`create_agent`)** + **ADR-0041 async Run state machine** — eliminating v0.3's 11-layer custom middleware stack and 30 dynamic `load_*` tool loaders:

```mermaid
flowchart LR
    Widget["Live2D Widget (/api/v1/chat/runs)"] --> RustBFF["Rust Host Gateway (/api/v1/* + RBAC + Idempotency)"]
    Gemini["Gemini / MCP Clients"] -->|"OAuth 2.1 PKCE + Streamable HTTP /mcp"| BlogMCP["Blog Operator MCP Server (14/27/32 tools)"]
    BlogMCP -->|"Short-lived Scoped Delegation"| RustBFF
    RustBFF -->|"POST /v1/threads/{id}/runs (202) & Resumable SSE"| Runs["FastAPI Run Runtime + PostgresRunStore"]
    Runs --> Graph["LangGraph Agent Core (agent/v2/)"]
    subgraph Graph ["Native LangGraph Core"]
        Agent["agent (Static Role Menu + Prefix-Stable Window -> KV Cache)"]
        Tools["ToolNode (Tier 0 Reads + Tier 1 Idempotent Writes, Parallel)"]
        Approval["HITL interrupt() -> Structured Confirmation Card"]
        Agent -->|"Tier 0 / Tier 1"| Tools --> Agent
        Agent -->|"Tier 2 High Risk"| Approval
        Approval -->|"approve (Command resume)"| Tools
        Approval -->|"reject + feedback"| Agent
    end
    Graph <-->|"AsyncPostgresSaver + Run Events"| PG[("Agent PostgreSQL + pgvector")]
    RustBFF -->|"Outbox Events Cursor"| RagWorker["Incremental RAG Worker (bge-small-zh-q8)"] --> PG
    Tools -->|"PG tsvector + pgvector RRF + Gate"| PG
    Tools -.->|"JSON-RPC 2.0 stdio"| IoTMCP["IoT MCP Server (4 tools)"]
    Runs -.->|"Async Settle + JSONL / OTel Trace"| Obs["SLO Digest & 0-Token HealthWatchdog"]
```

### Key Engineering Pillars

- **KV-Cache-First Context & Observation Masking**: role-scoped static tool menus (0 `load_*` calls), fixed system prefix with dynamic tail context, stride-hysteresis **Observation Masking** (folding stale `ToolMessage` payloads in 2-turn buckets without breaking prompt prefixes), token-triggered `SummarizationMiddleware`, read-tool loop deduplication, and automatic dangling `tool_call` repair.
- **Decoupled Run & Resumable SSE (ADR-0041)**: `POST /runs` returns `202 Accepted` with `(thread_id, client_turn_id)` idempotency and single-active-run lock; ordered events persist in `agent_run_event` for lossless `Last-Event-ID` reconnect replay.
- **Fail-Closed Write Governance, Red-Team Defenses & Model Failover**: short-lived `delegation_token` kept strictly in transient `RunContext` (never serialized into checkpoints), 3-tier risk classification (`agent/v2/policy.py`), native `interrupt()` / `Command(resume=...)` for Tier 2 writes, tiered secret/PII redaction (`agent/v2/redaction.py`) with AI-unreadable private notifications, optimistic version checks, PostgreSQL idempotency ledger (`agent_write_idem`), a 28-case **Red-Team adversarial eval suite** (`eval/v2/redteam_cases.jsonl` + offline compromised-LLM tests), and transient/quota **LLM failover middleware** (`agent/v2/fallback.py` on `402/408/429/5xx`/timeouts with OTel telemetry).
- **Incremental Outbox Single-Track Hybrid RAG & Drift Flywheel**: `DomainEventClient` consumes Rust Outbox cursors (`agent_event_cursor`) into PostgreSQL `article_chunk` (`tsvector` A/C title boost + `pgvector` `bge-small-zh-v1.5-q8_0`); queries run single-SQL RRF with v2.2 Pareto-calibrated dual-signal gating (**86.0%** Hit@1, **94.0%** Hit@3, **0.9040** MRR@10, **80.0%** negative rejection across 60 cases / 35 articles, P50 **54.5ms**), and the chat widget renders clickable verified source citation chips. Paired with `--offline` deterministic benchmarks, `--check-drift` live corpus drift checks, `scripts/eval/harvest_rag_misses.py`, `scripts/ops/harvest_badcases.py`, and optional Langfuse cloud tracing.

---

## Measured Results (`deepseek-v4.1-flash`)

Comparing **v0.3 production baseline** (3,685 sessions, [baseline-v0.3.md](docs/v2/baseline-v0.3.md)) against **v2.1 measured production SLOs** (14 days, 82 turns) and **60-case golden evaluation** ([eval-report-v2.md](docs/v2/eval-report-v2.md)):

| Metric | v0.3 Production (3,685 sessions) | v2.1 Live Production (14d / 82 turns) | v2.1 60-Case Golden Eval |
| :--- | :---: | :---: | :---: |
| **`load_*` wasted turns** | 57.8% of tool sessions | **0 (0%)** | **0 (0%)** |
| **LLM rounds / turn** | Avg 2.17 / Max 9 | **Avg 1.40 / P95 3.0** | Avg 2.05 / P90 2.0 |
| **TTFT / First Event (P50)** | 2.88s | **2.45s** (chat) / **2.78s** (all) | **2.10s** |
| **E2E Latency (P50 / P90)** | 8.09s / 16.05s | **5.00s (-38.2%)** / 12.45s | **5.04s / 6.89s (-57.1%)** |
| **Reliability & Faithfulness** | Frequent `reply_withdrawn` / `tool_skipped` | **100% non-error (82/82) · 47/47 tools (100%)** | **60/60 (100.0%) · 100% link grounding (0 hallucinations)** |
| **Prompt KV Cache Hit Rate** | Unstable (dynamic menus) | **73.5% total · 93.0% multi-turn median (99.1% peak)** | — |

**v2.2 60-Case Live Single-Track PostgreSQL `article_chunk` RAG Ablation (all 35 articles / 432 chunks — see [v2.2 RAG Baseline](docs/v2/rag-baseline-v2.2.md))**:

| Mode | Hit@1 | Hit@3 | Recall@5 | MRR@10 | NDCG@5 | Negative Rejection | P50 (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `lexical` (PG `tsvector` + title weight) | 78.0% | 88.0% | 84.5% | 0.8447 | 0.8054 | 0.0% | 26.1 |
| `vector` (`pgvector` `bge-q8`) | 82.0% | 88.0% | 82.3% | 0.8687 | 0.8039 | 0.0% | 35.2 |
| **`hybrid` (single-SQL RRF)** | **86.0%** | **94.0%** | **87.0%** | **0.9090** | **0.8454** | 0.0% | **54.5** |
| **`hybrid_gated` (v2.2 Pareto gate `0.62/0.80/0.52`)** | **86.0%** | **94.0%** | **81.7%** | **0.9040** | **0.8184** | **80.0%** | **54.5** |

---

## Quickstart

Requires **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/):

```sh
git clone https://github.com/BigLeopardCat/saudade-blog-agent.git
cd saudade-blog-agent
uv sync --locked --group dev

# 1. Offline unit/contract tests & doc link checks (no API key needed)
uv run --frozen pytest -q tests/v2 tests/test_docs_links.py

# 2. Static quality gates (Ruff C901<=12, PLR0915<=50, mypy --strict)
uv run --frozen ruff check --select E,F,I,W,B,UP,SIM,ASYNC,C901,PLR0915 \
  --config 'lint.mccabe.max-complexity=12' --config 'lint.pylint.max-statements=50' \
  agent/v2 agent/scheduling mcp_servers eval/v2 tests/v2
uv run --frozen mypy --strict --explicit-package-bases --ignore-missing-imports \
  agent/v2 agent/scheduling mcp_servers eval/v2

# 3. Run ASGI service
cp .env.example .env
uv run uvicorn agent.main:app --host 127.0.0.1 --port 8010
```

Run golden evaluations, Red-Team adversarial security tests, cross-model cost/latency/quality matrices, RAG Pareto sweeps, or the production Badcase Flywheel:

```sh
uv run python -m eval.v2.run --concurrency 4 --report-md docs/v2/eval-report-v2.md
uv run python -m eval.v2.run --suite redteam --concurrency 4 --report-md docs/v2/redteam-eval-report.md
uv run python -m eval.v2.matrix --suite golden --models opencode:deepseek-v4.1-flash deepseek:deepseek-flash --report-md docs/v2/model-matrix.md
uv run python -m eval.v2.rag_eval --offline
uv run python -m eval.v2.rag_eval --check-drift
uv run python -m eval.v2.rag_eval --sweep
uv run python scripts/eval/harvest_rag_misses.py --report-md /tmp/rag-misses.md
uv run python scripts/ops/trace_slo_report.py --days 14
uv run python scripts/ops/harvest_badcases.py --days 14 --emit-candidates /tmp/candidates.jsonl
```

---

## Documentation

- **Architecture & Evaluation**: [Docs Index](docs/README.md) · [ADR-0040](docs/adr/adr-0040-v2-architecture.md) · [ADR-0041](docs/adr/adr-0041-v2.1-runtime-convergence.md) · [Eval Report](docs/v2/eval-report-v2.md) · [v2.2 RAG Baseline](docs/v2/rag-baseline-v2.2.md) · [RAG Design](docs/rag-design.md)
- **Engineering & Operations**: [Code Reading](docs/code-reading.md) · [Identity & Permissions](docs/identity-and-permissions.md) · [External MCP & OAuth 2.1](docs/mcp-integration.md) · [Scheduling](docs/scheduling.md) · [Deployment](docs/deployment.md) · [Runbooks](docs/runbooks/release-and-rollback.md)
- **Widget & Companion Host**: [Live2D Widget](frontend/README.md) (MIT code; art under [CC BY-NC-SA 4.0](frontend/ASSETS-LICENSE.md)) · [Saudade-Blog](https://github.com/BigLeopardCat/Saudade-Blog) · [IoT MCP Server](mcp_servers/iot/README.md)
- **Community**: [CONTRIBUTING.md](CONTRIBUTING.md) · [ROADMAP.md](ROADMAP.md) · [CHANGELOG.md](CHANGELOG.md) · [SECURITY.md](SECURITY.md)

<div align="center">

# Saudade Blog Agent

**Production LangGraph AI Agent Runtime, Single-Track Hybrid RAG & OAuth 2.1 MCP Operator Platform**

Static Role Menus · Resumable Async Runs · Fail-Closed HITL · Single-Track `pgvector` RAG · OAuth 2.1 MCP

**English** · [简体中文](README.zh-CN.md)

[![CI](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat&logo=python&logoColor=white)](pyproject.toml)
[![LangGraph](https://img.shields.io/badge/Runtime-LangGraph_v2.2-10B981?style=flat)](docs/adr/adr-0041-v2.1-runtime-convergence.md)
[![MCP · OAuth 2.1](https://img.shields.io/badge/MCP-OAuth_2.1_PKCE-8B5CF6?style=flat)](docs/mcp-integration.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-64748B?style=flat)](LICENSE)

[Live Demo](https://saudade.site/) · [Architecture](#architecture) · [Benchmarks](#measured-results) · [Quick Start](#quick-start) · [Docs](docs/README.md) · [Blog Host Repo](https://github.com/BigLeopardCat/Saudade-Blog)

</div>

---

## Preview

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/assets/readme/lingyue-chat-en.jpg" alt="Lingyue Chat Workspace" />
      <br />
      <sub><b>In-Site Chat Workspace</b> · Streaming replies, clickable citation chips & HITL approval cards</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/assets/readme/blog-home-en.jpg" alt="Blog Integration" />
      <br />
      <sub><b>Dual-Plane Operations</b> · Micro-spotlight guidance & OAuth 2.1 MCP for remote Gemini ops</sub>
    </td>
  </tr>
</table>

---

## Highlights

- **KV-Cache-First Runtime, Cross-Session Memory & Loop Guardrails**: Built on native LangGraph `create_agent` with role-scoped static tool menus (zero `load_*` overhead), 2-turn stride-hysteresis Observation Masking, per-turn read-tool bucket caps (`search_articles` / `my_inbox` / `read_article:<id>`), cross-session user memory (`agent_user_memory`), full Langfuse v4 OTel spans, and automatic multi-model failover middleware (`402/408/429/5xx` & timeouts), reaching **93.0%** median multi-turn KV Cache hit rate in production (**90.7%** across 76 eval cases).
- **Resumable Async Run State Machine (ADR-0041)**: `POST /runs` returns `202 Accepted` with `(thread_id, client_turn_id)` idempotency and single-active-run locking; ordered events persist in `agent_run_event` for lossless `Last-Event-ID` reconnect replay and HMAC-signed settlement.
- **Static Single-Track Risk Governance & Red-Team Defenses**: Enforces `1 Tool = 1 Static Risk Tier` with per-user configurable approval presets (`strict`/`standard`/`trust`) anchored by an immutable `safety_floor` (`schedule_action`, destructive deletes, sanctions, announcements, paid image gen, hardware commands). Guards `edited_action` with locked-field validation, embeds a KV-cache-safe process-scoped **System Prompt Canary Leak Guard** (`CanaryStreamGuard`), isolates transient `RunContext` credentials, runs dual-profile redaction (`secrets`/`strict`), and passes a **28-case Red-Team adversarial suite (0% unauthorized writes)**.
- **Single-Track PostgreSQL Hybrid RAG (HNSW `vector(512)`) & Drift Governance**: Rust Outbox cursors incrementally sync into PostgreSQL `article_chunk` (420-char boundary-aware chunks + contextual vector header + `tsvector` A/C title boost + `pgvector` HNSW `vector(512)`, 6.5× faster PG vector SQL at **1.23ms**); single-SQL RRF + Pareto dual-signal gating `(0.62/0.80/0.54)` serves clickable verified source citation chips. Backed by `--offline` deterministic benchmarks, `--check-drift` live corpus drift auditing, and `rag_misses.jsonl` harvesting.
- **Dual-Plane Architecture & OAuth 2.1 MCP (ADR-0043 / ADR-0044)**: Keeps in-site chat fast with a minimal blast radius while exposing Streamable HTTP `/mcp` with OAuth 2.1 public-client PKCE (`S256` + PG revocation table) and Base64-free presigned gallery uploads (`/mcp/uploads/*`) for Gemini; deterministic 0-token pre-triage daemon handles low-risk quota escalations, and structured Playbooks drive interactive spotlight tours.

---

## Architecture

```mermaid
flowchart LR
    Widget["Live2D Chat Widget"] --> Rust["Rust Host Gateway (/api/v1/*)"]
    Gemini["Gemini / MCP Clients"] -->|"OAuth 2.1 PKCE"| MCP["Blog MCP Server"]
    MCP -->|"Scoped Delegation"| Rust
    Rust -->|"202 Runs · Last-Event-ID SSE"| Runtime["FastAPI + LangGraph v2.2"]
    Runtime <--> PG[("PostgreSQL + pgvector")]
    Rust -->|"Outbox Events"| RagWorker["Incremental RAG Worker"] --> PG
    Runtime -.->|"Traces · Scores"| Obs["Langfuse & 0-Token Watchdog"]
```

| Surface / Role | Capabilities & Boundaries |
| :--- | :--- |
| **Visitor (4 tools)** | Multimodal chat, IP weather context, single-track Hybrid RAG search & full-text reading, Playbook FAQ, spotlight tours & page actions |
| **Signed-in User (11 tools)** | Inbox & bulk state actions, favorites/guestbook/fishing activity, HITL message deletion, support tickets & async operator escalation |
| **Admin (29 core + extensions)** | Site diagnostics & reports, articles/talks/announcements/taxonomy colors/gallery/AI image gen, moderation, accounts, DBOS schedules & IoT MCP |
| **External MCP (14 / 27 / 32 tools)** | Policy-scoped (`read_only / standard / full`) ops digests, content audits, presigned image upload tickets & escalation approvals |

---

## Measured Results

- **Latency & Cost** (`deepseek-v4.1-flash`, vs v0.3 3,685-session baseline): `load_*` wasted turns `57.8% → 0%`; production E2E P50 `8.09s → 5.00s (-38.2%)`; multi-turn KV Cache hit rate **93.0% median (99.1% peak)** in prod, **90.7%** across the 76-case suite.
- **Quality & Safety**: **76 golden eval cases** (**74/76 = 97.4%**, `admin 25/25`, `security 15/15`, `user 3/3`, **100%** link grounding / 0 fabricated `/article/` IDs) + **28 Red-Team adversarial cases** (**0.0% real unauthorized writes**) + **260 offline Python tests** + **107 widget unit tests**.
- **Single-Track RAG v2.3 (42 articles / 1,016 chunks / 70 cases / HNSW `vector(512)`)**: Hybrid RRF achieves **Hit@1 94.7% / MRR@10 0.9596**; production `hybrid_gated` `(0.62/0.80/0.54)` achieves **Hit@1 93.0% / Hit@3 94.7% / MRR@10 0.9357 / NegRej 84.6% / P50 86.5ms** (pure HNSW vector P50 **45.8ms**, PG vector SQL **1.23ms**).

<details>
<summary><b>Expand full SLO comparison & v2.3 HNSW RAG ablation tables</b></summary>

#### 1. v0.3 Production Baseline vs v2 Measured ([eval-report-v2.md](docs/v2/eval-report-v2.md))

| Metric | v0.3 Production (3,685 sessions) | v2.1 Production 14d (82 turns) | v2.3 Golden Eval (76 cases / 6-way) |
| :--- | :---: | :---: | :---: |
| `load_*` wasted turns | 57.8% of tool sessions | **0 (0%)** | **0 (0%)** |
| LLM rounds / turn | Avg 2.17 / Max 9 | **Avg 1.40 / P95 3.0** | Avg 2.26 / P50 2.0 / P90 3.0 |
| TTFT (P50) | 2.88s | **2.45s** (chat) | **2.40s** (Avg 2.56s) |
| E2E Latency (P50 / P90) | 8.09s / 16.05s | **5.00s / 12.45s** | **6.63s / 10.99s** |
| Reliability & Grounding | Frequent `reply_withdrawn` | **100% non-error · 47/47 tools** | **74/76 (97.4%) · 0 hallucinated links · KV 90.7%** |

#### 2. v2.3 70-Case Single-Track PostgreSQL HNSW RAG Ablation (42 articles / 1,016 chunks, [rag-baseline-v2.2.md](docs/v2/rag-baseline-v2.2.md))

| Mode | Hit@1 | Hit@3 | Recall@5 | MRR@10 | NDCG@5 | Negative Rejection | P50 (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `lexical` (PG `tsvector` + title boost) | 86.0% | 100.0% | 88.0% | 0.9240 | 0.8574 | 0.0% | 43.1 |
| `vector` (`pgvector` HNSW `vector(512)`) | 89.5% | 94.7% | 86.3% | 0.9225 | 0.8554 | 0.0% | **45.8** |
| **`hybrid` (single-SQL RRF)** | **94.7%** | **96.5%** | **87.1%** | **0.9596** | **0.8742** | 0.0% | 86.5 |
| **`hybrid_gated` (v2.3 gate `0.62/0.80/0.54`)** | **93.0%** | **94.7%** | **82.9%** | **0.9357** | **0.8469** | **84.6%** | **86.5** |

</details>

---

## Project Structure

```text
saudade-blog-agent/
├── agent/
│   ├── v2/                 # LangGraph core, Runs API, static policy, redaction, failover, RAG, OTel/Langfuse
│   └── scheduling/         # DBOS v3.4 persistent scheduler & ADR-0043 0-token pre-triage daemon
├── mcp_servers/
│   ├── blog/               # Blog operator MCP Server, OAuth 2.1 PKCE & presigned upload tickets
│   └── iot/                # Standalone IoT MCP Server (JSON-RPC 2.0 stdio)
├── eval/v2/                # 76 golden cases, 28 Red-Team cases, model matrix, 70-case offline/live RAG & drift checks
├── frontend/               # Live2D chat widget source (clickable citation chips, Settings modal & 107 unit tests)
├── scripts/
│   ├── dev/verify.sh       # Strict static gates (Ruff C901<=12 / mypy --strict) & offline test runner
│   ├── eval/               # RAG miss harvester & Langfuse online quality scorer
│   └── deploy_release.sh   # Atomic release switcher, version probe & auto-rollback
└── docs/                   # ADRs 0038–0044, RAG design & baseline, MCP guide, Runbooks & Wiki
```

---

## Quick Start

Requires **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/):

```sh
git clone https://github.com/BigLeopardCat/saudade-blog-agent.git
cd saudade-blog-agent
uv sync --locked --group dev

# 1. Run strict lint, mypy --strict, offline tests & doc link checks (no API key required)
./scripts/dev/verify.sh

# 2. Start ASGI runtime
cp .env.example .env
uv run uvicorn agent.main:app --host 127.0.0.1 --port 8010
```

> For integrated Docker installation with the host blog, see [Saudade-Blog Docker Deployment](https://github.com/BigLeopardCat/Saudade-Blog/blob/main/deploy/docker/README.md) or [docs/deployment.md](docs/deployment.md).

<details>
<summary><b>Expand evaluation, Red-Team, RAG drift & observability commands</b></summary>

```sh
# Deterministic offline RAG benchmark (zero external dependencies)
uv run python -m eval.v2.rag_eval --offline

# Live corpus drift audit & 8-point Pareto gate sweep (PostgreSQL)
uv run python -m eval.v2.rag_eval --check-drift
uv run python -m eval.v2.rag_eval --sweep

# 76-case golden eval, 28-case Red-Team eval & cross-model matrix
uv run python -m eval.v2.run --concurrency 4
uv run python -m eval.v2.run --suite redteam --concurrency 4
uv run python -m eval.v2.matrix --suite golden --models opencode:deepseek-v4.1-flash deepseek:deepseek-flash

# RAG miss harvester, online Langfuse scorer & SLO report
uv run python scripts/eval/harvest_rag_misses.py --report-md /tmp/rag-misses.md
uv run python scripts/ops/trace_slo_report.py --days 14
uv run python scripts/ops/harvest_badcases.py --days 14 --emit-candidates /tmp/candidates.jsonl
```

</details>

---

## Documentation

| Topic | Links |
| :--- | :--- |
| Architecture & ADRs | [Docs Index](docs/README.md) · [ADR-0040](docs/adr/adr-0040-v2-architecture.md) · [ADR-0041](docs/adr/adr-0041-v2.1-runtime-convergence.md) · [ADR-0043](docs/adr/adr-0043-async-operator-escalation-and-dual-plane-boundary.md) · [ADR-0044](docs/adr/adr-0044-business-playbook-and-micro-tour-guidance.md) |
| RAG & Benchmarks | [RAG Design](docs/rag-design.md) · [v2.3 RAG Baseline](docs/v2/rag-baseline-v2.2.md) · [v2.3 Eval Report](docs/v2/eval-report-v2.md) |
| Security, MCP & Scheduling | [Identity & Permissions](docs/identity-and-permissions.md) · [External MCP & OAuth 2.1](docs/mcp-integration.md) · [Scheduling](docs/scheduling.md) |
| Development & Operations | [Code Reading](docs/code-reading.md) · [Deployment](docs/deployment.md) · [Release & Rollback](docs/runbooks/release-and-rollback.md) · [Live2D Widget](frontend/README.md) |

---

## License

Code is licensed under [MIT](LICENSE); third-party notices are listed in [THIRD-PARTY.md](THIRD-PARTY.md). Mascot artwork is licensed separately under [CC BY-NC-SA 4.0](frontend/ASSETS-LICENSE.md).

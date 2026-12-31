<div align="center">

# Saudade Blog Agent

[English](README.md) · **简体中文**

[![CI](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat&logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-64748B?style=flat)](LICENSE)

[在线演示](https://saudade.site/) · [文档导航](docs/README.md) · [架构演进 (ADR-0041)](docs/adr/adr-0041-v2.1-runtime-convergence.md) · [评测报告](docs/v2/eval-report-v2.md) · [Wiki 教程](https://github.com/BigLeopardCat/saudade-blog-agent/wiki)

</div>

运行于 [saudade.site](https://saudade.site/) 的生产级 **LangGraph v2.1** AI Agent 运行时，配套 Live2D 聊天挂件、统一 **Rust/Axum 宿主网关**（[Saudade-Blog](https://github.com/BigLeopardCat/Saudade-Blog)）、Outbox 增量 **Hybrid RAG** 管道以及支持 **OAuth 2.1** 的 **MCP Server**（可直接将手机/网页端 Gemini 接入为受控博客运营官）。

- **面向游客（4 工具）**：自然对话、多模态图片理解、IP 位置与天气感知、Hybrid RAG（`PostgreSQL tsvector` + `pgvector` RRF + 双信号相关度门控）文章检索与章节精读、结构化业务知识库（`kb`），以及前端直达动作（`page_action`）。
- **面向登录用户（11 工具）**：个人收件箱、收藏/河灯/钓鱼动态查询、幂等个人操作（`my_action`）、HITL 审批删通知/站内信、客服工单（`my_support`）与异步站长协作申请（`request_operator_decision`）。
- **面向管理员（29 核心工具 + 扩展）**：站点总览、主机诊断与报表、文章起草/编辑、说说管理、图库相册整理、两阶段 AI 生图、评论审核与回复、分类标签、全站公告、待办与账号风控，并支持 **Autonomous Steward 运营记忆**、**DBOS 后台定时任务**、**0-token `HealthWatchdog`** 与 **IoT MCP**（`mcp_servers/iot/`）。
- **面向外部 MCP 客户端（按策略开放 14 / 27 / 32 运营工具）**：Streamable HTTP `/mcp` + 标准 **OAuth 2.1 Discovery & PKCE** + 一次性签名图库直传票据（`/mcp/uploads/*`），开放受控博客运维、内容健康审计与每日 SLO 简报。

---

## 核心架构（v2.1）

基于 **原生 LangGraph（`create_agent`）** + **ADR-0041 异步 Run 状态机**，彻底摒弃 v0.3 时代的 11 层自定义 Middleware 与 30 个动态 `load_*` 工具加载器：

```mermaid
flowchart LR
    Widget["Live2D 挂件 (/api/v1/chat/runs)"] --> RustBFF["Rust 宿主网关 (/api/v1/* + RBAC + 幂等)"]
    Gemini["Gemini / MCP 客户端"] -->|"OAuth 2.1 PKCE + Streamable HTTP /mcp"| BlogMCP["博客运营 MCP Server (14/27/32 工具)"]
    BlogMCP -->|"短寿命作用域委托令牌"| RustBFF
    RustBFF -->|"POST /v1/threads/{id}/runs (202) & 可续传 SSE"| Runs["FastAPI Run 运行时 + PostgresRunStore"]
    Runs --> Graph["LangGraph Agent 核心 (agent/v2/)"]
    subgraph Graph ["原生 LangGraph 内核"]
        Agent["agent（静态角色菜单 + 滞回窗口 -> KV Cache）"]
        Tools["ToolNode（Tier 0 读 + Tier 1 幂等写，原生并行）"]
        Approval["HITL interrupt() -> 中文结构化确认卡"]
        Agent -->|"Tier 0 / Tier 1"| Tools --> Agent
        Agent -->|"Tier 2 高风险"| Approval
        Approval -->|"批准 (Command resume)"| Tools
        Approval -->|"拒绝 + 反馈"| Agent
    end
    Graph <-->|"AsyncPostgresSaver + Run Events"| PG[("Agent PostgreSQL + pgvector")]
    RustBFF -->|"Outbox 领域事件游标"| RagWorker["增量 RAG Worker (bge-small-zh-q8)"] --> PG
    Tools -->|"PG tsvector + pgvector RRF + 双信号门控"| PG
    Tools -.->|"JSON-RPC 2.0 stdio"| IoTMCP["IoT MCP Server (4 工具)"]
    Runs -.->|"终态异步回写 + JSONL / OTel Trace"| Obs["SLO 日报 & 0-Token HealthWatchdog"]
```

### 四大核心工程支柱

- **KV Cache 友好上下文工程与 Observation Masking**：按角色静态绑定工具菜单（0 次 `load_*`）、静态系统前缀 + 尾部动态上下文、步长滞回 **Observation Masking**（按 2 轮分桶折叠历史大工具输出，不破坏前缀缓存）、Token 触发摘要（`SummarizationMiddleware`）、读工具重复调用熔断与悬挂 `tool_call` 自愈。
- **异步 Run 状态机与可续传 SSE（ADR-0041）**：`POST /runs` 经 `(thread_id, client_turn_id)` 幂等索引与单会话并发锁返回 `202 Accepted`；事件按单调 `seq` 落库 `agent_run_event`，支持 `Last-Event-ID` 零丢字断线续传。
- **Fail-Closed 写入安全治理、红队对抗防线与多模型容灾降级**：短期 `delegation_token` 严格仅在内存 `RunContext` 透传（零落盘进 checkpoint）、三级风险分层（`agent/v2/policy.py`）、Tier 2 强制 `interrupt()` 审批、分层密钥/PII 脱敏中间件（`agent/v2/redaction.py`）与 AI 不可读私密通知、乐观锁防 TOCTOU、PostgreSQL 幂等账本（`agent_write_idem`）、28 例 **Red-Team 红队安全对抗评测集**（`eval/v2/redteam_cases.jsonl` + 离线「失陷模型」回归测试），以及面向 `402/408/429/5xx`/超时的**自动备模切换中间件**（`agent/v2/fallback.py`，带 OTel 遥测）。
- **Outbox 增量单轨 Hybrid RAG 与漂移治理飞轮**：`DomainEventClient` 持游标（`agent_event_cursor`）增量消费 Rust 领域事件写入 PostgreSQL `article_chunk`（`tsvector` 标题加权 `A/C` + `pgvector` `bge-small-zh-v1.5-q8_0`）；查询走单 SQL 混合 RRF 与 v2.2 帕累托校准双信号门控（60 例 / 35 篇全覆盖语料 **Hit@1 86.0% / Hit@3 94.0% / MRR@10 0.9040 / 负样本拒答率 80.0%**，P50 **54.5ms**），前端自动渲染站内可点击「来源引用」胶囊。配套离线回归基准（`--offline`）、活语料漂移体检（`--check-drift`）、RAG 盲区收割器（`scripts/eval/harvest_rag_misses.py`）与生产 Badcase 飞轮（`scripts/ops/harvest_badcases.py`），并支持 Langfuse 全链路追踪。

---

## 实测对比（同模型 `deepseek-v4.1-flash`）

基于 **v0.3 线上基线**（3,685 次会话，[baseline-v0.3.md](docs/v2/baseline-v0.3.md)）与 **v2.1 实测结果**（14 天线上 82 回合 + 60 例黄金评测，[eval-report-v2.md](docs/v2/eval-report-v2.md)）：

| 指标 | v0.3 线上实测（3,685 会话） | v2.1 线上 14 天实测（82 回合） | v2.1 60 例黄金评测 |
| :--- | :---: | :---: | :---: |
| **`load_*` 伪加载浪费** | 占工具会话 57.8% | **0 次（0%）** | **0 次（0%）** |
| **单轮 LLM 往返次数** | 均值 2.17 / 最大 9 | **均值 1.40 / P95 3.0** | 均值 2.05 / P90 2.0 |
| **TTFT / 首事件延迟（P50）** | 2.88s | **2.45s**（纯对话）/ **2.78s**（全量） | **2.10s** |
| **端到端总耗时（P50 / P90）** | 8.09s / 16.05s | **5.00s（-38.2%）** / 12.45s | **5.04s / 6.89s（-57.1%）** |
| **可靠性与忠实度** | 存在 `reply_withdrawn` / `tool_skipped` | **非异常率 100%（82/82）· 工具 47/47（100%）** | **60/60（100.0%）· 链接证据忠实度 100%（0 幻觉）** |
| **Prompt KV Cache 命中率** | 动态菜单导致前缀失稳 | **全量 73.5% · 多轮中位数 93.0%（峰值 99.1%）** | — |

**v2.2 60 例 Live 单轨 PostgreSQL `article_chunk` RAG 消融实测（覆盖全部 35 篇文章 / 432 chunk，详见 [v2.2 RAG 基线报告](docs/v2/rag-baseline-v2.2.md)）**：

| 检索模式 | Hit@1 | Hit@3 | Recall@5 | MRR@10 | NDCG@5 | 负样本拒答率 | P50 (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `lexical`（PG `tsvector` + 标题加权） | 78.0% | 88.0% | 84.5% | 0.8447 | 0.8054 | 0.0% | 26.1 |
| `vector`（`pgvector` `bge-q8`） | 82.0% | 88.0% | 82.3% | 0.8687 | 0.8039 | 0.0% | 35.2 |
| **`hybrid`（单 SQL RRF 融合）** | **86.0%** | **94.0%** | **87.0%** | **0.9090** | **0.8454** | 0.0% | **54.5** |
| **`hybrid_gated`（v2.2 校准门控 `0.62/0.80/0.52`）** | **86.0%** | **94.0%** | **81.7%** | **0.9040** | **0.8184** | **80.0%** | **54.5** |

---

## 快速启动

环境要求：**Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/)：

```sh
git clone https://github.com/BigLeopardCat/saudade-blog-agent.git
cd saudade-blog-agent
uv sync --locked --group dev

# 1. 离线单测、契约测试与文档链接校验（无需 API Key）
uv run --frozen pytest -q tests/v2 tests/test_docs_links.py

# 2. 严格静态质量门禁（Ruff C901<=12, PLR0915<=50, mypy --strict）
uv run --frozen ruff check --select E,F,I,W,B,UP,SIM,ASYNC,C901,PLR0915 \
  --config 'lint.mccabe.max-complexity=12' --config 'lint.pylint.max-statements=50' \
  agent/v2 agent/scheduling mcp_servers eval/v2 tests/v2
uv run --frozen mypy --strict --explicit-package-bases --ignore-missing-imports \
  agent/v2 agent/scheduling mcp_servers eval/v2

# 3. 启动 ASGI 服务
cp .env.example .env
uv run uvicorn agent.main:app --host 127.0.0.1 --port 8010
```

运行实时黄金评测、红队安全对抗评测、跨模型性价比矩阵、RAG 阈值帕累托扫描或生产 Badcase 飞轮：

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

## 文档与社区

- **架构与评测**：[文档总索引](docs/README.md) · [ADR-0040](docs/adr/adr-0040-v2-architecture.md) · [ADR-0041](docs/adr/adr-0041-v2.1-runtime-convergence.md) · [评测报告](docs/v2/eval-report-v2.md) · [v2.2 RAG 基线](docs/v2/rag-baseline-v2.2.md) · [RAG 设计](docs/rag-design.md)
- **工程与运维**：[代码导读](docs/code-reading.md) · [身份与写入权限](docs/identity-and-permissions.md) · [外部 MCP 与 OAuth 2.1](docs/mcp-integration.md) · [后台计划](docs/scheduling.md) · [部署指南](docs/deployment.md) · [发布与回滚手册](docs/runbooks/release-and-rollback.md)
- **挂件与宿主**：[Live2D 挂件源码](frontend/README.md)（代码 MIT，美术资源遵循 [CC BY-NC-SA 4.0](frontend/ASSETS-LICENSE.md)）· [Saudade-Blog 主站](https://github.com/BigLeopardCat/Saudade-Blog) · [IoT MCP Server](mcp_servers/iot/README.md)
- **参与贡献**：[CONTRIBUTING.md](CONTRIBUTING.md) · [ROADMAP.md](ROADMAP.md) · [CHANGELOG.md](CHANGELOG.md) · [SECURITY.md](SECURITY.md)

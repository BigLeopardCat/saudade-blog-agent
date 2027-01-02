<div align="center">

# Saudade Blog Agent

**面向真实生产博客的 LangGraph AI Agent 运行时、单轨 Hybrid RAG 与 OAuth 2.1 MCP 运营平台**

静态角色菜单 · 异步可续传 Run · Fail-Closed HITL · 单轨 `pgvector` RAG · OAuth 2.1 MCP

[English](README.md) · **简体中文**

[![CI](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat&logo=python&logoColor=white)](pyproject.toml)
[![LangGraph](https://img.shields.io/badge/Runtime-LangGraph_v2.2-10B981?style=flat)](docs/adr/adr-0041-v2.1-runtime-convergence.md)
[![MCP · OAuth 2.1](https://img.shields.io/badge/MCP-OAuth_2.1_PKCE-8B5CF6?style=flat)](docs/mcp-integration.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-64748B?style=flat)](LICENSE)

[在线演示](https://saudade.site/) · [架构设计](#系统架构) · [实测指标](#实测指标与评测) · [快速开始](#快速开始) · [文档导航](docs/README.md) · [博客主仓](https://github.com/BigLeopardCat/Saudade-Blog)

</div>

---

## 界面与交互预览

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/assets/readme/lingyue-chat-zh-CN.jpg" alt="泠月喵对话工作台" />
      <br />
      <sub><b>站内对话工作台</b> · 流式回答、可点击来源引用胶囊、高危确认卡与任务列表</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/assets/readme/blog-home-zh-CN.jpg" alt="博客页面联动" />
      <br />
      <sub><b>页面联动与双面运营</b> · 微聚光灯带路 + OAuth 2.1 MCP 接入 Gemini 远程运营</sub>
    </td>
  </tr>
</table>

---

## 核心特性

- **KV Cache 友好内核与多模型容灾**：基于原生 LangGraph `create_agent`，按角色静态绑定工具菜单（0 次 `load_*` 伪加载）、步长滞回 Observation Masking（2 轮分桶折叠旧大工具输出）与自动备模容灾中间件（`402/408/429/5xx`/超时无缝切换），线上多轮缓存命中率中位数达 **93.0%**。
- **异步 Run 状态机与零丢字续传（ADR-0041）**：`POST /runs` 经 `(thread_id, client_turn_id)` 幂等索引与单活跃锁返回 `202 Accepted`；事件按序落库 `agent_run_event`，支持 `Last-Event-ID` 断点续传与独立密钥签名的终态回写。
- **静态单轨风险分级与纵深安全**：推行 `1 Tool = 1 Static Risk Tier`，支持用户级审批档位（`strict`/`standard`/`trust`）与不可降级高危安全底线 `safety_floor`（含定时写任务 `schedule_action`、永久删除、账号风控、全站公告、付费生图与硬件指令）；恢复时对 `edited_action` 强制校验锁定字段，流式出口内置零 KV 缓存损耗的**进程级系统提示词金丝雀守卫（`CanaryStreamGuard`）**，叠加瞬态 `RunContext` 凭据隔离、双档脱敏（`secrets`/`strict`）与 **28 例 Red-Team 安全对抗集（0% 越权写入）**。
- **单轨 PostgreSQL Hybrid RAG 与语料漂移治理**：Rust Outbox 游标增量写入 PostgreSQL `article_chunk`（`tsvector` 标题加权 `A/C` + `pgvector` `bge-small-zh-q8`），单 SQL 完成 RRF 融合与 Pareto 校准双信号门控（P50 **54.5ms**），前端自动生成同源可点击「来源引用」胶囊；配套离线基准（`--offline`）、活语料漂移体检（`--check-drift`）与 `rag_misses.jsonl` 盲区收割器。
- **双面架构与 OAuth 2.1 MCP 生态（ADR-0043 / ADR-0044）**：站内对话追求低延迟与小爆炸半径；外部通过 Streamable HTTP `/mcp` + 标准 OAuth 2.1 公开客户端（PKCE `S256` + PG 持久化撤销表）与免 Base64 一次性预签名直传（`/mcp/uploads/*`）接入 Gemini 运营；低风险额度申请由 `saudade-scheduler` 0-Token 白名单守护线程自动流转；业务知识沉淀为结构化 Playbook + 微聚光灯引导。

---

## 系统架构

```mermaid
flowchart LR
    Widget["Live2D 挂件"] --> Rust["Rust 宿主网关 (/api/v1/*)"]
    Gemini["Gemini / MCP 客户端"] -->|"OAuth 2.1 PKCE"| MCP["Blog MCP Server"]
    MCP -->|"分域委托令牌"| Rust
    Rust -->|"202 Runs · Last-Event-ID SSE"| Runtime["FastAPI + LangGraph v2.2"]
    Runtime <--> PG[("PostgreSQL + pgvector")]
    Rust -->|"Outbox 事件"| RagWorker["增量 RAG Worker"] --> PG
    Runtime -.->|"Trace · Scores"| Obs["Langfuse & 0-Token Watchdog"]
```

| 角色 / 入口 | 绑定能力与安全边界 |
| :--- | :--- |
| **访客（4 工具）** | 多模态对话、IP 天气感知、单轨 Hybrid RAG 检索与原文精读、Playbook 问答、微聚光灯与页面动作 |
| **登录用户（11 工具）** | 收件箱/批量操作、收藏/河灯/钓鱼查询、HITL 删消息、客服工单与异步运营协作升级 |
| **管理员（29 核心 + 扩展）** | 全站报表诊断、文章/说说/公告/分类标签配色/图库/AI 生图、评论审核、账号风控、DBOS 调度与 IoT MCP |
| **外部 MCP（14 / 27 / 32 工具）** | 按 `read_only / standard / full` 策略开放运营审计、SLO 日报、预签名图库直传与异步升级审批 |

---

## 实测指标与评测

- **速度与成本**（同模型 `deepseek-v4.1-flash`，对比 v0.3 线上 3,685 会话）：`load_*` 伪加载 `57.8% → 0%`；端到端 P50 `8.09s → 5.00s (-38.2%)`；多轮 KV Cache 中位数 **93.0%（峰值 99.1%）**。
- **质量与安全**：**66 例黄金评测**（链接证据忠实度 100%，0 编造 `/article/`）+ **28 例 Red-Team 安全对抗集**（0% 越权写入）+ **239 条 Python 离线单测** + **107 条挂件单测**。
- **单轨 RAG v2.2（35 篇文章 / 432 chunk / 60 例全覆盖）**：Hybrid RRF 达 **Hit@1 86.0% / Hit@3 94.0% / MRR@10 0.9040 / P50 54.5ms**；经 8 档 Pareto 扫描校准门控 `(0.62/0.80/0.52)`，负样本拒答率提升 **+20pp（60% → 80%）** 且主指标零衰减。

<details>
<summary><b>展开查看完整 SLO 对照表与 v2.2 RAG 消融实测明细</b></summary>

#### 1. v0.3 线上基线 vs v2.1/v2.2 实测（详见 [eval-report-v2.md](docs/v2/eval-report-v2.md)）

| 指标 | v0.3 线上（3,685 会话） | v2.1 线上 14 天（82 回合） | 黄金评测（60/60 基准） |
| :--- | :---: | :---: | :---: |
| `load_*` 伪加载浪费 | 57.8% 工具会话 | **0 次（0%）** | **0 次（0%）** |
| 单轮 LLM 往返次数 | 均值 2.17 / 最大 9 | **均值 1.40 / P95 3.0** | 均值 2.05 / P90 2.0 |
| TTFT 首字延迟（P50） | 2.88s | **2.45s**（纯对话） | **2.10s** |
| 端到端总耗时（P50 / P90） | 8.09s / 16.05s | **5.00s / 12.45s** | **5.04s / 6.89s** |
| 可靠性与链接忠实度 | 存在 `reply_withdrawn` | **非异常 100% · 工具 47/47** | **100% 通过 · 0 幻觉链接** |

#### 2. v2.2 60 例单轨 PostgreSQL `article_chunk` RAG 消融（详见 [rag-baseline-v2.2.md](docs/v2/rag-baseline-v2.2.md)）

| 检索模式 | Hit@1 | Hit@3 | Recall@5 | MRR@10 | NDCG@5 | 负样本拒答率 | P50 (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `lexical`（PG `tsvector` + 标题加权） | 78.0% | 88.0% | 84.5% | 0.8447 | 0.8054 | 0.0% | 26.1 |
| `vector`（`pgvector` `bge-q8`） | 82.0% | 88.0% | 82.3% | 0.8687 | 0.8039 | 0.0% | 35.2 |
| **`hybrid`（单 SQL RRF 融合）** | **86.0%** | **94.0%** | **87.0%** | **0.9090** | **0.8454** | 0.0% | **54.5** |
| **`hybrid_gated`（v2.2 门控 `0.62/0.80/0.52`）** | **86.0%** | **94.0%** | **81.7%** | **0.9040** | **0.8184** | **80.0%** | **54.5** |

</details>

---

## 目录结构

```text
saudade-blog-agent/
├── agent/
│   ├── v2/                 # LangGraph 内核、Runs 状态机、静态策略、脱敏、容灾、单轨 RAG、观测
│   └── scheduling/         # DBOS v3.4 持久化定时调度与 ADR-0043 0-Token 预审守护线程
├── mcp_servers/
│   ├── blog/               # 博客运营 MCP Server、OAuth 2.1 PKCE 与免 Base64 预签名直传
│   └── iot/                # 独立 IoT MCP Server（JSON-RPC 2.0 stdio）
├── eval/v2/                # 66 例黄金评测、28 例红队对抗、模型矩阵、离线/活语料 RAG 消融与漂移体检
├── frontend/               # Live2D 看板娘与对话工作台源码（含来源引用胶囊、悬浮设置面板与 107 项单测）
├── scripts/
│   ├── dev/verify.sh       # 统一静态门禁（Ruff C901<=12 / mypy --strict）与离线单测入口
│   ├── eval/               # RAG 盲区收割器（harvest_rag_misses.py）与 Langfuse 在线打分器
│   └── deploy_release.sh   # 原子发布、健康验版与自动回滚脚本
└── docs/                   # ADR-0038~0044、RAG 设计与基线、MCP 接入、Runbooks 与 Wiki
```

---

## 快速开始

环境要求：**Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/)：

```sh
git clone https://github.com/BigLeopardCat/saudade-blog-agent.git
cd saudade-blog-agent
uv sync --locked --group dev

# 1. 一键运行严格静态检查 + 离线单测 + 文档链接守卫（无需 API Key）
./scripts/dev/verify.sh

# 2. 启动本地 ASGI 服务
cp .env.example .env
uv run uvicorn agent.main:app --host 127.0.0.1 --port 8010
```

> 如需与博客主站联调或容器化部署，请从 [Saudade-Blog 容器安装入口](https://github.com/BigLeopardCat/Saudade-Blog/blob/main/deploy/docker/README.md) 或本仓 [部署指南](docs/deployment.md) 起步。

<details>
<summary><b>展开查看黄金评测、红队对抗、RAG 消融与漂移体检命令</b></summary>

```sh
# 离线确定性 RAG 消融基准（零依赖、秒出结果）
uv run python -m eval.v2.rag_eval --offline

# 活语料漂移体检 & 8 档门控 Pareto 扫描（需连接 PostgreSQL）
uv run python -m eval.v2.rag_eval --check-drift
uv run python -m eval.v2.rag_eval --sweep

# 66 例黄金评测、28 例红队对抗评测与跨模型矩阵
uv run python -m eval.v2.run --concurrency 4
uv run python -m eval.v2.run --suite redteam --concurrency 4
uv run python -m eval.v2.matrix --suite golden --models opencode:deepseek-v4.1-flash deepseek:deepseek-flash

# 盲区收割、在线打分与 SLO 日报
uv run python scripts/eval/harvest_rag_misses.py --report-md /tmp/rag-misses.md
uv run python scripts/ops/trace_slo_report.py --days 14
uv run python scripts/ops/harvest_badcases.py --days 14 --emit-candidates /tmp/candidates.jsonl
```

</details>

---

## 文档导航

| 主题 | 入口 |
| :--- | :--- |
| 架构决策与总览 | [文档总索引](docs/README.md) · [ADR-0040](docs/adr/adr-0040-v2-architecture.md) · [ADR-0041](docs/adr/adr-0041-v2.1-runtime-convergence.md) · [ADR-0043](docs/adr/adr-0043-async-operator-escalation-and-dual-plane-boundary.md) · [ADR-0044](docs/adr/adr-0044-business-playbook-and-micro-tour-guidance.md) |
| RAG 与评测基线 | [单轨 RAG 设计](docs/rag-design.md) · [v2.2 RAG 基线报告](docs/v2/rag-baseline-v2.2.md) · [v2.1 黄金评测报告](docs/v2/eval-report-v2.md) |
| 安全、MCP 与调度 | [身份与写入权限](docs/identity-and-permissions.md) · [外部 MCP 与 OAuth 2.1](docs/mcp-integration.md) · [后台计划与预审](docs/scheduling.md) |
| 开发、部署与挂件 | [代码导读](docs/code-reading.md) · [部署指南](docs/deployment.md) · [发布与回滚手册](docs/runbooks/release-and-rollback.md) · [Live2D 挂件](frontend/README.md) |

---

## 开源许可

本仓库代码遵循 [MIT](LICENSE) 许可，第三方声明见 [THIRD-PARTY.md](THIRD-PARTY.md)。看板娘角色美术资源单独遵循 [CC BY-NC-SA 4.0](frontend/ASSETS-LICENSE.md)。

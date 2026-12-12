<div align="center">

# Saudade Blog Agent v2

[English](README.md) · **简体中文**

[![v2 Python CI](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/v2-ci.yml/badge.svg?branch=main)](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/v2-ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat&logo=python&logoColor=white)](pyproject.toml)
[![Code license: MIT](https://img.shields.io/badge/code-MIT-64748B?style=flat)](LICENSE)

[![在线演示](https://img.shields.io/badge/-Live_demo-7C3AED?style=for-the-badge)](https://saudade.site/)
[![架构决策 ADR-0040](https://img.shields.io/badge/-ADR--0040-4F46E5?style=for-the-badge)](docs/adr/adr-0040-v2-architecture.md)
[![黄金评测 45/45](https://img.shields.io/badge/-Eval_45%2F45-059669?style=for-the-badge)](docs/v2/eval-report-v2.md)

</div>

运行于 [saudade.site](https://saudade.site/) 的 **原生 LangGraph v2** 博客智能助手（看板娘「泠月喵」），配套 **Live2D 聊天挂件** 与统一 **Rust BFF 宿主**（[Saudade-Blog](https://github.com/BigLeopardCat/Saudade-Blog)）。

- **面向游客**：站点导览、自由问答、Hybrid RAG 文章检索与章节级精读、`page_action` 浏览器直达交互（跳转 / 深色模式 / 特效 / 滚动）。
- **面向登录用户**：个人收件箱、收藏点赞与评论动态查询，以及幂等直执行个人操作。
- **面向管理员**：8 个粗粒度聚合后台管理面（概况、列表、文章、审核、分类标签、公告、待办、账号）+ 可选 DBOS 后台定时扩展 + 独立 **MCP Server**（ESP32 OLED 物联网展示）。

---

## 核心架构（v2）

彻底摒弃 v0.3 时代 11 层自定义 Middleware 与 30 个 `load_*` 伪加载菜单，回归 **教科书级原生 3 节点 LangGraph**（`StateGraph` + `AsyncPostgresSaver` + 原生并行 `ToolNode` + 原生 `interrupt()` / `Command(resume=...)`）：

```mermaid
flowchart LR
    Widget["Live2D 挂件 (/api/v1/chat/*)"] --> RustBFF["Rust 宿主 BFF (/api/v1/* + 幂等键 + RBAC)"]
    RustBFF -->|"POST /v2/chat/stream & /approval (SSE)"| API["FastAPI v2 路由"]
    API --> Graph["LangGraph 3 节点状态图"]
    subgraph Graph ["原生 LangGraph 核心 (agent/v2/)"]
        Agent["agent 节点（静态角色前缀 + KV Cache）"]
        Tools["ToolNode（Tier 0 读 + Tier 1 幂等写，原生并行）"]
        Approval["approval 节点（Tier 2 interrupt() 确认卡）"]
        Agent -->|"Tier 0 / Tier 1"| Tools --> Agent
        Agent -->|"Tier 2 高风险"| Approval
        Approval -->|"批准 approve"| Tools
        Approval -->|"取消 reject + 反馈"| Agent
    end
    Graph <-->|"AsyncPostgresSaver"| PG[(Agent PostgreSQL)]
    Tools -->|"统一 REST + Idempotency-Key"| RustBFF
    Tools -->|"BM25 + pgvector (RRF)"| RAG["Hybrid RAG + HMAC Webhook 增量同步"]
    Tools -.->|"JSON-RPC 2.0 stdio"| MCP["独立 MCP Server (mcp_servers/iot/)"]
```

### 三级风险分级 HITL 策略

| 风险等级 | 策略边界 | 典型工具 | 执行行为 |
| :--- | :--- | :--- | :--- |
| **Tier 0** | 只读查询与瞬时前端控制 | `search_articles`、`read_article`、`browse_site`、`page_action` | 原生并行直接执行，零确认弹窗 |
| **Tier 1** | 低风险可逆写操作 | 收藏/取消收藏、标记已读、创建/完成待办、单篇文章置顶/打标签、新建分类标签 | 直接执行 + 强制 `Idempotency-Key` + 明确回执 |
| **Tier 2** | 破坏性 / 批量 > 1 / 公开广播 / 权限 / 未知扩展 | 删文、批量改文（`len > 1`）、发公告、冻结/禁言账号、评论审核、外部 MCP 写工具（Fail-Closed） | 路由至 `approval` 节点触发原生 `interrupt()` 确认卡 |

---

## v0.3 线上基线 vs v2 实测对比（同模型 `deepseek-v4.1-flash`）

基于线上 **3,685 次真实生产会话**（[baseline-v0.3.md](docs/v2/baseline-v0.3.md)）与 v2 **45 条黄金评测集**（[eval/v2/cases.jsonl](eval/v2/cases.jsonl)）同模型实测对照：

| 指标 | v0.3 线上实测（3,685 会话） | v2 实测（45 条黄金用例） | 优化结果 |
| :--- | :---: | :---: | :--- |
| **核心 Agent 代码体量** | 18,152 行（11 层 Middleware + 30 领域） | **~3,100 行（`agent/v2/`）** | **~-83%** |
| **任务通过率** | 存在 `reply_withdrawn` / `tool_skipped` 中断 | **45 / 45（100.0%）** | 访客 12/12 · RAG 12/12 · 管理员 HITL 12/12 · 安全 9/9 |
| **每次调用绑定工具数** | 均值 28.3 / 最大 52（总注册 150 个） | **均值 7.8 / 最大 15**（按角色 0~15） | **-72.5%**，静态前缀保住 KV Cache |
| **`load_*` 伪加载浪费** | 占工具会话 **57.8%** | **0 次（0%）** | 彻底消除加载器空转轮次 |
| **含工具会话端到端耗时** | 均值 **11.79s**（P50 10.28s / P90 17.67s） | 均值 **7.46s**（P50 7.36s / P90 9.99s） | **-36.7%** |

### Hybrid RAG 单轨检索消融实测（`eval/v2/rag_eval.py`）

基于线上真实公开语料（`bge-small-zh-v1.5-q8_0` + `bm25s` + PostgreSQL `pgvector`，18 条含精确、改写、跨文与负样本用例）：

| 检索模式 | Hit@1 | Hit@3 | Recall@5 | MRR@10 | NDCG@5 | 负样本拒答率 | P50 / P95 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `bm25` | 85.7% | 85.7% | 92.9% | 0.8816 | 0.8790 | 0.0% | 79.9 / 99.2 |
| `vector` | 85.7% | 92.9% | 100.0% | 0.9107 | 0.9272 | 0.0% | 136.2 / 169.6 |
| `hybrid`（RRF） | 85.7% | 92.9% | 100.0% | 0.9071 | 0.9298 | 0.0% | 192.3 / 242.8 |
| **`hybrid_gated`（线上）** | **85.7%** | **92.9%** | **100.0%** | **0.9071** | **0.9298** | **100.0%** | **190.6 / 224.6** |

---

## 5 分钟快速启动

环境要求：**Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/)：

```sh
git clone https://github.com/BigLeopardCat/saudade-blog-agent.git
cd saudade-blog-agent
uv sync --locked --group dev

# 1. 运行全量离线契约测试、ASGI 冒烟与文档链接校验（无需 API Key）
uv run --frozen pytest -q tests/v2 tests/test_docs_links.py

# 2. 运行严格代码质量门禁（C901<=12, PLR0915<=50, mypy --strict）
uv run --frozen ruff check --select E,F,I,W,B,UP,SIM,ASYNC,C901,PLR0915 \
  --config 'lint.mccabe.max-complexity=12' --config 'lint.pylint.max-statements=50' \
  agent/v2 mcp_servers eval/v2 tests/v2
uv run --frozen mypy --strict --explicit-package-bases --ignore-missing-imports agent/v2 mcp_servers eval/v2

# 3. 启动 v2 ASGI 服务
cp .env.example .env  # 配置 LLM_* 与 AGENT_ASSERTION_SECRET
uv run uvicorn agent.main:app --host 127.0.0.1 --port 8010
```

针对真实 LLM 运行 45 用例黄金评测，或运行单轨 RAG 消融评测：

```sh
uv run python -m eval.v2.run --concurrency 6 --report-md docs/v2/eval-report-v2.md
uv run python -m eval.v2.rag_eval --report-md docs/v2/rag-ablation.md
```

---

## 可插拔 MCP Server（ESP32 OLED 物联网）

物联网设备展示模块已从 Agent 核心解耦，以标准 JSON-RPC 2.0 stdio MCP 服务运行于 [mcp_servers/iot/](mcp_servers/iot/README.md)：

```sh
python mcp_servers/iot/server.py
```

外部 MCP 写工具由 [agent/v2/policy.py](agent/v2/policy.py) 默认按 **Fail-Closed（Tier 2 HITL）** 处理；如需在运行时挂载自定义 MCP 服务，见 [agent/v2/extensions/mcp_client.py](agent/v2/extensions/mcp_client.py)。

---

## 文档索引

- [文档导航](docs/README.md) · [架构决策 ADR-0040](docs/adr/adr-0040-v2-architecture.md) · [PRD v2](docs/v2/prd.md)
- [v2 工程规范](docs/v2/engineering-standards.md) · [代码导读](docs/code-reading.md)
- [双端 /api/v1/ 契约](docs/v2/api-v1-contract.md) · [saudade.site 灰度切换与回滚清单](docs/cutover-checklist.md)
- [Live2D 挂件源码说明](frontend/README.md)（代码 MIT，美术资源遵循 [CC BY-NC-SA 4.0](frontend/ASSETS-LICENSE.md)）

<div align="center">

# Saudade Blog Agent v2

[English](README.md) · **简体中文**

[![v2 Python CI](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/v2-ci.yml/badge.svg?branch=main)](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/v2-ci.yml)
[![Eval Gate](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/eval.yml/badge.svg?branch=main)](https://github.com/BigLeopardCat/saudade-blog-agent/actions/workflows/eval.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat&logo=python&logoColor=white)](pyproject.toml)
[![Code license: MIT](https://img.shields.io/badge/code-MIT-64748B?style=flat)](LICENSE)

[![在线演示](https://img.shields.io/badge/-%E5%9C%A8%E7%BA%BF%E6%BC%94%E7%A4%BA-7C3AED?style=for-the-badge)](https://saudade.site/)
[![架构决策 ADR-0040](https://img.shields.io/badge/-ADR--0040-4F46E5?style=for-the-badge)](docs/adr/adr-0040-v2-architecture.md)
[![Wiki 教程](https://img.shields.io/badge/-Wiki_%E6%95%99%E7%A8%8B-0D9488?style=for-the-badge)](https://github.com/BigLeopardCat/saudade-blog-agent/wiki)
[![黄金评测 52/52](https://img.shields.io/badge/-Eval_52%2F52-059669?style=for-the-badge)](docs/v2/eval-report-v2.md)

</div>

运行于 [saudade.site](https://saudade.site/) 的 **原生 LangGraph v2** 博客智能助手（看板娘「泠月喵」），配套 **Live2D 聊天挂件** 与统一 **Rust 宿主 BFF**（[Saudade-Blog](https://github.com/BigLeopardCat/Saudade-Blog)）。

- **面向游客（4 工具）**：站点导览、自由对话、Hybrid RAG（`bm25s` + `pgvector` RRF）文章检索与章节级精读、`page_action` 浏览器直达交互（跳转 / 夜间模式 / 特效 / 滚动）。
- **面向登录用户（7 工具）**：个人收件箱、收藏与河灯动态查询，以及幂等直执行个人操作（`my_action`）。
- **面向管理员（19 个核心工具 + 可选扩展）**：站点运营总览、主机实时诊断与多维流量/用户报表、文章管理与草稿起草/润色（`admin_edit_article`）、图床相册整理与设封面（`admin_manage_gallery`）、评论与留言审核、分类标签、全站公告、博主待办、账号风控，以及可插拔 **DBOS 后台定时巡检**（`manage_schedule`）与独立 **IoT MCP Server**（`mcp_servers/iot/`）。

---

## 核心架构（v2）

彻底摒弃 v0.3 时代 11 层自定义 Middleware 与 30 个 `load_*` 伪加载菜单，回归 **教科书级原生 3 节点 LangGraph**（`StateGraph` + `AsyncPostgresSaver` + 原生并行 `ToolNode` + 原生 `interrupt()` / `Command(resume=...)`）：

```mermaid
flowchart LR
    Widget["Live2D 挂件 (/api/v1/chat/*)"] --> RustBFF["Rust 宿主 BFF (/api/v1/* + 幂等键 + RBAC)"]
    RustBFF -->|"POST /v2/chat/stream & /approval (SSE)"| API["FastAPI v2 路由 + 并发槽位池"]
    API --> Graph["LangGraph 3 节点状态图"]
    subgraph Graph ["原生 LangGraph 核心 (agent/v2/)"]
        Agent["agent 节点（静态角色前缀 + 滞回窗口 -> KV Cache）"]
        Tools["ToolNode（Tier 0 读 + Tier 1 幂等写，原生并行）"]
        Approval["approval 节点（Tier 2 interrupt() -> 中文确认卡）"]
        Agent -->|"Tier 0 / Tier 1"| Tools --> Agent
        Agent -->|"Tier 2 高风险"| Approval
        Approval -->|"批准 approve"| Tools
        Approval -->|"取消 reject + 反馈"| Agent
    end
    Graph <-->|"AsyncPostgresSaver"| PG[("Agent PostgreSQL")]
    Tools -->|"统一 REST + 分级委托令牌"| RustBFF
    Tools -->|"BM25 + pgvector (RRF)"| RAG["Hybrid RAG + HMAC Webhook 增量同步"]
    Tools -.->|"JSON-RPC 2.0 stdio"| MCP["独立 MCP Server (mcp_servers/iot/)"]
    Tools -.->|"DBOSClient"| DBOS["DBOS 后台调度 Worker (agent/scheduling/)"]
    API -.->|"无阻塞脱敏 JSONL"| Trace["SLO Trace 与每日巡检日报"]
```

### 三级风险分级 HITL 策略（`agent/v2/policy.py`）

| 风险等级 | 策略边界 | 典型工具 | 执行行为 |
| :--- | :--- | :--- | :--- |
| **Tier 0** | 只读查询与瞬时前端控制 | `search_articles`、`read_article`、`browse_site`、`page_action`、`admin_overview`、`admin_list`（含 `gallery`）、`admin_diagnostics`、`admin_report`、`manage_schedule(list)` | 原生并行直接执行，零确认弹窗 |
| **Tier 1** | 低风险可逆写操作 | 收藏/取消收藏、标已读、待办新建/完成/改期、单篇文章置顶/打标签、新建分类标签、新建相册目录、单张图片移动/改名/设封面 | 直接执行 + 确定性 `Idempotency-Key` + 明确回执 |
| **Tier 2** | 破坏性 / 批量 > 1 / 公开广播 / 内容落盘 / 权限 / 定时 / 外部扩展 | 删除文章/图片/目录、批量变更（`len > 1`）、`admin_edit_article`（建草稿/改正文）、发布/下架、评论留言审核、公告管理、账号风控、`manage_schedule` 写操作、`iot_send_command` 及未知 MCP 工具（Fail-Closed） | 路由至 `approval` 节点触发原生 `interrupt()` 中文确认卡 |

---

## v0.3 线上基线 vs v2 实测对比（同模型 `deepseek-v4.1-flash`）

基于线上 **3,685 次真实生产会话**（[baseline-v0.3.md](docs/v2/baseline-v0.3.md)）与 v2 **52 条黄金评测集**（[eval/v2/cases.jsonl](eval/v2/cases.jsonl)）同模型实测对照：

| 指标 | v0.3 线上实测（3,685 会话） | v2 实网基线（52 条黄金用例） | 优化结果 |
| :--- | :---: | :---: | :--- |
| **核心 Agent 代码体量** | 18,152 行（11 层 Middleware + 30 领域） | **~3,600 行（`agent/v2/` + `scheduling/`）** | **~-80%** |
| **黄金用例通过率** | 存在 `reply_withdrawn` / `tool_skipped` 中断 | **52 / 52（100.0%）** | 访客 14/14 · RAG 12/12 · 管理员 16/16 · 安全 10/10 |
| **每次调用绑定工具数** | 均值 28.3 / 最大 52（总注册 150 个） | **均值 9.1 / 最大 19**（按角色 0~19 + 可选扩展） | 静态前缀保住 **KV Prompt Cache** |
| **`load_*` 伪加载浪费** | 占工具会话 **57.8%** | **0 次（0%）** | 彻底消除加载器空转轮次 |
| **TTFT / 端到端耗时** | 端到端均值 **9.44s**（P50 8.09s / P90 16.05s） | TTFT P50 **2.41s** · 端到端均值 **6.43s**（P50 **5.79s** / P90 **10.41s**） | 端到端提速 **-31.9%** |

- **可观测性与 SLO**：每回合异步写入脱敏 JSONL Trace（`v2-traces.jsonl`），由 `scripts/ops/trace_slo_report.py` 每日产出 SLO 日报，并由 `scripts/ops/v1_readiness_check.py` 执行 7 天连续达标核验（见 [v1-release-checklist.md](docs/v2/v1-release-checklist.md)）。
- **单轨 Hybrid RAG 消融**：内置 **36 题** 精确/改写/跨文/硬负样本评测集（[eval/v2/rag_cases.jsonl](eval/v2/rag_cases.jsonl)），支持 `bm25` / `vector` / `hybrid` / `hybrid_gated` 一键对照。
- **跨仓 8 项 E2E 契约门禁**：`scripts/ci/chat_stack.py` 联动真实 Rust 二进制与临时 PostgreSQL 16，覆盖流式对话、HITL 批准/拒绝、RBAC、幂等重放与 409、并发背压 429 零泄漏、RAG HMAC Webhook、文章草稿编辑与图库引用保护。

---

## 5 分钟快速启动

环境要求：**Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/)：

```sh
git clone https://github.com/BigLeopardCat/saudade-blog-agent.git
cd saudade-blog-agent
uv sync --locked --group dev

# 1. 运行全量离线单元测试与文档链接校验（无需 API Key）
uv run --frozen pytest -q tests/v2 tests/test_docs_links.py

# 2. 运行严格静态质量门禁（C901<=12, PLR0915<=50, mypy --strict）
uv run --frozen ruff check --select E,F,I,W,B,UP,SIM,ASYNC,C901,PLR0915 \
  --config 'lint.mccabe.max-complexity=12' --config 'lint.pylint.max-statements=50' \
  agent/v2 agent/scheduling mcp_servers eval/v2 tests/v2
uv run --frozen mypy --strict --explicit-package-bases --ignore-missing-imports \
  agent/v2 agent/scheduling mcp_servers eval/v2

# 3. 启动 v2 ASGI 服务
cp .env.example .env  # 配置 LLM_* 与 AGENT_ASSERTION_SECRET
uv run uvicorn agent.main:app --host 127.0.0.1 --port 8010

# 4. 可选：启动 DBOS 后台定时任务 Worker（需开启 SCHEDULING_ENABLED=true 及 PostgreSQL DSN）
uv run python -m agent.scheduling.worker
```

运行真实模型评测或生成 SLO 统计日报：

```sh
uv run python -m eval.v2.run --concurrency 6 --report-md docs/v2/eval-report-v2.md
uv run python -m eval.v2.rag_eval --report-md docs/v2/rag-ablation.md
uv run python scripts/ops/trace_slo_report.py --days 7
```

---

## 可插拔扩展

1. **DBOS 后台定时任务（`agent/scheduling/`）**：通过 `SCHEDULING_ENABLED=true` 与独立 `saudade-scheduler` Worker 启用；在 PostgreSQL `saudade_automations` schema 持久化 Cron 调度（`Asia/Shanghai`，最小间隔 5 分钟），仅执行站内提醒与只读运营巡检简报，并经 `/api/protected/automation-results` 幂等投递站内通知。详见 [docs/scheduling.md](docs/scheduling.md)。
2. **独立 IoT MCP Server（`mcp_servers/iot/`）**：标准 JSON-RPC 2.0 stdio MCP 服务（`iot_list_devices`、`iot_device_telemetry`、`iot_oled_display`、`iot_send_command`），开启 `IOT_ENABLED=true` 自动挂载，也可直接接入 Claude Desktop / Cursor。外部写工具由 [agent/v2/policy.py](agent/v2/policy.py) 默认按 **Fail-Closed（Tier 2 HITL）** 保护。详见 [mcp_servers/iot/README.md](mcp_servers/iot/README.md)。

---

## 文档与社区

- **核心指南**：[文档总索引](docs/README.md) · [架构决策 ADR-0040](docs/adr/adr-0040-v2-architecture.md) · [PRD v2](docs/v2/prd.md) · [Wiki 教程](https://github.com/BigLeopardCat/saudade-blog-agent/wiki)
- **工程与运维**：[代码导读](docs/code-reading.md) · [v2 工程规范](docs/v2/engineering-standards.md) · [DBOS 后台计划](docs/scheduling.md) · [v1.0 发版验收清单](docs/v2/v1-release-checklist.md) · [灰度切换与回滚](docs/cutover-checklist.md)
- **前端挂件与宿主**：[Live2D 挂件源码](frontend/README.md)（代码 MIT，美术资源遵循 [CC BY-NC-SA 4.0](frontend/ASSETS-LICENSE.md)）· [Saudade-Blog 主站](https://github.com/BigLeopardCat/Saudade-Blog)
- **参与贡献**：[CONTRIBUTING.md](CONTRIBUTING.md) · [ROADMAP.md](ROADMAP.md) · [CHANGELOG.md](CHANGELOG.md) · [SECURITY.md](SECURITY.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

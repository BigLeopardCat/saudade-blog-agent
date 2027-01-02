# 代码导读（Saudade Agent v2.1）

先读 [ADR-0040](adr/adr-0040-v2-architecture.md) 与 [ADR-0041](adr/adr-0041-v2.1-runtime-convergence.md)，再沿一次 Run / SSE 对话请求追踪身份校验、原生 `create_agent` 中间件链、三级 HITL 审批、工具执行、异步状态机与 MCP 生态。

## 核心入口、运行时与状态图

| 模块 | 源码位置 | 职责说明 |
| --- | --- | --- |
| ASGI 入口 | [agent/main.py](../agent/main.py) | 装配 `BodyLimitMiddleware`、`trace_id_middleware`、`operations`、`v2_router` 与 `runs_router` |
| 生命周期 | [agent/api/lifecycle.py](../agent/api/lifecycle.py) | 托管 `AsyncPostgresSaver`、`PostgresRunStore`、孤儿 Run 回收、IoT MCP、DBOS 调度与 RAG 预热 |
| 身份校验 | [agent/api/authentication.py](../agent/api/authentication.py) | 校验 `X-Agent-Assertion`（提取瞬态 `delegation` / `background_delegation`）及 checkpoint 维护断言 |
| 探针路由 | [agent/api/routes/operations.py](../agent/api/routes/operations.py) | 提供 `/health`（含 RAG/槽位/调度器/扩展状态）、`/version` 与 `/ready` |
| 异步 Run 状态机 | [agent/v2/runs/manager.py](../agent/v2/runs/manager.py) · [store.py](../agent/v2/runs/store.py) · [routes.py](../agent/v2/runs/routes.py) · [settler.py](../agent/v2/runs/settler.py) | `POST /v1/threads/{id}/runs`（202 幂等）、`agent_run_event` 持久化与 `Last-Event-ID` 断点续传、终态异步回写 |
| 运行时与槽位 | [agent/v2/runtime.py](../agent/v2/runtime.py) | `V2Runtime`、`ChatSlotPool`、`ThreadRunGuard`、服务间鉴权、L1 扩展目录 TTL 刷新与图装配 |
| SSE 流式引擎 | [agent/v2/streaming.py](../agent/v2/streaming.py) | SSE 帧编码、分级超时边界、悬空 `tool_call` 自愈、HITL 中断提取与 `_stream_graph` |
| v2 路由门面 | [agent/v2/router.py](../agent/v2/router.py) | `/checkpoint/*`（真 `RemoveMessage` 回滚）、`/automations*`、`/internal/v1/rag/events` 与 `/internal/v1/observability/score` |
| 原生 Agent 内核 | [agent/v2/graph.py](../agent/v2/graph.py) | LangChain 1.x `create_agent` 装配、CJK/视觉 Token 计数、`SummarizationMiddleware`、HITL 与 Budget 顺序治理 |
| 上下文中间件 | [agent/v2/middleware.py](../agent/v2/middleware.py) | 步长滞回 **Observation Masking**、旧图 base64 剥离、尾部动态上下文注入、分桶读工具防循环熔断（`search_articles` / `my_inbox` / `read_article:<id>`）与全局输出截断 |
| 分层脱敏中间件 | [agent/v2/redaction.py](../agent/v2/redaction.py) | `secrets` / `strict` 双档密钥与 PII 校验脱敏（身份证模 11、银行卡 Luhn、私钥/JWT/DSN）及脱敏遥测 |
| 风险策略与提示词 | [agent/v2/policy.py](../agent/v2/policy.py) · [prompt.py](../agent/v2/prompt.py) | 三级风险分层（Tier 0/1/2）、中文结构化确认卡、Fail-Closed 与按角色静态系统前缀（保 KV Cache） |
| 观测、记忆与巡检 | [agent/v2/trace.py](../agent/v2/trace.py) · [observability.py](../agent/v2/observability.py) · [memory.py](../agent/v2/memory.py) · [watchdog.py](../agent/v2/watchdog.py) | 无阻塞脱敏 JSONL Trace + Langfuse v4 全语义 OTel Span、跨会话用户长期记忆（`agent_user_memory`）与 0-Token `HealthWatchdog` |

## 内置工具（29 核心工具 + 扩展）与 MCP 生态

| 角色范围 | 源码位置 | 说明 |
| --- | --- | --- |
| 公开导览（Visitor，4 工具） | [agent/v2/tools/public.py](../agent/v2/tools/public.py) | `search_articles`、`read_article`、`browse_site`（含动态 L2 扩展 FAQ 与业务知识库 `kb`）、`page_action` |
| 个人中心（User，11 工具） | [agent/v2/tools/me.py](../agent/v2/tools/me.py) | 含 `my_inbox`（私密通知/信件 AI 不可读遮罩）、`my_activity`、`my_action`、`my_delete_notifications`、`my_delete_messages`、`my_support`、`request_operator_decision` |
| 站点管理（Admin，29 核心工具） | [agent/v2/tools/admin.py](../agent/v2/tools/admin.py) · [admin_read.py](../agent/v2/tools/admin_read.py) · [admin_content.py](../agent/v2/tools/admin_content.py) · [admin_ops.py](../agent/v2/tools/admin_ops.py) · [admin_destructive.py](../agent/v2/tools/admin_destructive.py) · [admin_gallery.py](../agent/v2/tools/admin_gallery.py) · [admin_image_gen.py](../agent/v2/tools/admin_image_gen.py) · [admin_reports.py](../agent/v2/tools/admin_reports.py) | 按只读/内容/运营/高危删除/图库/两阶段 AI 生图/主机诊断与多维报表清晰分治，另支持 Steward / DBOS / IoT 扩展 |
| DBOS 调度后端 | [agent/scheduling/service.py](../agent/scheduling/service.py) · [worker.py](../agent/scheduling/worker.py) · [delegation_store.py](../agent/scheduling/delegation_store.py) | `DBOSClient` 控制面、独立 `saudade-scheduler` Worker（含 0-Token 预审守护）、`0600` 后台委托令牌存储 |
| 博客运营 MCP Server | [mcp_servers/blog/server.py](../mcp_servers/blog/server.py) · [oauth.py](../mcp_servers/blog/oauth.py) · [upload_tickets.py](../mcp_servers/blog/upload_tickets.py) | Streamable HTTP `/mcp`（14/27/32 工具分级策略）+ OAuth 2.1 Discovery & PKCE + 一次性签名图库直传票据 |
| IoT MCP Server | [mcp_servers/iot/server.py](../mcp_servers/iot/server.py) · [agent/v2/extensions/iot_mcp.py](../agent/v2/extensions/iot_mcp.py) | 独立可插拔 JSON-RPC 2.0 stdio ESP32 OLED 物联网 MCP 服务进程 |

## 检索、评测、自进化飞轮与前端挂件

- **Outbox 增量单轨 Hybrid RAG**：[agent/v2/persistence.py](../agent/v2/persistence.py)（帕累托校准双信号门控 `0.62 / 0.80 / 0.54`）、[agent/v2/rag/store.py](../agent/v2/rag/store.py)（PostgreSQL `article_chunk` 标题加权 `tsvector` + `pgvector` HNSW `vector(512)` RRF 单轨检索）、[agent/v2/rag/worker.py](../agent/v2/rag/worker.py) 与 [agent/v2/rag_sync.py](../agent/v2/rag_sync.py)（HMAC Webhook 即时触发 + Outbox 游标兜底）。
- **黄金评测、红队对抗与 RAG 消融**：[eval/v2/cases.jsonl](../eval/v2/cases.jsonl)（76 题黄金集 + `max_tool_calls` 效率上限 + 链接证据忠实度校验）、[eval/v2/redteam_cases.jsonl](../eval/v2/redteam_cases.jsonl)（28 题红队对抗集）、[eval/v2/rag_cases.jsonl](../eval/v2/rag_cases.jsonl)（70 题单轨 RAG 消融，42 篇文章 100% 覆盖 & `--check-drift` / `--sweep`）与 [scripts/ci/chat_stack.py](../scripts/ci/chat_stack.py)（跨仓 E2E 契约）。
- **SLO 观测与受控 Badcase 飞轮**：[scripts/ops/trace_slo_report.py](../scripts/ops/trace_slo_report.py)、[scripts/ops/harvest_badcases.py](../scripts/ops/harvest_badcases.py)（线上 Trace/反馈脱敏聚类 → 候选回归用例草案）、[scripts/ops/trace_maintenance.py](../scripts/ops/trace_maintenance.py) 与 [scripts/ops/v1_readiness_check.py](../scripts/ops/v1_readiness_check.py)。
- **前端 Live2D 挂件**：[frontend/src/chat/stream.js](../frontend/src/chat/stream.js)、[frontend/src/chat/error-feedback.js](../frontend/src/chat/error-feedback.js) 与 [frontend/src/chat/protocol.ts](../frontend/src/chat/protocol.ts) 对接 Run/SSE 流、溯源 ID 与带截图报错反馈。

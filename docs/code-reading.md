# 代码导读（Saudade Agent v2）

先读 [ADR-0040](adr/adr-0040-v2-architecture.md)，再沿一次 SSE 对话请求追踪身份校验、3 节点状态图、三级 HITL 审批、工具执行与 DBOS 后台调度。

## 核心入口与状态图

| 模块 | 源码位置 | 职责说明 |
| --- | --- | --- |
| ASGI 入口 | [agent/main.py](../agent/main.py) | 装配 `BodyLimitMiddleware`、`trace_id_middleware`、`operations` 与 `v2_router` |
| 生命周期 | [agent/api/lifecycle.py](../agent/api/lifecycle.py) | 托管 `AsyncPostgresSaver`、IoT MCP 发现、DBOS 调度控制面与 RAG 后台预热 |
| 身份校验 | [agent/api/authentication.py](../agent/api/authentication.py) | 校验 `X-Agent-Assertion`（提取 `delegation` 与 `background_delegation`）及 checkpoint 维护断言 |
| 探针路由 | [agent/api/routes/operations.py](../agent/api/routes/operations.py) | 提供 `/health`（含 RAG/槽位/调度器/扩展状态）、`/version` 与 `/ready` |
| v2 流式与兼容路由 | [agent/v2/router.py](../agent/v2/router.py) | `/v2/chat/{stream,approval}`、`/tasks/confirmation`、`/checkpoint/*`、`/automations*` 与槽位池 |
| 原生状态图 | [agent/v2/graph.py](../agent/v2/graph.py) | 标准 3 节点 `StateGraph`（`agent` ↔ `tools` / `approval`）、滞回窗口裁剪与 Abandoned HITL 清理 |
| 风险策略 | [agent/v2/policy.py](../agent/v2/policy.py) | 静态基线 + 运行时参数分级（Tier 0 / Tier 1 / Tier 2）、中文确认卡组装与 Fail-Closed |
| 系统提示词 | [agent/v2/prompt.py](../agent/v2/prompt.py) | 按角色 100% 静态系统提示词（最大化 KV Prompt Cache），动态上下文附着于用户回合 |
| 可观测 Trace | [agent/v2/trace.py](../agent/v2/trace.py) | 无阻塞脱敏 JSONL Trace（记录 TTFT、耗时、Token、KV Cache 命中率、工具与 HITL 决策） |

## 内置工具（19 核）与可插拔扩展

| 角色范围 | 源码位置 | 说明 |
| --- | --- | --- |
| 公开导览（Visitor，4 工具） | [agent/v2/tools/public.py](../agent/v2/tools/public.py) | `search_articles`、`read_article`（管理员自动读含草稿详情）、`browse_site`、`page_action` |
| 个人中心（User，+3 工具） | [agent/v2/tools/me.py](../agent/v2/tools/me.py) | `my_inbox`、`my_activity`、`my_action`（确定性 SHA-256 `Idempotency-Key`） |
| 站点管理（Admin，+12 核心工具） | [agent/v2/tools/admin.py](../agent/v2/tools/admin.py) · [admin_gallery.py](../agent/v2/tools/admin_gallery.py) · [admin_reports.py](../agent/v2/tools/admin_reports.py) | 总览、列表（含 `gallery`）、文章管理、草稿编辑润色、图库相册、审核、分类标签、公告、待办、账号、主机诊断与多维报表 |
| DBOS 调度后端 | [agent/scheduling/service.py](../agent/scheduling/service.py) · [worker.py](../agent/scheduling/worker.py) · [delegation_store.py](../agent/scheduling/delegation_store.py) | `DBOSClient` 控制面、独立 `saudade-scheduler` Worker、`0600` 后台委托令牌存储 |
| 插件注册与 MCP | [agent/v2/extensions/registry.py](../agent/v2/extensions/registry.py) · [scheduler.py](../agent/v2/extensions/scheduler.py) · [iot_mcp.py](../agent/v2/extensions/iot_mcp.py) | 可插拔扩展注册表、`manage_schedule` 工具与 JSON-RPC 2.0 stdio MCP 客户端 |
| IoT MCP Server | [mcp_servers/iot/server.py](../mcp_servers/iot/server.py) | 独立可插拔 ESP32 OLED 物联网 MCP 服务进程 |

## 检索、评测、运维脚本与前端挂件

- **Hybrid RAG**：[rag/search.py](../rag/search.py) 与 [agent/v2/rag_sync.py](../agent/v2/rag_sync.py) 处理 `bm25s` + `pgvector` RRF 混合检索及 Rust HMAC Webhook 增量刷新。
- **评测与跨仓契约**：[eval/v2/cases.jsonl](../eval/v2/cases.jsonl)（52 题黄金集）、[eval/v2/rag_cases.jsonl](../eval/v2/rag_cases.jsonl)（36 题单轨 RAG 消融）与 [scripts/ci/chat_stack.py](../scripts/ci/chat_stack.py)（8 项跨仓 E2E 契约）。
- **SLO 观测与维护**：`scripts/ops/trace_slo_report.py`、`scripts/ops/v1_readiness_check.py` 与每日维护定时任务。
- **前端挂件**：[frontend/src/chat/stream.js](../frontend/src/chat/stream.js) 与 [frontend/src/chat/protocol.ts](../frontend/src/chat/protocol.ts) 对接 `/api/v1/chat/stream` 与 `/api/v1/chat/approval`。

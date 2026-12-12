# 代码导读（Saudade Agent v2）

先读 [ADR-0040](adr/adr-0040-v2-architecture.md)，再沿一次 SSE 对话请求追踪身份校验、3 节点状态图、三级 HITL 审批与工具执行。

## 核心入口与状态图

| 模块 | 源码位置 | 职责说明 |
| --- | --- | --- |
| ASGI 入口 | [agent/main.py](../agent/main.py) | 装配 `BodyLimitMiddleware`、`trace_id_middleware`、`operations` 与 `v2_router` |
| 生命周期 | [agent/api/lifecycle.py](../agent/api/lifecycle.py) | 托管 `open_v2_checkpointer`（`AsyncPostgresSaver`）与可选 RAG 后台预热 |
| 探针路由 | [agent/api/routes/operations.py](../agent/api/routes/operations.py) | 提供 `/health`、`/version` 与 `/ready` 健康检查 |
| v2 流式路由 | [agent/v2/router.py](../agent/v2/router.py) | 校验 `X-Agent-Assertion`，消费 `graph.astream()` 输出标准化 SSE 帧 |
| 原生状态图 | [agent/v2/graph.py](../agent/v2/graph.py) | 标准 3 节点 `StateGraph`（`agent` ↔ `tools` / `approval`）与原生 `interrupt()` |
| 风险策略 | [agent/v2/policy.py](../agent/v2/policy.py) | 静态基线 + 运行时参数分级（Tier 0 / Tier 1 / Tier 2）与 fail-closed |
| 系统提示词 | [agent/v2/prompt.py](../agent/v2/prompt.py) | 按角色静态缓存的系统提示词，动态页面上下文附着于用户回合 |

## 粗粒度内置工具与扩展

| 角色范围 | 源码位置 | 说明 |
| --- | --- | --- |
| 公开导览（Visitor） | [agent/v2/tools/public.py](../agent/v2/tools/public.py) | `search_articles`、`read_article`、`browse_site`、`page_action`（Markdown 卡片） |
| 个人中心（User） | [agent/v2/tools/me.py](../agent/v2/tools/me.py) | `my_inbox`、`my_activity`、`my_action`（带 `Idempotency-Key`） |
| 站点管理（Admin） | [agent/v2/tools/admin.py](../agent/v2/tools/admin.py) | 8 个聚合管理工具，低风险单条直执行，删改/批量/公告/账号进入 HITL |
| 插件注册与 MCP | [agent/v2/extensions/](../agent/v2/extensions/registry.py) | 标准 JSON-RPC 2.0 stdio MCP 客户端与可选 DBOS 调度插件 |
| IoT MCP Server | [mcp_servers/iot/server.py](../mcp_servers/iot/server.py) | 独立可插拔的 ESP32 OLED MCP 服务进程 |

## 检索、评测与前端挂件

- **Hybrid RAG**：[rag/search.py](../rag/search.py) 与 [agent/v2/rag_sync.py](../agent/v2/rag_sync.py) 处理 BM25 + pgvector 混合检索及 Rust Webhook 增量失效同步。
- **黄金评测集**：[eval/v2/cases.jsonl](../eval/v2/cases.jsonl) 与 [eval/v2/run.py](../eval/v2/run.py) 提供 40 用例离线/真模型端到端基准评测。
- **前端挂件**：[frontend/src/chat/stream.js](../frontend/src/chat/stream.js) 与 [frontend/src/chat/protocol.ts](../frontend/src/chat/protocol.ts) 直接对接 `/api/v1/chat/stream` 与 `/api/v1/chat/approval`。

# Saudade Agent 演进路线图（Roadmap）

> 主线分支 `main` 已全面稳定运行 **v2.1 原生 LangGraph 架构**（历史 v0.3 冻结快照见 `v0.3-prod-frozen` 标签）。

---

## 已完成里程碑

### 第一阶段：v2 双仓架构重构（M0–M4 · 已完成）
- **M0 基线治理**：清理遗留分支，落地 ADR-0040、严格 Ruff（`C901<=12, PLR0915<=50`）与 `mypy --strict` 门禁。
- **M1 统一 `/api/v1/*` 契约**：对接 Rust BFF 聚合读/写、`Idempotency-Key` 幂等与 HMAC-SHA256 RAG 增量通知。
- **M2 原生 LangGraph 内核**：落地 `AsyncPostgresSaver`、原生并行 `ToolNode`、静态角色提示词与 Hybrid RAG（`bm25s` + `pgvector` RRF）。
- **M3 三级 HITL 与 IoT MCP**：落地原生 `interrupt()` 中文确认卡、管理员聚合工具集与独立 JSON-RPC 2.0 stdio IoT MCP Server（`mcp_servers/iot/`）。
- **M4 实网对比验收与上线**：完成同模型 `deepseek-v4.1-flash` 实测验收（扩充至 **52 例黄金用例** + **36 例 RAG 消融**）并上线 `saudade.site`。

### 第二阶段：生产可靠性、观测与受控扩展（Stage 1–5 · 已完成）
- **Stage 1–2 可观测性与加固**：无阻塞脱敏 JSONL Trace、SLO 日报（`scripts/ops/trace_slo_report.py`）、分级超时与并发槽位零泄漏、Abandoned HITL 自动收尾与定时清理。
- **Stage 3–4 性能深挖与跨仓门禁**：滞回消息窗口稳定多轮 Prompt KV Cache（线上中位数 **93.0%**）、`scripts/ci/chat_stack.py` 跨仓 E2E 契约门禁。
- **Stage 5 受控能力扩展**：文章起草/编辑（`admin_edit_article`）、图库相册管理（`admin_manage_gallery`）与 DBOS 持久化定时任务（`agent/scheduling/`）。

### 第三阶段：v2.1 运行时收敛与 MCP 运营生态（已完成）
- **异步 Run 状态机与可续传 SSE（ADR-0041）**：落地 `agent_run` / `agent_run_event`（PostgreSQL 持久化）、`(thread_id, client_turn_id)` 创建幂等、`Last-Event-ID` 断点续传与 `RunSettler` 异步回写宿主历史。
- **Outbox 增量 `pgvector` RAG Worker**：`DomainEventClient` 持持久化游标（`agent_event_cursor`）增量消费 Rust 领域事件，自动裁剪超长分块并同步至 `article_chunk`。
- **多模态与核心交互恢复**：恢复图片视觉输入、IP 位置/天气上下文注入、说说管理与两阶段 AI 生图，并补齐行为契约回归测试。
- **博客运营 MCP Server + OAuth 2.1**：实现标准 Streamable HTTP `/mcp`（33 个受控运营工具，含评论回复、内容健康审计、SLO 日报）与 OAuth 2.1 Discovery & PKCE，支持手机/网页端 Gemini 直接接入；将重型后台反思收敛为 **0-token `HealthWatchdog`**。
- **凭据安全加固**：完成历史 checkpoint 委托令牌审计清洗与 `AGENT_ASSERTION_SECRET` 轮转，强化凭据仅存瞬态 `RunContext` 的不变量。

---

## 后续演进方向

- **`v1.0.0` 正式版本发布**：双仓对齐版本号与 `CHANGELOG.md`，发布 `v1.0.0` 正式 Tag 与 GitHub Release。
- **上下文工具结果压缩与门控调优**：对长会话中 2 轮前的列表型 `ToolMessage` 增加紧凑摘要裁剪以进一步压低 P95 Input Token；探索轻量 Reranker 进一步提升 `hard_negative` 拒答率。
- **开源社区 MCP 扩展示例**：补充更多轻量化 MCP 集成示例，方便自部署用户按需扩展个人工作流。

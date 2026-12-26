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

### 第四阶段：Context Engineering 加固、`v1.0.0` 发布与受控自进化飞轮（已完成）
- **`v1.0.0` 正式版本发布**：双仓对齐版本号与 `CHANGELOG.md`，发布 `v1.0.0` 正式 Tag，并将 `saudade-blog-agent` 与 `Saudade-Blog` 解耦为同级独立仓库目录。
- **10 项 Harness & 上下文工程加固**：HITL/Budget 中间件执行顺序修正、真实 `RemoveMessage` 回合回滚、步长滞回 **Observation Masking**（按 2 轮分桶折叠旧大工具输出）、CJK/视觉 Token 计数摘要、读工具重复调用熔断与全局输出上限截断、分级脱敏中间件（`agent/v2/redaction.py`）与 AI 不可读私密通知、L1/L2 动态扩展目录热发现。
- **全链路溯源与受控 Badcase 飞轮**：前端对话/404 附带 `#conversation_id + trace_id + 截图` 反馈；新增 `scripts/ops/harvest_badcases.py` 自动化脱敏聚类线上坏样本并产出回归候选集；黄金评测扩充至 **60 例（60/60，100% 链接证据忠实度）**。
- **单轨 PostgreSQL `article_chunk` RAG 彻底收敛**：将检索读路径切换至标题加权 `tsvector` + `pgvector` 单 SQL RRF（`agent/v2/rag/store.py`），帕累托校准门控 `(0.60 / 0.60 / 0.50)` 达成 **100.0% 负样本拒答率、92.3% Recall@5**；彻底卸载旧 `rag/`（13 文件）、`tools/`（4 文件）与 `langchain-classic` 依赖。
- **核心模块解耦重构**：将千行 `router.py` 拆分为 `runtime.py` + `streaming.py` + 精简 `router.py`，将 `tools/admin.py` 拆分为 `admin_read.py` + `admin_content.py` + `admin_ops.py` + 门面。

### 第五阶段：安全纵深、ADR-0043/0044 业务自省与 MCP 生态完善（已完成）
- **ADR-0043 异步运营协作与 0-Token 预审**：落地用户侧非阻塞 `request_operator_decision`、站长侧 `ops_list_escalations` / `ops_resolve_escalation`、`ops_memory` 共享运营规则记忆及 `saudade-scheduler` 确定性白名单预审线程（默认 Fail-Closed）。
- **ADR-0044 结构化业务 Playbook 与微聚光灯引导**：沉淀 19 条业务自省与玩法知识（`deploy/business-playbook.json`），联动宿主 `site-tours.json` 任务级微导览，扩充黄金评测至 **66 例** 并建立跨仓契约守卫。
- **单轨静态风险边界与安全纵深加固**：将全部破坏性操作独立拆分为 Tier 2 工具；拆分独立 `RUN_SETTLE_SECRET`；OAuth 2.1 收敛为公开客户端 + PKCE `S256` + PostgreSQL 持久化撤销表与 DCR 客户端表；补齐 HITL `edited_action` 参数级重校验与 OAuth 凭据脱敏。
- **外部 Blog MCP 完备化与规范工程文档**：注入动态 `extension_catalog`、补齐 `admin_report(support/r2)`、公告局部更新/置顶与 `escalation_triage` Prompt；建立 [docs/mcp-integration.md](docs/mcp-integration.md)、[THIRD-PARTY.md](THIRD-PARTY.md) 与 [docs/runbooks/](docs/runbooks/release-and-rollback.md)。

---

## 后续演进方向

- **轻量 Reranker / 语义 Judge 探索**：在低内存预算下探索蒸馏型轻量重排器进一步提升复杂改写题召回，并扩展可选 LLM-as-a-Judge 质量抽检。
- **开源社区 MCP 扩展示例**：补充更多轻量化 MCP 集成示例，方便自部署用户按需扩展个人工作流。

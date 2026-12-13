# Saudade Agent v2 演进路线图（Roadmap）

> 主线分支 `main` 已全面切换并稳定运行 **v2 原生 LangGraph 架构**（历史 v0.3 冻结快照见 `v0.3-prod-frozen` 标签）。

---

## 已完成里程碑

### 第一阶段：v2 双仓架构重构（M0–M4 · 已完成）
- **M0 基线治理**：清理遗留 worktree/分支，落地 ADR-0040、严格 Ruff（`C901<=12, PLR0915<=50`）与 `mypy --strict` 门禁。
- **M1 统一 `/api/v1/*` 契约**：对接 Rust BFF 聚合读/写、`Idempotency-Key` 幂等与 HMAC-SHA256 RAG 增量 Webhook。
- **M2 原生 3 节点 LangGraph 内核**：落地 `StateGraph`（`agent` ↔ `tools` / `approval`）、`AsyncPostgresSaver`、原生并行 `ToolNode`、静态角色提示词与 Hybrid RAG（`bm25s` + `pgvector` RRF）。
- **M3 三级 HITL 与 MCP 生态**：落地原生 `interrupt()` 中文确认卡、管理员聚合工具集与独立 JSON-RPC 2.0 stdio IoT MCP Server（`mcp_servers/iot/`）。
- **M4 实网对比验收与上线**：完成同模型 `deepseek-v4.1-flash` 实测验收（后扩充至 **52/52 黄金用例**）并上线 `saudade.site`。

### 第二阶段：生产级可靠性、性能与受控能力扩展（Stage 1–5 · 已完成）
- **Stage 1 · 可观测性与 SLO 体系**：无阻塞脱敏 JSONL Trace、每日自动归档 SLO 日报（`scripts/ops/trace_slo_report.py`）与 7 天发版就绪核验脚本（`scripts/ops/v1_readiness_check.py`）。
- **Stage 2 · 稳定性与容错加固**：LLM 分级超时与只读重试、SSE 断流优雅取消与并发槽位零泄漏、Abandoned HITL 自动收尾、确定性 `Idempotency-Key`、定时清理旧 Checkpoint 与过期幂等键。
- **Stage 3 · 性能深挖与 RAG 闭环**：滞回消息窗口保住多轮 KV Prompt Cache 命中率、共享连接池、并行非阻塞 Hybrid RAG 检索，评测集扩充至 **36 题**。
- **Stage 4 · 跨仓契约门禁**：升级 `scripts/ci/chat_stack.py` 为真实 Rust + Agent + PG 16 端到端演练（8 项核心契约）并写入 `docs/v2/v1-release-checklist.md`。
- **Stage 5 · 受控能力扩展**：
  - **5.1 文章创作与润色**：管理员 `read_article` 读草稿 + `admin_edit_article`（草稿新建与内容更新，强制 Tier 2 HITL）。
  - **5.2 图床相册管理**：`admin_list(resource="gallery")` + `admin_manage_gallery`（新建/删空目录、移动、改名、收藏、设文章封面与引用保护安全删除）。
  - **5.3 DBOS 持久化后台定时任务**：落地 `agent/scheduling/`（`DBOSClient` 控制面 + 独立 `saudade-scheduler` Worker + `0600` 后台委托令牌自动刷新 + `/automations` 任务面板联动）。

---

## 后续演进方向

- **`v1.0.0` 正式版本发布**：按 [v1-release-checklist.md](docs/v2/v1-release-checklist.md) 连续观察线上 Trace SLO 并经维护者批准后，在双仓发布 `v1.0.0` 正式 Tag 与 Release Notes。
- **多模态图片理解（可选）**：在确认上游模型端点稳定支持视觉输入后，逐步开放聊天附图理解能力（当前无视觉能力时明确提示而非静默忽略）。
- **开源社区 MCP 扩展示例**：补充更多轻量化 stdio MCP 插件示例，方便自部署用户按需扩展个人工作流。

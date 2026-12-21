# 文档导航

本目录维护 **Saudade Agent v2** 的源码契约、架构决策、评测基线、运维指南与 Wiki 源稿（历史 v0.3 冻结快照见标签 `v0.3-prod-frozen`）。

## v2 核心设计与评测

| 文档 | 覆盖范围 |
| --- | --- |
| [PRD v2](v2/prd.md) | 产品定位、角色场景、非目标清单与量化验收指标 |
| [ADR-0040](adr/adr-0040-v2-architecture.md) | 原生 3 节点 LangGraph、三级风险 HITL、粗粒度工具与双端架构 |
| [ADR-0041](adr/adr-0041-v2.1-runtime-convergence.md) | v2.1 运行时收敛（已落地）：Agent 侧 Run 状态机与可续传 SSE、`create_agent`、风险分层工具与 Outbox 增量 RAG |
| [ADR-0042](adr/adr-0042-autonomous-steward.md) | 管理员常驻管家设计提案（实际落地收敛为 0-token `HealthWatchdog` + OAuth 2.1 MCP Server 接入 Gemini 运营） |
| [v2 工程规范](v2/engineering-standards.md) | 极简准则、严格 CI 门禁（Ruff `C901<=12` / `mypy --strict` / Clippy）与评测规范 |
| [v0.3 基准快照](v2/baseline-v0.3.md) | 3,685 份线上真实 trace 的延迟、轮数与体量基线 |
| [v2.1 评测与 SLO 对照报告](v2/eval-report-v2.md) | 同模型 `deepseek-v4.1-flash` 60 例黄金评测、36 例 live `pgvector` RAG 消融与 14 天线上 SLO 对照 |
| [双端 /api/v1/ 契约](v2/api-v1-contract.md) | 与 Rust 宿主共享的统一 REST、幂等键、图库/草稿编辑与 RAG Webhook 契约 |
| [v1.0 发版验收清单](v2/v1-release-checklist.md) | 自动化门禁、连续 7 天线上 SLO 门槛与获批后发版步骤 |
| [生产灰度切换与回滚清单](cutover-checklist.md) | `saudade.site` 分阶段上线、健康检查与秒级回滚流程 |

## 开发、部署与运行契约

| 文档 | 覆盖范围 |
| --- | --- |
| [代码导读](code-reading.md) | 沿 LangGraph 三节点图、三级 HITL、图库/草稿工具、DBOS 调度与 RAG 同步定位代码 |
| [本地起步](getting-started.md) | 本地开发启动、环境变量、离线单测与跨仓契约自测 |
| [配置导航](configuration.md) | 配置来源、LLM 提供商、RAG 开关与 DBOS / MCP 扩展配置 |
| [身份与写入](identity-and-permissions.md) | 服务间断言校验、分作用域委托令牌、RBAC 角色边界与确定性 `Idempotency-Key` |
| [聊天协议](chat-stream-protocol.md) | `/v2/chat/stream`、`/v2/chat/approval` 与 `/tasks/confirmation` 协议规范 |
| [RAG](rag-design.md) | PostgreSQL 单轨 Hybrid RAG（`tsvector` + `pgvector`）、RRF 融合与 Outbox 增量同步 |
| [后台计划](scheduling.md) | DBOS v3.4 持久化定时调度、独立 Worker 与站内通知幂等投递 |
| [部署](deployment.md) | Linux/systemd 部署（`saudade-agent` + `saudade-scheduler` + 维护定时器）与 Docker 镜像 |
| [排障](troubleshooting.md) | `/health`、`/ready`、JSONL Trace / SLO 日报定位与异常恢复 |
| [Wiki 首页](wiki/Home.md) | 面向使用与运维的任务导向知识库 |

## 仓库根目录文档

- [README](../README.md) · [中文说明](../README.zh-CN.md) · [协作规范](../CONTRIBUTING.md) · [安全策略](../SECURITY.md)
- [看板娘组件](../frontend/README.md) · [交互契约](../frontend/CHAT-UI.md) · [演进路线图](../ROADMAP.md)

# 文档导航

本目录维护 **Saudade Agent v2** 的源码契约、架构决策、运维指南与 Wiki 源稿（历史 v0.3 冻结快照见标签 `v0.3-prod-frozen`）。

## v2 核心设计与评测

| 文档 | 覆盖范围 |
| --- | --- |
| [PRD v2](v2/prd.md) | 产品定位、角色场景、非目标清单与量化验收指标 |
| [ADR-0040](adr/adr-0040-v2-architecture.md) | 原生 3 节点 LangGraph、三级风险 HITL、粗粒度工具与双端架构 |
| [v2 工程规范](v2/engineering-standards.md) | 极简准则、严格 CI 门禁（Ruff / Mypy strict / Clippy）与评测规范 |
| [v0.3 基准快照](v2/baseline-v0.3.md) | 3,692 份线上真实 trace 的延迟、轮数与体量基线 |
| [v2 40 用例黄金评测报告](v2/eval-report-v2.md) | 同模型 `deepseek-v4.1-flash` 40/40 通过率与 v0.3 量化对比 |
| [双端 /api/v1/ 契约](v2/api-v1-contract.md) | 与 Rust 宿主共享的统一 REST、幂等键与 RAG Webhook 契约 |
| [生产灰度切换与回滚清单](cutover-checklist.md) | `saudade.site` 分阶段上线、健康检查与秒级回滚流程 |

## 开发、部署与运行契约

| 文档 | 覆盖范围 |
| --- | --- |
| [代码导读](code-reading.md) | 沿 LangGraph 三节点图、三级 HITL 与 RAG 同步链路定位代码 |
| [本地起步](getting-started.md) | 本地开发启动、环境变量与离线自测 |
| [配置导航](configuration.md) | 配置来源、LLM 提供商与可选扩展开关 |
| [身份与写入](identity-and-permissions.md) | 服务间断言校验、RBAC 角色边界与 `Idempotency-Key` |
| [聊天协议](chat-stream-protocol.md) | `/v2/chat/stream` 与 `/v2/chat/approval` SSE 事件规范 |
| [RAG](rag-design.md) | Hybrid RAG（BM25 + pgvector）、RRF 融合与增量事件同步 |
| [后台计划](scheduling.md) | 可选 DBOS 定时调度与扩展注册表契约 |
| [部署](deployment.md) | Linux/systemd 部署、Docker 镜像与升级指南 |
| [排障](troubleshooting.md) | `/health`、`/ready`、trace 定位与异常恢复 |
| [Wiki 首页](wiki/Home.md) | 面向使用与运维的任务导向知识库 |

## 仓库根目录文档

- [README](../README.md) · [中文说明](../README.zh-CN.md) · [协作规范](../CONTRIBUTING.md)
- [看板娘组件](../frontend/README.md) · [交互契约](../frontend/CHAT-UI.md) · [未来路线图](../ROADMAP.md)

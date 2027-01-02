# 文档导航

本目录维护 **Saudade Agent v2.1** 的架构决策（ADR）、Runs/SSE 运行时协议、工具风险策略、评测基线与运维指南（历史 v0.3 冻结快照见标签 `v0.3-prod-frozen`）。

## 双仓单一事实源（SSOT）分工

| 领域 | 真源仓库与文件 | 对端引用方式 |
| --- | --- | --- |
| 架构决策（ADR-0038 ~ ADR-0044） | 本仓 [docs/adr/README.md](adr/README.md) | 博客仓仅留链接指针 |
| Runs API / SSE 协议、工具风险分级与 Playbook | 本仓 [chat-stream-protocol.md](chat-stream-protocol.md)、[identity-and-permissions.md](identity-and-permissions.md) | 博客仓不重复维护 |
| HTTP `/api/v1/*` 接口契约与完整路由表 | `Saudade-Blog` [v2-api-contract.md](https://github.com/BigLeopardCat/Saudade-Blog/blob/main/docs/v2-api-contract.md) & [route-inventory.txt](https://github.com/BigLeopardCat/Saudade-Blog/blob/main/docs/route-inventory.txt) | 本仓 [docs/v2/api-v1-contract.md](v2/api-v1-contract.md) 仅留薄指针 |
| 跨仓 E2E 契约门禁 | 本仓 [scripts/ci/chat_stack.py](../scripts/ci/chat_stack.py)（8 项实测） | 博客仓 `deploy.yml` 固定 SHA 拉起校验 |

## 核心架构与决策

| 文档 | 覆盖范围 |
| --- | --- |
| [ADR 索引](adr/README.md) | 全量架构决策目录与状态总览 |
| [ADR-0040](adr/adr-0040-v2-architecture.md) | v2 双端联动极简架构、三级风险分级与粗粒度工具体系 |
| [ADR-0041](adr/adr-0041-v2.1-runtime-convergence.md) | v2.1 运行时收敛（已落地）：Agent 侧 Runs API 与可续传 SSE、`create_agent`、静态单轨风险工具与 Outbox 增量 RAG |
| [ADR-0042](adr/adr-0042-autonomous-steward.md) | 常驻管家与 `steward_*` 台账设计（深度运营收敛至外部 MCP，见 ADR-0043） |
| [ADR-0043](adr/adr-0043-async-operator-escalation-and-dual-plane-boundary.md) | 双面职责边界（Data Plane / Control Plane）、非阻塞异步升级与 0-Token 白名单预审（Phase 1–3 已全量落地） |
| [ADR-0044](adr/adr-0044-business-playbook-and-micro-tour-guidance.md) | 结构化业务 Playbook 知识库与任务级微聚光灯引导（已全量落地） |
| [PRD v2](v2/prd.md) | 产品定位、角色场景、非目标清单与量化验收指标 |
| [v2 工程规范](v2/engineering-standards.md) | 极简准则、严格 CI 门禁（Ruff `C901<=12` / `mypy --strict` / Clippy）与评测规范 |
| [v2 评测、红队与 SLO 对照报告](v2/eval-report-v2.md) | 76 条黄金评测、28 条红队对抗与线上 SLO 对照 |
| [RAG 基线与门控校准报告](v2/rag-baseline-v2.2.md) | 70 例 / 42 篇活语料消融（HNSW 512d）、8 档 Pareto 门控扫描与漂移治理规范 |
| [双端 /api/v1/ 契约（指针）](v2/api-v1-contract.md) | 指向宿主仓 `/api/v1/*` 单一事实源与跨仓 E2E 守卫入口 |
| [v0.3 基准快照](v2/baseline-v0.3.md) | 历史基线对照数据（3,685 份 trace） |
| [外部 MCP 与 OAuth 2.1 接入](mcp-integration.md) | Streamable HTTP `/mcp`、OAuth 2.1 Discovery/PKCE、策略分层、内置 Prompts 与 `pretriage` 规则 |
| [发布与回滚应急手册](runbooks/release-and-rollback.md) | 标准化发版门禁、灰度切换、密钥轮换协同与快速回滚 SOP |

## 开发、部署与运行契约

| 文档 | 覆盖范围 |
| --- | --- |
| [代码导读](code-reading.md) | 沿 `create_agent` 中间件、静态风险注册表、Runs API、DBOS 调度与 RAG 同步定位代码 |
| [本地起步](getting-started.md) | 本地开发启动、环境变量、离线单测与跨仓契约自测 |
| [配置导航](configuration.md) | 配置来源、LLM 提供商、RAG 开关与 DBOS / MCP 扩展配置 |
| [身份与写入](identity-and-permissions.md) | 服务间断言校验、分作用域委托令牌（`Tools` / `Background` / `Steward`）、RBAC 边界与确定性 `Idempotency-Key` |
| [Runs 与 SSE 流式协议](chat-stream-protocol.md) | 当前 v2.1 Runs API（`/v1/runs*`、`Last-Event-ID` 续流、HITL resume）与历史 v0.3 归档说明 |
| [RAG](rag-design.md) | PostgreSQL 单轨 Hybrid RAG（`tsvector` + `pgvector`）、RRF 融合与 Outbox 增量同步 |
| [后台计划与预审守护](scheduling.md) | DBOS v3.4 持久化定时调度、独立 Worker、`/api/v1/admin/automation-results` 投递与 ADR-0043 预审线程 |
| [部署](deployment.md) | Linux/systemd 部署（`saudade-agent` + `saudade-scheduler`）与 Docker 镜像 |
| [排障](troubleshooting.md) | `/health`、`/ready`、JSONL Trace 定位与异常恢复 |
| [Wiki 首页](wiki/Home.md) | 面向使用与运维的任务导向知识库 |

## 仓库根目录文档

- [README](../README.md) · [中文说明](../README.zh-CN.md) · [协作规范](../AGENTS.md) · [贡献指南](../CONTRIBUTING.md) · [安全策略](../SECURITY.md) · [第三方声明](../THIRD-PARTY.md)
- [看板娘组件](../frontend/README.md) · [交互契约](../frontend/CHAT-UI.md) · [演进路线图](../ROADMAP.md)

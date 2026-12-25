# 架构决策记录

| 决策 | 状态 |
| --- | --- |
| [ADR-0038：通用 Agent 长期架构与正式版优先级](adr-0038-general-agent-and-release-priorities.md) | **已采纳范围取舍（历史依据）**；通用任务协调暂不实施，主线已按 ADR-0040/0041 交付 |
| [ADR-0039：条件任务的预授权与后台执行](adr-0039-conditional-task-authorization.md) | **采纳设计（部分延续）**；定时调度已落地，通用条件委托写入暂缓 |
| [ADR-0040：Saudade v2 双端联动极简架构决策](adr-0040-v2-architecture.md) | **已落地主线（`v1.0.0`）**；取代 v0.3 叠层 Middleware、30 领域动态加载与平行后端路由 |
| [ADR-0041：v2.1 运行时收敛——Run 模型、单一状态真源与工具契约](adr-0041-v2.1-runtime-convergence.md) | **已落地主线（`v1.0.0`）**；Run 归属 Agent、Agent Protocol 子集、预编译 `create_agent`、工具按风险拆分、事件驱动单轨 RAG |
| [ADR-0042：管理员常驻管家（Autonomous Steward）架构设计](adr-0042-autonomous-steward.md) | **部分落地（由 ADR-0043 修订）**；Watchdog/台账/记忆/提案池已落地，深度运营与规划迁至外部 MCP |
| [ADR-0043：双面职责边界与非阻塞异步运营协作协议（Async Escalation Protocol）](adr-0043-async-operator-escalation-and-dual-plane-boundary.md) | **已采纳（Phase 1–3 全量落地）**；站内 Data Plane 与外部 MCP Control Plane 分工、共享 `steward_memory`、非阻塞异步升级、四层硬限流与 0-Token 确定性白名单预审/TTL 归档 |
| [ADR-0044：结构化业务 Playbook 知识库与任务级微聚光灯引导（Micro-Tour Guidance）](adr-0044-business-playbook-and-micro-tour-guidance.md) | **已采纳（Phase 1–3 已落地）**；四类知识单一真源边界、`browse_site(resource='kb')` 业务 SOP 检索与 `kind='task'` 按需微聚光灯引导 |

当前主线架构与实现契约见 [ADR-0040](adr-0040-v2-architecture.md)、[ADR-0041](adr-0041-v2.1-runtime-convergence.md)、[ADR-0043](adr-0043-async-operator-escalation-and-dual-plane-boundary.md)、[代码导读](../code-reading.md)、
[身份与写入](../identity-and-permissions.md)、[RAG](../rag-design.md)和[后台计划](../scheduling.md)。

旧 ADR 目录在文档整理提交 `b4e18338` 中移除，可从
[整理前的固定版本](https://github.com/BigLeopardCat/saudade-blog-agent/tree/538b84c56820979d8dbb49dcbf7ff0938a396c93/docs/adr)
查阅。历史决策记录当时的取舍，不能直接当作当前接口或配置说明。
新决策沿用编号；涉及取代或延期时明确状态，并保留可追溯入口。

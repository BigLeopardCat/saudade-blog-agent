# 架构决策记录

| 决策 | 状态 |
| --- | --- |
| [ADR-0038：通用 Agent 长期架构与正式版优先级](adr-0038-general-agent-and-release-priorities.md) | 已采纳范围取舍；通用任务协调暂不实施 |
| [ADR-0039：条件任务的预授权与后台执行](adr-0039-conditional-task-authorization.md) | 采纳设计；通用委托授权尚未实现，当前调度范围以 scheduling 为准 |
| [ADR-0040：Saudade v2 双端联动极简架构决策](adr-0040-v2-architecture.md) | **已采纳（v2 主线）**；取代 v0.3 叠层 Middleware、30 领域动态加载与平行后端路由 |
| [ADR-0041：v2.1 运行时收敛——Run 模型、单一状态真源与工具契约](adr-0041-v2.1-runtime-convergence.md) | **提议中（下一阶段）**；Run 归属 Agent、Agent Protocol 子集、预编译 `create_agent`、工具按风险拆分、事件驱动 RAG |
| [ADR-0042：管理员常驻管家（Autonomous Steward）架构设计](adr-0042-autonomous-steward.md) | **提议中（叠加在 ADR-0041 之上）**；离线感知、四级自主权矩阵、工作台账与运营记忆、注意力预算主动汇报 |
| [ADR-0043：双面职责边界与非阻塞异步运营协作协议（Async Escalation Protocol）](adr-0043-async-operator-escalation-and-dual-plane-boundary.md) | **提议中（衔接 ADR-0042）**；站内 Data Plane 与外部 MCP Control Plane 分工、共享 `steward_memory`、基于 `support_case` 的非阻塞异步升级与 KV Cache 友好回执注入、四层硬限流防打穿 |

当前 v2 架构与实现契约见 [ADR-0040](adr-0040-v2-architecture.md)、[代码导读](../code-reading.md)、
[身份与写入](../identity-and-permissions.md)、[RAG](../rag-design.md)和[后台计划](../scheduling.md)。

旧 ADR 目录在文档整理提交 `b4e18338` 中移除，可从
[整理前的固定版本](https://github.com/BigLeopardCat/saudade-blog-agent/tree/538b84c56820979d8dbb49dcbf7ff0938a396c93/docs/adr)
查阅。历史决策记录当时的取舍，不能直接当作当前接口或配置说明。
新决策沿用编号；涉及取代或延期时明确状态，并保留可追溯入口。

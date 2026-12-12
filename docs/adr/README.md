# 架构决策记录

| 决策 | 状态 |
| --- | --- |
| [ADR-0038：通用 Agent 长期架构与正式版优先级](adr-0038-general-agent-and-release-priorities.md) | 已采纳范围取舍；通用任务协调暂不实施 |
| [ADR-0039：条件任务的预授权与后台执行](adr-0039-conditional-task-authorization.md) | 采纳设计；通用委托授权尚未实现，当前调度范围以 scheduling 为准 |
| [ADR-0040：Saudade v2 双端联动极简架构决策](adr-0040-v2-architecture.md) | **已采纳（v2 主线）**；取代 v0.3 叠层 Middleware、30 领域动态加载与平行后端路由 |

当前 v2 架构与实现契约见 [ADR-0040](adr-0040-v2-architecture.md)、[代码导读](../code-reading.md)、
[身份与写入](../identity-and-permissions.md)、[RAG](../rag-design.md)和[后台计划](../scheduling.md)。

旧 ADR 目录在文档整理提交 `b4e18338` 中移除，可从
[整理前的固定版本](https://github.com/BigLeopardCat/saudade-blog-agent/tree/538b84c56820979d8dbb49dcbf7ff0938a396c93/docs/adr)
查阅。历史决策记录当时的取舍，不能直接当作当前接口或配置说明。
新决策沿用编号；涉及取代或延期时明确状态，并保留可追溯入口。

# 仓库协作规则（v2 重构主线）

本文件供人类开发者与各 AI 编码助手共享。v2 架构与设计约束以 [PRD v2](docs/v2/prd.md)、[ADR-0040](docs/adr/adr-0040-v2-architecture.md)、[v2 工程规范](docs/v2/engineering-standards.md) 和 [路线图](ROADMAP.md) 为准。

## 1. v2 反过度工程与模型优先铁律

- **禁止在旧框架上叠加补丁**：v0.3 已冻结至 `v0.3-prod-frozen`；`v2` 分支只建设教科书级原生 LangGraph（`StateGraph` + `AsyncPostgresSaver` + 原生 `interrupt()`），不新增 `AgentMiddleware` 叠层或平行 Session 状态机。
- **复杂度与工具红线**：核心运行时代码 ≤ 1,200 行；内置核心工具 ≤ 20 个，参数扁平直观，禁止恢复 `load_*_info_tools` 动态加载器。
- **禁止单用例 Prompt 补丁**：遇错优先改善工具返回值（LLM 友好 Markdown）、扁平化参数与后端聚合接口，最后才微调原则型 Prompt。
- **全程真流式 + 稳定缓存前缀**：严禁 `suppress_output` 憋字或整段覆盖模型回答；同一角色会话内 System Prompt 与工具列表保持静态以吃满 `deepseek-v4.1-flash` Prompt Cache；只读工具默认并发执行，禁止串行锁。
- **三层风险分级（不滥用 HITL）**：Tier 0 只读直出；Tier 1 低风险可逆写直接执行并返回清晰回执；仅 Tier 2 高危/不可逆/批量/广域写触发 LangGraph 原生 `interrupt()` 确认卡 + `Idempotency-Key` 幂等落库。
- **扩展能力必须解耦**：IoT（MCP Server）、AI 生图、DBOS 定时委托一律作为可选扩展/MCP 挂载，不得耦合核心对话链路。

## 2. 质量门禁与测试边界

- 新建 v2 核心模块直接执行严格静态检查：Ruff `C901 <= 12`、`PLR0915 <= 50`、`mypy --strict` 零报错，不使用 baseline 豁免旧债。
- 测试聚焦外部契约与用户行为（鉴权拒绝、分级写入、HITL 幂等、SSE 流式、端到端成功率），不锁死内部私有实现细节。
- 离线单测默认禁网（`--disable-socket`），不读取生产 `.env` 或连接生产库。

## 3. 工作区、双仓联动与运行环境安全

- 维护机同时是生产服务器：严禁在本机执行重型全量构建，优先定向离线检查，完整矩阵交给 CI。
- 生产始终从 `/srv/saudade-agent/releases/<sha>` 启动，不从开发工作树启动；Agent 永不持有博客登录签发密钥。
- 与 `Saudade-Blog` 的 API/SSE/鉴权契约变更需在双仓 `v2` 分支配套同步。
- 短命功能分支从 `v2` 切出，合并后立即删除；临时 `git worktree` 交付即清，禁止在 `/tmp` 留存孤儿工作树。
- 凭据、trace 与个人私有资料（如未跟踪笔记）严禁提交进 Git。

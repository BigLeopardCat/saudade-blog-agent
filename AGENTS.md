# 仓库协作规则

本文件供人类开发者与各 AI 编码助手共享。主线（`main`）架构与设计约束以 [ADR 索引](docs/adr/README.md)（重点 [ADR-0040](docs/adr/adr-0040-v2-architecture.md)、[ADR-0041](docs/adr/adr-0041-v2.1-runtime-convergence.md)、[ADR-0043](docs/adr/adr-0043-async-operator-escalation-and-dual-plane-boundary.md)、[ADR-0044](docs/adr/adr-0044-business-playbook-and-micro-tour-guidance.md)）、[工程规范](docs/v2/engineering-standards.md) 和 [路线图](ROADMAP.md) 为准。

## 1. 反过度工程与模型优先铁律

- **原生框架优先**：核心对话内核只建设原生 LangGraph（`create_agent` + `AsyncPostgresSaver` + 原生 `interrupt()` + Runs API 状态机），不新增平行 Session 状态机或无必要的自定义 Middleware 叠层。
- **复杂度与工具红线**：内置核心工具保持粗粒度与扁平参数，禁止恢复 `load_*_info_tools` 动态加载器。
- **禁止单用例 Prompt 补丁**：遇错优先改善工具返回值（LLM 友好 Markdown）、扁平化参数与后端聚合接口，最后才微调原则型 Prompt。
- **全程真流式 + 稳定缓存前缀**：严禁憋字或整段覆盖模型回答；同一角色会话内 System Prompt 与工具列表保持静态以最大化 Prompt Cache 命中；只读工具默认并发执行，禁止串行锁。
- **三层静态单轨风险分级（1 Tool = 1 Static Risk Tier）**：Tier 0 只读直出；Tier 1 低风险可逆写直接执行并返回清晰回执；凡涉及删除、风控、全站广播、付费生图、硬件指令的 Tier 2 高危动作必须拆分为独立 Tier 2 工具，由 `ToolRegistry.interrupt_map()` 静态驱动 LangChain `HumanInTheLoopMiddleware`（禁用假动态参数升级，由 CI Schema-Policy 契约单测守卫阻断回退）。
- **双面职责与扩展解耦**：站内对话（Data Plane）面向公网多角色、追求低 TTFT 与小爆炸半径；外部博客运营 MCP（Control Plane）与 IoT MCP、DBOS 调度一律解耦挂载，共享 `steward_memory` / `steward_ledger` / `steward_proposal`。

## 2. 质量门禁与测试边界

- **统一本地校验入口**：提交前运行 `./scripts/dev/verify.sh`（一键执行 Ruff + `mypy --strict` + 离线全量单测 + 看板娘 pin 漂移提醒；发版前可加 `--full`）。
- 核心模块执行严格静态检查：Ruff `C901 <= 12`、`PLR0915 <= 50`、`mypy --strict` 零报错，不使用 baseline 豁免旧债。
- 测试聚焦外部契约与用户行为（鉴权拒绝、分级写入、HITL 幂等、SSE 断线续流、Playbook/微导览契约、端到端成功率），不锁死内部私有实现细节。
- 离线单测默认禁网（`--disable-socket`），不读取生产 `.env` 或连接生产库。
- 涉及架构/跨仓契约/安全策略的 L3 变更，先落 `docs/adr/` 达成一致再分批实现，落地后回写 ADR 状态。

## 3. 工作区、双仓联动与运行环境安全

- 维护机同时是生产服务器：严禁在本机执行重型全量构建，优先定向离线检查，完整矩阵交给 CI（`.github/workflows/ci.yml`）。
- 生产始终从发布目录启动，不从开发工作树启动；Agent 永不持有博客登录签发密钥，跨域内部签名密钥按域独立配置。
- 与 `Saudade-Blog` 的 API/SSE/鉴权契约变更需在双仓 `main` 主线配套同步，并遵守**跨仓单一事实源（SSOT）分工**：本仓维护 ADR（`docs/adr/`）、Runs/SSE 协议、工具风险策略与 Playbook；`Saudade-Blog` 维护 HTTP `/api/v1/*` 契约（`docs/v2-api-contract.md`）与路由清单（`docs/route-inventory.txt`），跨仓只留指针链接、不复制接口表。
- 提交信息、PR 标题与 PR 正文统一使用英文 Conventional Commits（标题 ≤ 60 字符）。
- 短命功能分支从 `main` 切出，合并后立即删除；临时 `git worktree` 交付即清，禁止在 `/tmp` 留存孤儿工作树。
- 凭据、trace 与个人私有资料严禁提交进 Git。

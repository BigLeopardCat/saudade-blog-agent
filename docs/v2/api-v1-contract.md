# Saudade v2 双端共享 `/api/v1/` API 契约（SSOT 指针）

> **单一事实源声明**：`/api/v1/*` 全部 HTTP 路由、鉴权域、请求/响应信封与错误码的唯一事实源维护于宿主仓 `Saudade-Blog`，本仓不再复制维护第二份端点清单以避免文档漂移：
> - **业务契约规范**：[Saudade-Blog/docs/v2-api-contract.md](https://github.com/BigLeopardCat/Saudade-Blog/blob/main/docs/v2-api-contract.md)
> - **自动守卫路由清单**：[Saudade-Blog/docs/route-inventory.txt](https://github.com/BigLeopardCat/Saudade-Blog/blob/main/docs/route-inventory.txt)（由 Rust `route_inventory` 测试自动校验）

## 本仓消费边界与校验入口

- **业务工具与后台投递**：`agent/v2/tools/` 与 `agent/scheduling/worker.py` 已全量迁移至 `/api/v1/*`（零 `/api/protect*` 旧路径残留）。
- **静态风险分级**：`agent/v2/policy.py` 与 `agent/v2/registry.py` 执行严格单轨（`1 Tool = 1 Static Risk Tier`），由 `tests/v2/test_policy_and_prompt.py` 反射守卫全部非 Tier 2 工具 Schema。
- **Runs API / SSE 对话网关**：见本仓 [chat-stream-protocol.md](../chat-stream-protocol.md) 与 [ADR-0041](../adr/adr-0041-v2.1-runtime-convergence.md)。
- **跨仓 E2E 门禁**：[scripts/ci/chat_stack.py](../../scripts/ci/chat_stack.py)（在 `Saudade-Blog` CI 中使用真实 Rust 二进制 + PostgreSQL + FastAPI Agent 执行 8 项端到端契约演练）。

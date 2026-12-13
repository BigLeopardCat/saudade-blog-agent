# Saudade v2 双端共享 `/api/v1/` API 契约（引用）

本契约真源维护于宿主仓 `Saudade-Blog` 的 [docs/v2-api-contract.md](https://github.com/BigLeopardCat/Saudade-Blog/blob/main/docs/v2-api-contract.md)，Python Agent 侧所有内置工具、DBOS Worker、RAG 增量同步接收端及 v2 聊天接口均严格按该契约实现，并由 [scripts/ci/chat_stack.py](../../scripts/ci/chat_stack.py)（8 项跨仓 E2E 契约）持续门禁校验。

## 关键接口总览

- **公开聚合读**：`GET /api/v1/public/articles`、`GET /api/v1/public/articles/{id}`、`GET /api/v1/public/site-overview`
- **个人域**：`GET /api/v1/me/inbox`、`GET /api/v1/me/activity`、`POST|DELETE /api/v1/me/favorites/{id}`、`POST /api/v1/me/notifications/read`、`POST /api/v1/me/messages/read`、`DELETE /api/v1/me/notifications`
- **管理员聚合读**：`GET /api/v1/admin/{overview,diagnostics,reports,articles,articles/{id},gallery,moderation,accounts,todos,announcements}`
- **管理员统一写（全量支持 `Idempotency-Key`）**：
  - 文章：`POST /api/v1/admin/articles`（新建草稿）、`PATCH /api/v1/admin/articles/{id}`（局部编辑）、`POST /api/v1/admin/articles/actions`
  - 图库：`POST /api/v1/admin/gallery/actions`（建/删空目录、移动、收藏、改元数据、设文章封面、引用保护安全删除）
  - 运营：`POST /api/v1/admin/moderation/actions`、`/api/v1/admin/taxonomy/*`、`/api/v1/admin/announcements`、`/api/v1/admin/todos`、`/api/v1/admin/accounts/{id}/action`
- **RAG 增量同步**：Rust 推送 `POST /internal/v1/rag/events`（HMAC-SHA256 验签）；冷启动/增量拉取 `GET /api/v1/internal/rag/articles`
- **v2 精简 SSE 与审批恢复**：`/api/v1/chat/stream`、`/api/v1/chat/approval`（SSE 事件：`token`、`tool_start`、`tool_end`、`client_action`、`approval_request`、`done`、`error`）以及 `/tasks/confirmation`、`/automations`、`/automations/control`

# Saudade v2 双端共享 `/api/v1/` API 契约（引用）

本契约真源维护于宿主仓 `Saudade-Blog` 的 `docs/v2-api-contract.md`（`v2` 分支），Python Agent 侧所有内置工具、RAG 同步接收端及 v2 聊天接口均严格按该契约实现与校验。

关键接口总览：
- 公开聚合读：`GET /api/v1/public/articles`、`GET /api/v1/public/articles/{id}`、`GET /api/v1/public/site-overview`
- 个人域：`GET /api/v1/me/inbox`、`GET /api/v1/me/activity`、`POST|DELETE /api/v1/me/favorites/{id}`、`POST /api/v1/me/notifications/read`、`POST /api/v1/me/messages/read`、`DELETE /api/v1/me/notifications`
- 管理员域：`GET /api/v1/admin/{overview,articles,moderation,accounts,todos,announcements}` 与统一写端点（全量支持 `Idempotency-Key`）
- RAG 增量同步：Rust 推送 `POST /internal/v1/rag/events`（HMAC 验签）；冷启动/兜底拉取 `GET /api/v1/internal/rag/articles`
- v2 精简 SSE 事件：`token`、`tool_start`、`tool_end`、`client_action`、`approval_request`、`done`、`error`

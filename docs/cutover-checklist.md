# Saudade Site v2 灰度切换与回滚清单

本清单用于将生产站点 `saudade.site` 从冻结的 `v0.3-prod-frozen` 安全切换至 `v2`（Rust `/api/v1/*` + Python 原生 LangGraph v2 + Live2D 新挂件），并确保异常时可在 **30 秒内零数据丢失回滚**。

---

## 1. 切换前就绪核对（Pre-Flight Checks）

1. **Git 基线与冻结标签确认**
   - `Saudade-Blog` 与 `saudade-blog-agent` 均已在远端 `v2` 分支通过最新 `v2 Rust CI` / `v2 Python CI`（含 `v2-frontend`）。
   - 双仓的 `v0.3-prod-frozen` 标签与当前 `/srv/saudade-blog/`、`/srv/saudade-agent/current` 二进制目录保留完好，**切换过程中不删除旧版发布目录**。
2. **环境变量检查（`/etc/saudade/blog-runtime.env` 与 `agent-runtime.env`）**
   - 确认双方共享同一个 `AGENT_ASSERTION_SECRET`。
   - 确认 `AGENT_INTERNAL_BASE=http://127.0.0.1:8010`（或实际端口）。
   - 确认 `RAG_WEBHOOK_SECRET` 与 `BLOG_INTERNAL_API_BASE` 已配置，确保文章增删改触发增量 RAG 失效。
   - 确认 `CHECKPOINT_DSN` 指向独立 Agent 数据库（非博客业务库），`AsyncPostgresSaver` 将在启动时自动建表。
3. **PostgreSQL 迁移幂等检查（`0040_api_idempotency.sql`）**
   - 该迁移仅新增 `api_idempotency_keys` 幂等记录表，**不修改或删除任何 v0.3 业务表**，可在切换前安全提前执行。
   ```sh
   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f scripts/migration/pg/0040_api_idempotency.sql
   ```
4. **低内存构建注意事项（3.6 GiB 服务器）**
   - 切勿在生产节点直接全量 `cargo build` / `vite build`；请使用 CI 构建好的 Release 产物或先停止非关键构建缓存后分步发布。

---

## 2. 分阶段灰度发布步骤（Staged Cutover）

### 阶段 A：部署 Python Agent v2（`saudade-agent`）
1. 在独立版本目录 `/srv/saudade-agent/releases/<v2-sha>/` 准备锁定的 `.venv`（`uv sync --locked --no-dev`）。
2. 指向 `current` 软链并重启 `systemctl restart saudade-agent`。
3. 验证本地探针：
   ```sh
   curl -fsS http://127.0.0.1:8010/health
   curl -fsS http://127.0.0.1:8010/ready
   ```
   确认返回 `"runtime": "langgraph-v2"`、`"agent_ready": true`、`"checkpoint_backend": "AsyncPostgresSaver"`。

### 阶段 B：部署 Rust 后端 `/api/v1/*` 与新版 Live2D 挂件（`saudade-rust`）
1. 同步 `frontend/widget.lock.json` 指向新版 `saudade-blog-agent` v2 提交并构建前端资源（含 `/live2d-widgets/chat-stream.js` 与 `chat-protocol.js`）。
2. 切换 Rust 发行二进制并执行 `systemctl restart saudade-rust`。
3. 核对关键接口可用：
   - 公开聚合：`GET /api/v1/public/site-overview`、`GET /api/v1/public/articles`
   - SSE 流式对话：`POST /api/v1/chat/stream`（登录后发送 `你好` 验证 `token` 与 `done` 事件）
   - 三级 HITL：访客导航（Tier 0 直执行）、个人收藏（Tier 1 幂等直执行无弹窗）、管理员删文（Tier 2 弹出确认卡，拒绝后 0 写入、批准后 1 次写入）

---

## 3. 秒级回滚方案（Instant Rollback）

若上线后观察到模型异常、SSE 中断或前端兼容问题，按以下步骤立即回滚至 `v0.3-prod-frozen`：

1. 将 `/srv/saudade-agent/current` 软链切回上一版 `v0.3-prod-frozen` 发布目录并重启：
   ```sh
   sudo ln -sfn /srv/saudade-agent/releases/<v0.3-sha> /srv/saudade-agent/current
   sudo systemctl restart saudade-agent
   ```
2. 将 `/srv/saudade-blog/` 二进制与前端 `dist/` 切回 `v0.3-prod-frozen` 备份目录并重启 `sudo systemctl restart saudade-rust`。
3. **无需回滚数据库**：`0040_api_idempotency.sql` 与 `AsyncPostgresSaver` checkpoint 表均与 v0.3 完全隔离互不干扰。

# 外部 Blog MCP 与 OAuth 2.1 接入指南

`saudade-blog-agent` 内置 **Streamable HTTP MCP Server**（`/mcp`）与符合 RFC 9728 / 8414 / 7591 的轻量级 **OAuth 2.1 授权服务**（`/mcp/oauth/*`），用于让外部受控客户端（如 Gemini、Claude、ChatGPT 或自研运营工作流）以站长身份安全管理博客内容、客服工单与运营巡检，无需暴露 SSH、代码仓库或数据库直连权限。

---

## 1. 安全模型与认证方式

### 1.1 OAuth 2.1（推荐，面向浏览器/云端 MCP 客户端）

- **Discovery 端点**：
  - `GET /.well-known/oauth-protected-resource`（RFC 9728）
  - `GET /.well-known/oauth-authorization-server`（RFC 8414）
- **动态客户端注册（RFC 7591）**：`POST /mcp/oauth/register`
  - 仅支持公开客户端（`token_endpoint_auth_method: "none"`）+ 强制 **PKCE `S256`**；
  - `redirect_uri` 必须为 `https://`（或本机 `http://localhost` / `127.0.0.1`）且主机名严格命中 `MCP_OAUTH_ALLOWED_REDIRECT_HOSTS` 白名单；
  - 当配置 PostgreSQL（`CHECKPOINT_DSN`）时，已注册客户端持久化在 `mcp_oauth_clients` 表，服务重启不丢失；重启前已注册的合格式 `mcp_<24hex>` 客户端在命中重定向白名单时亦会一次性自动绑定恢复。
- **用户批准（`/mcp/oauth/authorize`）**：
  - 严格校验 `Origin` + `SameSite=Lax` HttpOnly CSRF Cookie，并附带 `X-Frame-Options: DENY` 与 `Content-Security-Policy: frame-ancestors 'none'` 防点击劫持；
  - 需站长输入 `MCP_BLOG_API_TOKEN` 口令（5 次/5 分钟/IP 失败限流），确认后签发一次性短命授权码（180 秒）。
- **令牌签发与轮换（`/mcp/oauth/token`）**：
  - 使用独立密钥 `MCP_OAUTH_SIGNING_SECRET` 签发 HMAC-SHA256 访问令牌（`saudade_oa_*`，有效期 1 小时）与刷新令牌（`saudade_or_*`，有效期 14 天）；
  - 每次 `refresh_token` 轮换均在 PostgreSQL `mcp_oauth_revoked_jti` 原子落库作废旧 `jti`（数据库不可用时 Fail-Closed 返回 503），防止重放复活；
  - `/mcp` 端强制校验 `scope == "blog:admin"`，并保留对非 OAuth 静态头 `Authorization: Bearer <MCP_BLOG_API_TOKEN>` 的兼容（同样按 IP 限流）。

### 1.2 宿主机委托链路（零长期登录密钥）

Agent 进程不持有博客登录 `JWT_SECRET` 或 `BLOG_DELEGATION_SECRET`。每次 MCP 调用需要访问博客 `/api/v1/*` 时，通过 `MCP_MINT_SECRET` 签名请求宿主 `POST /api/v1/internal/mcp/mint-delegation` 换取短命 `Scope::Steward` 委托令牌（仅内存缓存，绝不落盘），权限严格受限于宿主 `STEWARD_READS` + 受控写白名单。

---

## 2. 策略档位与环境变量

在服务端运行环境文件配置：

```dotenv
# 站长授权口令（32+ 字节随机值，也可用作静态 Bearer）
MCP_BLOG_API_TOKEN=<random-32-bytes>
# OAuth 访问/刷新令牌独立签名密钥（不得复用其他密钥）
MCP_OAUTH_SIGNING_SECRET=<random-32-bytes>
# 允许的 OAuth 回调主机白名单（默认已包含 Gemini 的 oauth-redirect.googleusercontent.com）
MCP_OAUTH_ALLOWED_REDIRECT_HOSTS=gemini.google.com,aistudio.google.com,vertexaisearch.cloud.google.com,oauth-redirect.googleusercontent.com,claude.ai,chatgpt.com,localhost,127.0.0.1
# 绑定的宿主管理员 UID
MCP_BLOG_ADMIN_UID=1
# 工具开放策略：read_only（默认） | standard | full
MCP_BLOG_POLICY=read_only
# 是否开放破坏性工具（默认 false，仅在 policy=full 且显式开启时暴露）
MCP_BLOG_ALLOW_DESTRUCTIVE=false
```

| `MCP_BLOG_POLICY` | 开放范围 | 适用场景 |
| :--- | :--- | :--- |
| `read_only`（默认） | 全部只读查询、日报（`ops_daily_brief`）、内容审计（`ops_content_audit`）、统计报表（`admin_report` 含 `support` / `r2`） | 只读监控、周报生成 |
| `standard` | 在 `read_only` 基础上开放低风险可逆写（起草/润色文章、说说、审核、待办、图库整理、**图片上传入库并设封面 `ops_upload_gallery_image`**、`ops_memory`、异步升级审批） | 日常内容与运营助手 |
| `full` + `ALLOW_DESTRUCTIVE=true` | 额外开放高影响工具（永久删除、账号风控、发布/修改公告、公开回复评论、付费 AI 生图、定时执行写任务 `schedule_action`、取消定时任务） | 站长全权运营工作台 |

---

## 3. 内置运营工具、Prompts 与 0-Token 预审规则

### 3.1 内置 6 个标准 MCP Prompts

1. `daily_ops_brief` — 一屏站点运营巡检简报（支持可选 `days`）
2. `write_and_publish` — 草稿优先的文章创作、局部润色与 AI 封面工作流
3. `moderation_triage` — 评论、河灯、工单与额度申请防注入隔离审核
4. `escalation_triage` — 异步运营协作申请队列审批与 `pretriage.quota_adjust` 规则巡检
5. `content_seo_audit` — 旧文缺摘要/缺封面/草稿积压体检
6. `feedback_and_roadmap` — 聚合用户反馈与检索盲区，输出改进建议

### 3.2 `ops_memory` 配置 ADR-0043 0-Token 自动预审规则

`saudade-scheduler` 中的 0-Token 白名单预审守护线程默认 **Fail-Closed**。站长可通过 MCP 或站内管理员对话调用 `ops_memory` 写入规则显式开关：

```json
{
  "action": "set",
  "kind": "rule",
  "key": "pretriage.quota_adjust",
  "content": "{\"enabled\": true, \"min_quota_used\": 1, \"max_auto_per_30d\": 2}"
}
```

- 将 `"enabled"` 设为 `false` 或删除该条目即可立即恢复全量人工审批；
- 每次自动放行或站长手动审批均会写入 `ops_audit_log`（归类为 `support`）；
- 同样支持通过 `ops_memory(action="set", kind="directive", key=..., content=..., ttl_hours=...)` 向站内 Agent 下发带自动过期的临时行为指导，写入或删除会通过 `on_memory_changed` 回调实时失效运行期指令缓存；
- 调用 `ops_proposals(action="draft_pending")` 可触发 **Steward L3 离线草稿引擎**（只读不自动发送）：自动拉取待回复工单与待审评论、拦截注入载荷、结合站内混合 RAG 检索相关文章并草拟回复提案，交由站长在 MCP 或后台审阅后决定是否发送。

### 3.3 行业标准二进制图片上传（零 Base64 瓶颈）

云端 MCP 客户端（如 Gemini 网页/手机端）无法将数 MB 图片编码成 Base64 塞入 JSON-RPC 工具参数。本服务提供三种标准二进制上传路径（均支持最高 20 MiB 与魔数验图，严格拒绝 SVG）：

1. **一次性预签名上传链接（推荐，Gemini 零摩擦）**：
   - 模型调用 `ops_upload_gallery_image(action="create_upload_link", storage="r2", folder_id=3, article_id=42)` 获取 15 分钟有效的一次性链接 `https://<your-domain>/mcp/uploads/<ticket_id>?sig=<hmac>`；
   - 站长点开链接后可直接 **`Ctrl+V` 粘贴剪贴板图片**、拖拽或手机选图，以标准 `multipart/form-data` 直传并自动完成相册归档与设封面；
   - 模型调用 `ops_upload_gallery_image(action="check_ticket", ticket_id=...)` 立即取回 `image_id` 与公网 URL。
2. **Bearer 认证标准 Multipart REST 端点（适合脚本 / CLI / 自动化）**：
   - `POST https://<your-domain>/mcp/uploads/direct`（携带 `Authorization: Bearer <token>`，表单字段 `file` + 可选 `storage`/`folder_id`/`display_name`/`description`/`favorite`/`article_id`/`cover_fit`）。
3. **公网 HTTPS 图链拉取**：
   - `ops_upload_gallery_image(action="upload", image_url="https://...")` 经防 SSRF 校验后直接流式拉取入库。

---

## 4. 连接 Gemini 自定义 MCP 检查清单

1. 确保反向代理将 `/.well-known/oauth-*`、`/mcp/oauth/*`、`/mcp/uploads/`（建议 `client_max_body_size 22m`）与 `/mcp` 转发至 Agent 服务，且保留 `X-Forwarded-Proto`、`X-Forwarded-Host`、`X-Real-IP`；
2. 确认 `TRUSTED_PROXY_CIDRS` 包含反向代理地址（默认 `127.0.0.1/32,::1/128`）；
3. 确认 `MCP_OAUTH_ALLOWED_REDIRECT_HOSTS` 包含 `oauth-redirect.googleusercontent.com`（默认值已内置）；
4. 在 Gemini 添加自定义 MCP 端点 `https://<your-domain>/mcp`，按 OAuth 弹窗提示输入站长 `MCP_BLOG_API_TOKEN` 即可完成授权。

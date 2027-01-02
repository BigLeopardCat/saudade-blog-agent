# 按角色与风险分级认识 Agent v2.1 能力

Saudade Agent v2.1 按真实登录角色静态绑定工具（零 `load_*` 动态菜单、零越权暴露），并遵循**单轨静态风险分级（ADR-0041）**：所有高危/不可逆/广域写操作均独立拆分为 **Tier 2** 工具，经由 LangGraph 原生 `HumanInTheLoopMiddleware` 弹出中文确认卡后才执行；低风险可逆操作归属 **Tier 1**，携带确定性 `Idempotency-Key` 直接执行并返回回执。

## 1. 游客可用（Tier 0 只读与前端交互）

| 能力 | 风险层级 | 说明与示例 |
| --- | :---: | --- |
| **Hybrid RAG 文章检索**（`search_articles`） | Tier 0 | PostgreSQL `tsvector` + `pgvector` 单轨 RRF 检索，附真实 `/article/{id}` 链接 |
| **文章全文与章节精读**（`read_article`） | Tier 0 | 读取公开文章正文、目录或指定章节 |
| **站点导览与业务知识库**（`browse_site`） | Tier 0 | 查公告/说说/分类标签/关于/FAQ、检索结构化 Playbook（`resource='kb'`，ADR-0044）与交互式导览清单（`resource='tours'`） |
| **页面直达、导览与钓鱼入口**（`page_action`） | Tier 0 | 切换日夜模式、跳转站内路由、启动微聚光灯导览（`action='tour'`）或打开钓鱼小游戏 |

## 2. 已登录用户新增（本人数据与自助服务）

| 能力 | 风险层级 | 说明与示例 |
| --- | :---: | --- |
| **个人信箱与动态**（`my_inbox` / `my_activity`） | Tier 0 | 查本人通知/站内信（敏感安全通知正文按脱敏边界隔离）、收藏、评论与河灯留言 |
| **个人可逆操作**（`my_action`） | Tier 1 | 收藏/取消收藏、标已读、申请额度重置、领取或祈求钓鱼鱼饵等 |
| **客服咨询、工单与评分**（`my_support`） | Tier 1 | 查站内帮助、发起或回复工单、查进度、弹出服务满意度评分卡 |
| **异步运营协作申请**（`request_operator_decision`） | Tier 1 | 需站长审批或超权限事项的非阻塞异步升级（ADR-0043），可由后台 0-Token 白名单预审或站长离线处理 |
| **删除本人通知**（`my_delete_notifications`） | **Tier 2** | 永久删除本人通知副本（弹出确认卡） |

## 3. 管理员新增（站点运营、写作与可选扩展）

| 能力 | 风险层级 | 说明与示例 |
| --- | :---: | --- |
| **运营总览、主机诊断与多维报表**（`admin_overview` / `admin_diagnostics` / `admin_report`） | Tier 0 | 查近期流量与待审队列、服务器 CPU/内存/磁盘、文章/用户/周期排行、客服工单统计（`support`）与 R2 容量（`r2`） |
| **后台资源检索**（`admin_list`） | Tier 0 | 查文章（含草稿/私密）、待审评论/河灯、账号、说说、待办、公告与图库相册 |
| **常规可逆管理写入** | Tier 1 | 文章起草/局部润色/上下架与置顶（`admin_edit_article` / `admin_manage_article`）、说说发布与更新（`admin_manage_talk`）、审核通过/驳回（`admin_moderate`）、分类标签与待办（`admin_manage_taxonomy` / `admin_manage_todo`）、图库整理与设封面（`admin_manage_gallery`）、解冻/解禁/发通知/重置额度（`admin_manage_account`）、AI 生图选项与入库（`admin_image_generation`） |
| **运营记忆与异步升级审批**（`ops_memory` / `ops_list_escalations` / `ops_resolve_escalation`） | Tier 0 / Tier 1 / **Tier 2** | 查记忆与待审队列为只读；写入/删除 `ops_memory`（含 `pretriage.quota_adjust` 与带 TTL 的临时行为指令 `directive`）为 **Tier 2** 确认写，变更实时失效运行期缓存 |
| **高危/不可逆/广域写操作** | **Tier 2** | 永久删除（`admin_delete_records`）、冻结/禁言/改角色（`admin_sanction_account`）、发布或修改置顶全站公告（`admin_publish_announcement`）、以站长身份公开回复评论（`admin_reply_comment`）、付费 AI 生图（`generate_image`）——均强制弹中文确认卡（其中高危项锁定于不可降级 `safety_floor`） |
| **可选 DBOS 后台定时任务**（`manage_schedule` / `schedule_action` / `cancel_schedule`） | Tier 1 / **Tier 2** | 查询/提醒与简报新建/启停/试跑直执行；定时执行写动作（`schedule_action`，支持周期与一次性 `run_at`）锁定于 `safety_floor` 强制确认；永久取消独立拆分为 Tier 2 `cancel_schedule` |
| **可选 IoT MCP 扩展**（`iot_*`） | Tier 0–2 | 查设备/遥测直出，OLED 显示为 Tier 1，真实硬件指令与未知外部 MCP 工具 Fail-Closed 为 Tier 2 |

> 受限角色 `zako` 仅开放自由对话，不绑定任何站内工具。
> 外部 AI 客户端（如 Gemini）接入请见 [外部 Blog MCP 与 OAuth 2.1 接入指南](../mcp-integration.md)。

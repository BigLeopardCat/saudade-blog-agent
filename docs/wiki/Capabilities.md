# 按角色与风险分级认识 Agent v2 能力

Saudade Agent v2 按真实登录角色静态绑定工具（零 `load_*` 动态菜单、零越权暴露），所有写操作遵循 **Tier 0 / Tier 1 / Tier 2** 三级风险策略。

## 1. 游客可用（4 个只读与前端交互工具）

| 能力 | 风险层级 | 示例说法 |
| --- | :---: | --- |
| **Hybrid RAG 文章检索**（`search_articles`） | Tier 0 | “帮我找三篇讲 PostgreSQL 事务的文章并附链接” |
| **文章全文与章节精读**（`read_article`） | Tier 0 | “读一下这篇文章关于幂等性的那节，总结核心思路” |
| **站点导览**（`browse_site`） | Tier 0 | “最近有哪些新公告、分类标签和说说？” |
| **页面直达控制**（`page_action`） | Tier 0 | “帮我切换夜间模式并打开关于页面” |

## 2. 已登录用户新增（+3 工具，共 7 个）

| 能力 | 风险层级 | 示例说法 |
| --- | :---: | --- |
| **个人信箱与动态**（`my_inbox` / `my_activity`） | Tier 0 | “我有几条未读通知？帮我看下我收藏过的文章” |
| **个人可逆操作**（`my_action`） | Tier 1 | “收藏文章 #42” / “把未读通知全部标为已读”（带幂等键直接执行） |
| **删除个人通知**（`my_action(delete_notification)`） | Tier 2 | “删除通知 #15”（弹出确认卡） |

## 3. 管理员新增（+12 核心工具，共 19 核 + 可选扩展）

| 能力 | 风险层级 | 说明与示例 |
| --- | :---: | --- |
| **运营总览、主机诊断与多维报表**（`admin_overview` / `admin_diagnostics` / `admin_report`） | Tier 0 | 查近 7 天阅读、待审队列、服务器 CPU/内存/磁盘与周/月/年流量排行 |
| **后台资源检索**（`admin_list`） | Tier 0 | 查文章（含草稿/私密）、待审评论/留言、账号、待办、公告及**图库相册（`gallery`）** |
| **文章轻量管理**（`admin_manage_article`） | Tier 1 / Tier 2 | 单篇置顶/改标签直执行；发布/下架/删除/批量操作弹出确认卡 |
| **文章草稿起草与润色**（`admin_edit_article`） | **Tier 2** | 管理员可用 `read_article` 读草稿，调用 `admin_edit_article` 建草稿或更新正文，始终先确认、绝不自动公开 |
| **图库相册整理与设封面**（`admin_manage_gallery`） | Tier 1 / Tier 2 | 建目录、单张移动/收藏/改名/设文章封面直执行；批量移动/收藏、删空目录与删图弹确认卡，删图自带引用拦截 |
| **分类标签 / 待办管理**（`admin_manage_taxonomy` / `admin_manage_todo`） | Tier 1 / Tier 2 | 新建、完成、重开、改期直执行；删除操作弹确认卡 |
| **内容审核 / 全站公告 / 账号风控**（`admin_moderate` / `admin_manage_announcement` / `admin_manage_account`） | **Tier 2** | 均强制弹出中文确认卡后携带确定性 `Idempotency-Key` 写入 |
| **可选 DBOS 后台定时任务**（`manage_schedule`） | Tier 0 / Tier 2 | `list` 直出；新建/暂停/恢复/取消/立即试跑均弹确认卡，仅发站内提醒或只读巡检简报 |
| **可选 IoT MCP 扩展**（`iot_*`） | Tier 0–2 | 查设备/遥测直出，OLED 屏幕显示为 Tier 1，硬件指令与未知外部 MCP 工具 Fail-Closed 为 Tier 2 |

> 受限角色 `zako` 仅开放闲聊，不绑定任何站内工具。

## 提问建议

说清 **对象、动作与边界** 可让 Agent 一轮直达，例如：
> “帮我查一下图库里未分类的图片，把第 84 号图片移到‘文章封面’目录并设为草稿 #91 的封面。”
> “帮我建一个每天早上 9 点执行的站点巡检定时任务，关注待审核评论和磁盘占用。”

## 下一篇教程

继续阅读：[聊天与文章阅读](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Using-the-Agent)、[三级 HITL 确认卡与恢复](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Approvals-and-Recovery)、[写作与图库协作](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Writing-with-the-Agent)、[DBOS 后台计划](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Background-Tasks)。

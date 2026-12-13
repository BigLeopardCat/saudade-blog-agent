# 文章草稿起草、润色与图库设封面

管理员可在对话框里与 Agent v2 协作完成**阅读草稿 → 润色或起草 → 确认落盘 → 选图设封面 → 审核发布**全流程，且每一步都有明确的安全隔离。

## 1. 阅读与润色已有文章（含草稿与私密文章）

管理员调用 `read_article` 时，会自动请求主站 `/api/v1/admin/articles/{id}`，可直接读取未公开的草稿与私密文章正文及章节目录。例如：

> “读一下草稿 #91，帮我润色第二章的措辞并精简摘要，保持技术事实和代码块不变，先让我确认再保存。”

Agent 会先读取原文、在对话中展示润色方案，并调用 `admin_edit_article(action="update_article")` 弹出 **Tier 2 确认卡**：
- 确认卡会展示目标文章编号、新标题/摘要与正文预览，并明确提示**不改变文章的公开/私密状态**；
- 批准落盘后，返回后台编辑器直达链接（`/dashboard/notes/newnote/{id}`）；若文章已公开，主站会同步发送 HMAC Webhook 刷新 RAG 索引。

## 2. 起草新文章草稿

> “根据我最近关于 DBOS 调度器的设计，帮我起草一篇技术随笔草稿，先存成草稿不要发布。”

调用 `admin_edit_article(action="create_draft")` 同样强制弹出确认卡：
- 宿主接口 `POST /api/v1/admin/articles` **硬性锁定 `status="draft"`、`is_public=false`**，绝不会在起草阶段意外向访客公开发布；
- 确认后直接落盘并返回文章编号与后台编辑器链接。

## 3. 图库选图与设置文章封面

无需离开对话框，即可直接让 Agent 查图库、归类并换封面：

1. **查看图库**：如“列出‘文章封面’目录或收藏里的图片”（调用 `admin_list(resource="gallery")`）。
2. **整理与设封面**：如“把图片 #84 移到目录 #1 并设为草稿 #91 的封面，裁切模式用 cover”（调用 `admin_manage_gallery`）。
   - 新建目录、单张移动/收藏/改名、设为封面为 Tier 1 直接执行；
   - 批量操作、删除空目录与删除图片为 Tier 2 确认卡；删除图片内置引用栅栏，正被文章正文或封面引用的图片会被主站自动拦截（`409 image_referenced`）。

## 4. 公开发布

当草稿正文与封面均在后台确认无误后，可在后台编辑器发布，或让 Agent 调用 `admin_manage_article(action="publish")` 经确认卡公开发布。

更多主站编辑与图库细节见主站教程：[写作与发布](https://github.com/BigLeopardCat/Saudade-Blog/wiki/Writing-and-Publishing)、[图库与生图](https://github.com/BigLeopardCat/Saudade-Blog/wiki/Gallery-and-Image-Generation)。

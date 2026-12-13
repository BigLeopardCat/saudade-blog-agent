# Saudade Agent v2：部署、能力与使用教程

Saudade Agent v2 是基于 **原生 3 节点 LangGraph** 构建的博客智能助手（看板娘「泠月喵」），支持 Hybrid RAG 文章检索、按角色分层的 19 核业务工具、三级风险 HITL 人工确认，以及可选的 **DBOS 后台定时巡检** 与 **IoT MCP 扩展**。

> **核心安全原则**：Agent 不凭聊天自述提升身份，所有写入遵循宿主 RBAC 与分作用域委托，高影响操作一律经原生 `interrupt()` 弹出中文确认卡。

## 推荐阅读顺序

尚未部署主站时，请先完成[博客安装与升级](https://github.com/BigLeopardCat/Saudade-Blog/wiki/Installing-and-Upgrading)，再按“配置 → 能力 → 使用与交互 → 审批与写作 → 后台计划 → 读懂源码”依次体验。

| 顺序 | 教程 |
| --- | --- |
| 1 | [从零接入、模型、地址、密钥与状态配置](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Configuration) |
| 2 | [按角色与风险分级认识全部功能](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Capabilities) |
| 3 | [聊天、Hybrid RAG 检索与章节精读](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Using-the-Agent) |
| 4 | [窗口、会话、附件与流式交互](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Frontend-Interaction) |
| 5 | [三级 HITL 确认卡、幂等与异常恢复](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Approvals-and-Recovery) |
| 6 | [文章草稿起草、润色与图库设封面](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Writing-with-the-Agent) |
| 7 | [DBOS 后台定时提醒与站点只读巡检](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Background-Tasks) |
| 8 | [沿一条真实请求读懂 v2 源码](https://github.com/BigLeopardCat/saudade-blog-agent/wiki/Reading-the-Code) |

## 版本与更多规范

- 截图来自隔离浏览器测试场景，使用合成账号与示例数据，不包含真实密钥或私密内容。
- 完整架构决策与规范文档见[仓库文档索引](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/docs/README.md)与[代码导读](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/docs/code-reading.md)。
- 博客主站的安装、图库、SEO/GEO 与运维教程见[主站 Wiki](https://github.com/BigLeopardCat/Saudade-Blog/wiki)。

教程源稿在 `docs/wiki` 中随源码 PR 评审维护；主线文档与已发布站点版本可能存在时间差。

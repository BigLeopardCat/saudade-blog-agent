# ADR-0044：结构化业务 Playbook 知识库与任务级微聚光灯引导（Micro-Tour Guidance）

- **状态**：已采纳（Phase 1–3 已落地）
- **日期**：2026-12-25
- **前置**：[ADR-0040](adr-0040-v2-architecture.md)（静态前缀与极简工具契约）、[ADR-0041](adr-0041-v2.1-runtime-convergence.md)（单一状态真源）、[ADR-0043](adr-0043-async-operator-escalation-and-dual-plane-boundary.md)（双面职责边界与共享运营记忆）
- **核心目标**：为站内「泠月喵」建立一套**高精准、零 Prompt 膨胀、可热更新**的业务知识库（Playbook / SOP）与**任务级微聚光灯引导（Micro-Tour）**机制，使 Agent 既能准确解答业务规则、遵循既定行为指导（代办 / 引导 / 升级工单），又能在用户询问「怎么操作」时按需拉起 2–3 步聚焦式页面聚光灯教学。

---

## 1. 背景与核心问题

随着站点业务不断丰富（个人中心私密通知、对话额度重置、帮助与支持工单、远程桌面等扩展履约服务、钓鱼小游戏及未来代币/积分体系、管理后台多模块运维），当前体系暴露出三类结构性缺口：

1. **知识分散且边界不清**：
   - 公开技术文章走 Hybrid RAG（`article_chunk`），语料长、语义泛，不适合承载精确的产品操作规则；
   - 客服常见问题走 `support/topics` + `SUPPORT_EXTENSIONS_FILE`，偏向面向用户的静态问答，缺少“Agent 应当如何行动（先查什么、能代办什么、何时弹确认卡、何时转工单）”的行为指导（SOP）；
   - 若直接把不断增长的业务规则硬写进 `agent/v2/prompt.py`，会迅速突破 `< 700` 字预算并破坏 KV Prompt Cache。
2. **「全站大导览」与「单任务教学」需求错位**：
   - 现有 `site-tours.json` 的全站导览（5–7 步）适合首次来访或上新巡览，但当用户在对话框问「怎么申请对话额度？」「私密通知在哪里看？」「后台怎么审核工单？」时，直接把整套大导览塞给用户过于冗余；
   - 理想体验是**双轨协同**：能代办时说明可代办，同时询问用户「要不要我直接帮你办，还是打开聚光灯带你一步步点一遍？」，用户确认后仅用 **2–3 步微聚光灯**精准点亮对应控件（含自动打开个人中心并切到指定 Tab）。
3. **新功能上线维护成本**：
   - 未来每上线一个新业务（如钓鱼代币兑换、扩展工具接入），不应修改 Agent 核心代码或重写 Prompt，而应通过单一声明式配置热生效。

---

## 2. 架构决策一：四类站内知识的职责与单一真源边界

严禁跨层重复录入同一份规则；四类知识各司其职、按清晰边界协同：

| 知识层 | 存储真源 | 消费方 | 典型内容 | 严禁越界 |
| --- | --- | --- | --- | --- |
| **1. 博客内容 RAG** | PostgreSQL `article_chunk`（tsvector + pgvector） | `search_articles` / `read_article` | 技术文章、随笔正文与章节 | 不混入站内操作手册与 Agent SOP |
| **2. 站内业务 Playbook（本 ADR 新增）** | 运行时 JSON（`BUSINESS_PLAYBOOK_FILE`，合并 `support/topics` 扩展摘要） | `browse_site(resource="kb", query=...)` | 业务规则、边界说明、**Agent 行为指导（SOP）**、关联微导览 ID | 不写进静态 System Prompt；不替代前端路由/鉴权 |
| **3. 交互式导览清单** | `frontend/public/site-tours.json`（`SITE_TOURS_FILE`） | 前端 `GuidedTour` + `browse_site(resource="tours")` + `page_action(action="tour")` | 全站导览（`kind: "tour"`）、上新动态（`whatsNew`）、**任务微导览（`kind: "task"`）** | 不存放敏感运营策略或大段业务条款 |
| **4. 站长运营记忆** | PostgreSQL `steward_memory` | 仅管理员会话首轮精简注入 + `ops_memory` + 外部 MCP | 站长个人偏好、临时运营口径、观察清单 | 不面向普通访客/用户暴露 |

---

## 3. 架构决策二：业务 Playbook Schema 与零新增工具检索

### 3.1 统一条目 Schema（`business-playbook.json`）

每条业务条目保持扁平、确定、易维护，推荐总规模控制在 15–40 条高质量条目：

```json
{
  "version": "2026.12.26",
  "entries": [
    {
      "id": "quota-reset",
      "domain": "account",
      "audience": ["user", "admin"],
      "triggers": ["对话额度", "没次数了", "额度用完", "重置额度", "申请额度"],
      "summary": "登录用户每日享有固定 AI 对话额度，用完可在个人中心申请重置。",
      "answer": "普通用户用完当日额度后，可在右上角头像 → 设置 → 个人中心「对话额度」提交重置申请；管理员审批通过后立即恢复。",
      "agent_sop": "1. 若用户直接要求代为申请且给出理由，调 my_action(action='apply_quota') 执行；2. 若用户询问怎么自己操作或在哪里看额度，简洁答复并询问是否需要启动 task-uc-quota 微聚光灯带路。",
      "tour_id": "task-uc-quota",
      "related_route": "/"
    }
  ]
}
```

### 3.2 零新增工具、按需精准召回

- **工具收口（遵循 ADR-0040）**：不新增独立工具，保持 USER 核心工具数不变（10 个）；扩展现有 `browse_site`：
  - 新增 `resource="kb"` 与可选参数 `query: str = ""`；
  - `browse_site` 描述简短标明：涉及站内功能用法、业务流程、权限规则或不确定该代办还是引导时，先查 `browse_site(resource="kb", query="关键词")`。
- **检索策略（确定性优先，零向量模型开销）**：
  - 按 `audience` **前置硬过滤**（Fail-Closed：访客绝不召回 `user`/`admin` 条目，普通用户绝不召回 `admin` 条目）；
  - 对 `triggers`（权重 3.0）、`id`/`domain`（权重 2.0）、`summary`/`answer`（权重 1.0）做中文子串 + `jieba` 分词 BM25/TF 评分，仅返回 **Top 3** 条目（单次输出严格控在 ≤ 900 字，不污染上下文）；
  - 返回格式清晰分段：`【业务说明】`、`【推荐做法（SOP）】`、`【可用微导览 tour_id】`，严禁把 `agent_sop` 原文照搬给用户，仅作 Agent 行动参考。
- **运行时热更新**：Agent 侧通过 `BUSINESS_PLAYBOOK_FILE` 环境变量读取并按文件 `mtime` 缓存；线上更新 JSON 后 0 重启即时生效，缺省回退内置核心条目集。

---

## 4. 架构决策三：任务级微聚光灯（Micro-Tours）与双轨引导流

### 4.1 `site-tours.json` 扩展字段

在既有 `TourScript` 与 `TourStep` 上做向后兼容扩展：

- `TourScript.kind`: `"tour" | "task"`（缺省 `"tour"`）
  - `"tour"`：展示在前端导览卡片顶部的主题切换 Tab 中（新手导览 / 用户指南 / 站长后台 / 最新上线）；
  - `"task"`：**不在顶部全局切换栏平铺**（避免 Tab 爆炸），专供 Agent 通过 `page_action(action="tour", target="task-...")` 或页面帮助按钮精准拉起。
- `TourStep.beforeEnterDetail?: Record<string, unknown>`：
  - 配合 `beforeEnterEvent` 支持精确打开弹窗并切换指定子 Tab（例如 `beforeEnterEvent: "saudade-open-user-center"` + `beforeEnterDetail: { tab: "quota" }`，直接打开个人中心并切到「对话额度」标签页，等待弹窗动画结束后再打聚光灯）。

### 4.2 端到端交互流（代办 vs 聚光灯教学）

```mermaid
sequenceDiagram
    participant U as 用户 / 管理员
    participant A as 站内「泠月喵」Agent
    participant KB as Business Playbook (mtime 热缓存)
    participant UI as 前端 GuidedTour 聚光灯引擎

    U->>A: “怎么申请重置对话额度呀？”
    A->>KB: browse_site(resource="kb", query="重置对话额度")
    KB-->>A: Top-1 条目 (answer + agent_sop + tour_id="task-uc-quota")
    A-->>U: 简明说明入口与流程，并询问：<br/>“需要我直接帮你提交申请，还是打开聚光灯带你点一遍？”

    alt 用户选择“直接帮我申请”
        U->>A: “帮我申请吧，理由是继续看文章”
        A->>A: 调用 my_action(apply_quota) 代办完成
    else 用户选择“带我点一遍”
        U->>A: “打开聚光灯带我看看”
        A->>UI: page_action(action="tour", target="task-uc-quota")
        UI->>UI: 收起对话框 → 弹出个人中心并切到「对话额度」Tab → 2 步聚光灯高亮
    end
```

### 4.3 首批规划的 6 个高频微导览（`kind: "task"`）

| `tour_id` | 受众 | 步骤数 | 覆盖流程 |
| --- | --- | --- | --- |
| `task-uc-notices` | `user`, `admin` | 2 步 | 右上角未读红点 → 打开个人中心「公告和通知」并说明 AI 不可读私密标签 |
| `task-uc-quota` | `user`, `admin` | 2 步 | 打开个人中心「对话额度」→ 高亮额度进度与申请重置入口 |
| `task-uc-mailbox` | `user`, `admin` | 2 步 | 打开个人中心「站内信箱」→ 介绍收件箱、草稿箱与写站内信 |
| `task-submit-ticket` | `visitor`, `user`, `admin` | 2 步 | 顶部「帮助与支持」入口 → 进入 `/support` 高亮常见问题筛选与私有工单区 |
| `task-admin-write` | `admin` | 2 步 | 进入 `/dashboard` 展开侧栏 → 高亮「笔记」与新建/编辑文章入口 |
| `task-admin-support` | `admin` | 2 步 | 进入 `/dashboard` 展开侧栏 → 高亮「帮助与支持」工单审批台 |

---

## 5. 约束、安全与验收标准

1. **预算与缓存护栏（硬门禁）**：
   - USER 角色核心工具数维持 `10`，System Prompt 长度维持 `< 700` 字（静态不变），Admin Schema Token 维持 `≤ 7000`。
   - Playbook 内容仅在工具调用结果中动态进入当轮上下文，绝不写入静态系统前缀。
2. **权限 Fail-Closed**：
   - `browse_site(resource="kb")` 与 `page_action(action="tour")` 均在服务端依据已验签 `Role` 严格过滤 `audience`；
   - 非管理员请求 `task-admin-*` 或管理员 Playbook 时直接拒绝，不泄露后台内部路由与审核口径。
3. **交互顺滑度底线**：
   - 任何涉及弹窗打开（`beforeEnterEvent`）或侧栏展开的步骤必须等待过渡动画完成后再测量 `DOMRect`，严禁出现半途虚空聚光圈；
   - 跨页面引导必须遵循“先高亮入口按钮 → 再进入目标页”，避免突兀瞬移。
4. **测试与评测门禁**：
   - 单元测试覆盖：Playbook 角色隔离、BM25 关键词命中、`mtime` 热更新、`kind="task"` 不污染前端 Tab 栏、`beforeEnterDetail` 精准切 Tab。
   - 离线黄金评测补齐 5–6 例业务引导场景（问「怎么操作」→ 先查 `kb` 再提供代办/微导览选项；同意后正确发出 `client_action: tour`；访客问后台流程严格拒答）。

---

## 6. 后期扩展标准模版（未来新增业务 3 分钟接入）

未来新增任何站内业务（如「钓鱼代币兑换商城」），只需 3 步，**零修改 Agent 代码与 Prompt**：

1. 前端在关键控件上添加稳定语义属性 `data-tour="shop-exchange"`；
2. 在 `frontend/public/site-tours.json` 追加 1 段 `kind: "task"` 的 2–3 步微导览（如需全站公告，同步 bump `whatsNew.version`）；
3. 在 `business-playbook.json` 追加 1 条包含 `triggers` / `answer` / `agent_sop` / `tour_id` 的业务条目并同步部署。

---

## 7. 实施计划（评审通过后执行）

- **Phase 1**：`Saudade-Blog` 扩展 `site-tours.json` 支持 `kind: "task"` 与 `beforeEnterDetail`（支持个人中心指定 Tab 打开），落地上述 6 个微导览与前端单测。
- **Phase 2**：`saudade-blog-agent` 落地 `business-playbook.json`（含与 `SUPPORT_EXTENSIONS_FILE` 扩展服务的衔接说明）、`browse_site(resource="kb", query=...)` 精准检索、角色隔离单测与黄金评测用例。
- **Phase 3**：配置生产环境变量 `BUSINESS_PLAYBOOK_FILE` 并上线验收。

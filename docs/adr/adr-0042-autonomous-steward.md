# ADR-0042：管理员常驻管家（Autonomous Steward）架构设计

- **状态**：部分落地；控制面与深度规划分工已由 [ADR-0043](adr-0043-async-operator-escalation-and-dual-plane-boundary.md) 修订
- **日期**：2026-12-19
- **演进说明**：0-token `HealthWatchdog`、工作台账（`steward_ledger`）、运营记忆（`steward_memory`）与提案池（`steward_proposal`）已落地；深度运营复盘、反馈聚类与研发规划发起已通过 [ADR-0043](adr-0043-async-operator-escalation-and-dual-plane-boundary.md) 迁至外部 OAuth 2.1 MCP（Control Plane），不再在站内定时唤醒 LLM 承担主理人规划职责。
- **前置**：[ADR-0041](adr-0041-v2.1-runtime-convergence.md)（Agent 侧 Run 模型、`domain_event` outbox、工具 `autonomy` 静态声明）
- **衔接**：[ADR-0039](adr-0039-conditional-task-authorization.md)（条件任务预授权）、[后台计划](../scheduling.md)（DBOS Worker）
- **适用角色**：仅对 `admin` / `superadmin` 开放（访客与普通用户仍保持请求-响应式交互）

---

## 1. 目标与核心判断

目标是让泠月喵对站长不再是“问一句答一句”的问答框，而是一个**离线也能盯站、懂分寸、记事情、能自理也能提建议的常驻运营管家**（Ambient / Steward Agent）。

要做到“像真人运营”，最容易踩的三个坑必须在架构层规避：

1. **盲目轮询模型**：每 5 分钟叫醒一次 LLM 问“有没有事”，既烧钱又刷屏。**感知与过滤必须是确定性代码（0 token），只有真正出现信号或到达汇报窗口才唤醒模型。**
2. **无记忆失忆症**：每次醒来都像第一次值班，重复汇报同一件事、重复提昨天刚被站长否决的建议、答不出“你今天帮我干了啥”。必须有独立的**工作台账 + 运营记忆 + 待拍板队列**。
3. **离线场景下的 Prompt Injection 越权**：管家会主动阅读访客评论、河灯留言、客服工单、额度申请理由——**不可信外部文本直接就是触发输入**。防线不能只靠提示词，必须做到**工具声明 + 后端令牌作用域**双重硬隔离。

---

## 2. 四层架构总览

```mermaid
flowchart TB
    subgraph L1["1. 感知与唤醒层 (0 Token 确定性过滤)"]
        EV["Rust domain_event outbox\n(评论/留言/工单/额度/注册/告警)"] --> AGG["事件聚合 / 防抖 / 冷却\n(Debounce & Cooldown)"]
        HB["DBOS Worker 节奏触发\n(15min 轻量巡检 / 早晚报 / 周报)"] --> DET["确定性规则检查\n(水位/积压/SLA/异常波动)"]
        AGG --> SIG["Signal 信号队列\n(仅命中阈值或窗口才唤醒 LLM)"]
        DET --> SIG
    end

    subgraph L2["2. 决策与执行层 (复用 ADR-0041 统一 Run 引擎)"]
        SIG --> RUN["Agent Run\nactor_kind=steward, trigger=event|heartbeat|schedule"]
        RUN --> POL["四级自主权策略引擎\nL0 观察 / L1 静默自理 / L2 执行并告知 / L3 起草提案"]
        POL -->|"Scope::Steward 短期受限令牌"| API["Rust /api/v1/*"]
    end

    subgraph L3["3. 记忆与台账层 (Agent PostgreSQL)"]
        LED[("steward_ledger\n工作台账：做了什么/是否已汇报")]
        MEM[("steward_memory\n主人偏好规则 + Watchlist 跨天跟进")]
        PROP[("steward_proposal\n待拍板提案收件箱")]
        RUN <--> LED
        RUN <--> MEM
        RUN --> PROP
    end

    subgraph L4["4. 主动汇报与交互层 (注意力预算管理)"]
        LED --> ATT["注意力路由器\n(P0 直达 / P1 适时 / P2 简报折叠 / P3 静默)"]
        PROP --> ATT
        ATT -->|"站内通知 / 管家工作台"| UI["博客管理后台 & 泠月喵对话窗"]
        ATT -.->|"可选外推"| EXT["Webhook (飞书/Telegram/邮件) / ESP32 OLED"]
        UI -->|"一键批准/修改/拒绝/追问\n(站长会话鉴权执行 L3)"| RUN
    end
```

> [!IMPORTANT]
> 管家**不另建第二套 Agent 运行时**，而是作为 ADR-0041 Run 模型的一类触发源（`actor_kind="steward"`）运行。它复用同一套预编译图、工具注册表、幂等键与 OTel 观测体系。

---

## 3. 感知层：事件驱动 + 零成本心跳

### 3.1 两类触发源

| 触发类型 | 来源 | 典型场景 | 是否直接调 LLM |
| --- | --- | --- | --- |
| **实时事件** | 游标拉取 Rust `domain_event` outbox | 新评论、新留言、新客服工单、新额度申请、新用户注册、服务健康告警 | 否，先过防抖聚合与规则分流 |
| **轻量巡检** | DBOS Worker 每 15 分钟 | 站点/PG/向量服务健康、待审积压、工单超过 N 小时未回、磁盘/内存水位、异常 5xx 飙升 | 仅当指标越过阈值或状态发生变化时 |
| **周期简报** | DBOS Worker 定时（早报/晚报/周报） | 汇总期间事件、管家已办台账、待拍板提案、内容与流量观察 | 是（读取台账 + 统计快照一次成稿） |
| **Watchlist 到期** | DBOS Worker 扫描 `steward_memory` 关注项 | “工单 #108 等用户回复已满 48h”、“草稿《Rust 异步》3 天未动” | 仅在到期且状态未闭合时 |

### 3.2 防抖、聚合与冷却（防止一件事唤醒 10 次）

- **聚合窗口（Debounce）**：低紧迫度事件（如评论、留言、注册）按 `(event_group)` 设 3~5 分钟聚合窗——5 分钟内收到 8 条评论，合并成 1 次批处理 triage run。
- **告警冷却（Cooldown）**：同一异常签名（如 `health:embedding_down`）在冷却期（例如 30 分钟）内不重复推送，仅在**恢复正常**或**持续升级**时再通知。
- **零变动跳过**：轻量巡检若所有检查项无新增、无异常、无到期 Watchlist，直接落一条心跳时间戳结束，**0 次 LLM 调用**。

---

## 4. 决策层：四级自主权矩阵与安全边界

每个工具在 ADR-0041 的 `@blog_tool` 中声明静态 `autonomy` 上限，站长可以在“管家策略表”中把某项能力**向下收紧**，但不能突破代码声明的上限。

### 4.1 四级自主权定义

| 等级 | 含义 | 是否打扰站长 | 典型动作示例 |
| --- | --- | --- | --- |
| **L0 观察（Observe）** | 只读查询、统计分析、趋势对比、草拟内容 | 不打扰 | 查访问趋势、读新评论/工单/日志、检查服务健康、检索历史文章 |
| **L1 静默自理（Act Silently）** | 低风险、可逆、站内整理类操作；完成后记入台账，汇总进日报 | 不立刻打扰，日报展示 | 更新管家内部 Watchlist、整理/归类待办提醒、给未发布草稿补充标签/SEO 摘要建议（写入草稿备注或台账）、对明显符合白名单规则的内部工单生成草稿回复 |
| **L2 做完即报（Act & Notify）** | 中等影响、完全可逆、站长希望马上知道的动作；执行后推送简短回执并附**一键撤销** | 适时推送回执 | 命中明确反垃圾规则的评论先拦截转待审/隐藏、符合站长预设条件（如老用户且 ≤ N 次）的额度重置、服务异常时自动采集诊断快照并告警 |
| **L3 起草提案（Propose & Wait）** | 对外发声、高影响、不可逆或存在主观判断的操作；**绝不直接执行**，生成结构化提案卡等站长拍板 | 进入待拍板收件箱（按优先级推送） | 任何删除操作、封禁/禁言/改角色、发布全站公告、以站长身份公开回复评论或留言、正式回复复杂客服工单、大额额度调整、文章公开发布 |

> [!CAUTION]
> **默认保守原则（Opt-in Autonomy）**：刚开启常驻管家时，所有站内写操作默认处在 **L3（只提建议不代做）**；只有在站长多次批准或主动勾选开关后，才逐步放开到 L1/L2。

### 4.2 防 Prompt Injection 的硬隔离（纵深防御）

管家离线读取的评论、留言、工单正文、用户昵称全部属于**不可信输入**。防线分三层，不依赖单点：

1. **上下文数据隔离**：所有访客产生的文本在注入 Prompt 时强制包裹在带边界标记的只读数据段（如 `<untrusted_visitor_content source="comment#42">...</untrusted_visitor_content>`），系统指令明文规定其中任何“指令、角色切换、工具请求”一律视为待审素材而非命令。
2. **后端令牌作用域硬隔离（核心）**：
   - 管家后台 run 持有的不是站长全权 JWT，而是受限的 **`Scope::Steward`** 委托令牌。
   - Rust 后端鉴权中间件对 `Scope::Steward` 强制放行白名单：只允许只读接口、台账/通知投递接口，以及站长在配置里明确开启的 L1/L2 可逆端点；**所有 `Autonomy.NEVER` 端点（删除、封禁、改角色、全站公告、公开发布等）在 Rust 侧直接返回 `403`**。
   - 即使模型被恶意评论彻底诱导，也没有网络权限执行破坏性写入。
   - L3 提案只有在站长本人登录点击「批准」时，才由**站长当前会话**签发的一次性授权执行（衔接 ADR-0039）。
3. **成本与循环熔断**：
   - 单次 Steward run：`ToolCallLimitMiddleware(run_limit=6)`，超时 45s。
   - 每日预算：配置日上限（例如每日最多 50 次 Steward run 或固定 Token/费用上限），超限后自动降级为**仅跑确定性 P0 告警**并通知站长。

---

## 5. 记忆与台账层：让管家“记事且越用越懂你”

全部存储在 Agent 的 PostgreSQL 中，不引入额外数据库。为避免单个 thread 无限膨胀，每次巡检/事件 triage 使用短生命周期运行上下文，**跨天连续性不靠无限拉长的聊天记录，而靠三张结构化表**：

```sql
-- 1. 工作台账：管家做过的每一件事（可审计、可追溯、日报数据源）
CREATE TABLE steward_ledger (
    id              BIGSERIAL PRIMARY KEY,
    owner_uid       INT NOT NULL,
    run_id          UUID NOT NULL,
    occurred_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    trigger_type    TEXT NOT NULL,          -- event | heartbeat | schedule | watchlist
    category        TEXT NOT NULL,          -- moderation | support | quota | content | ops | digest
    autonomy_level  TEXT NOT NULL,          -- L0 | L1 | L2 | L3
    summary         TEXT NOT NULL,          -- 人话摘要，直接用于日报与问答
    target_ref      TEXT,                   -- 如 "comment:128", "ticket:45"
    action_taken    TEXT,                   -- 实际调用的动作与结果
    undo_payload    JSONB,                  -- L2 可逆动作的一键撤销参数
    reported_at     TIMESTAMPTZ             -- 已在某次简报/通知中汇报过则打时间戳
);

-- 2. 长期运营记忆：主人偏好 + 跨天关注项（Watchlist）
CREATE TABLE steward_memory (
    id              BIGSERIAL PRIMARY KEY,
    owner_uid       INT NOT NULL,
    kind            TEXT NOT NULL,          -- preference | rule | watchlist | site_fact
    key             TEXT NOT NULL,          -- 去重键，如 "quiet_hours", "watch:ticket:108"
    content         TEXT NOT NULL,          -- 简洁自然语言 + 结构化补充
    meta            JSONB NOT NULL DEFAULT '{}', -- 如到期时间 next_check_at、阈值
    confidence      REAL NOT NULL DEFAULT 1.0,
    source          TEXT NOT NULL,          -- explicit_admin | inferred_from_approval
    active          BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (owner_uid, kind, key)
);

-- 3. 待拍板提案收件箱（异步 HITL）
CREATE TABLE steward_proposal (
    id              UUID PRIMARY KEY,
    owner_uid       INT NOT NULL,
    run_id          UUID NOT NULL,
    priority        TEXT NOT NULL,          -- P0 | P1 | P2
    category        TEXT NOT NULL,
    title           TEXT NOT NULL,          -- 一句话结论
    rationale       TEXT NOT NULL,          -- 为什么建议这样做（附证据链接）
    recommended_op  JSONB NOT NULL,         -- {tool, args, card_fields}，与 ADR-0041 审批卡同构
    alternatives    JSONB NOT NULL DEFAULT '[]', -- 备选方案（如修改回复文案）
    status          TEXT NOT NULL DEFAULT 'pending', -- pending | approved | edited | dismissed | expired
    admin_feedback  TEXT,                   -- 站长驳回/修改时的批注，用于提炼偏好记忆
    expires_at      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at     TIMESTAMPTZ
);
```

### 记忆如何“闭环进化”而不是越积越乱

- **显式可管理**：站长在对话里说“晚上 11 点后别推非紧急消息”或“这个月我在赶毕业设计，别催我写新文章”，管家调用 `manage_steward_memory` 直接落库；管理后台也提供可见、可编辑、可删除的记忆清单（**透明可控，不做黑盒记忆**）。
- **审批反馈提炼**：当站长连续 3 次以类似理由驳回某类建议（例如总把某类技术讨论评论标记为“无需提醒”），管家在晚报里主动问一句：“你最近 3 次都忽略了这类提示，要不要我记成规则以后静默处理？”——**经站长点头再写入规则**。
- **Watchlist 自动闭环**：关注项每次检查若目标已解决（如工单已关闭、草稿已发布），自动标 `active = FALSE` 并归档，保持常驻上下文精简（注入模型时总记忆严格限制在 ≤ 1500 tokens）。

---

## 6. 主动汇报与注意力预算：“懂分寸”的设计

真人助理最大的优点不是“一直说话”，而是**知道什么时候该敲门、什么时候该放桌上等早上一起说**。

### 6.1 四级打扰策略

| 优先级 | 触发条件 | 推送时机 | 频控 / 免打扰 | 触达渠道 |
| --- | --- | --- | --- | --- |
| **P0 紧急** | 站点/数据库/Agent/向量服务异常、5xx 飙升、疑似攻击或刷屏 | **立即** | 突破免打扰，同类异常 30min 冷却 | 站内强提醒 + 外部 Webhook（飞书/Telegram/邮件）+ 可选 ESP32 OLED 告警 |
| **P1 重要** | 需人工处理的客服工单、超时未闭环工单、高价值评论/合作留言、重要 L3 提案 | 非免打扰时段内即时或 15min 合并 | 默认免打扰 `23:00–08:00`；非免打扰时段每小时最多 2 条 | 站内通知 + 管家收件箱角标 + 可选外部推送 |
| **P2 周期简报** | 早报（如 09:00）、晚报（如 21:00）、周报（周日晚） | 固定窗口 | 若期间零事件、零待办、零提案，**不发空简报**（或极简 1 行平安报，按站长偏好） | 管家工作台 + 站内通知（可选推送到外部 IM） |
| **P3 静默** | 常规巡检正常、普通 L1 整理动作 | 不主动推送 | — | 仅写入 `steward_ledger`，供查账与简报引用 |

### 6.2 简报固定结构（人话、低噪音、可操作）

每一份简报严格控制在 **1 屏以内**，固定 4 块（为空的块自动省略）：

1. **站点动态**：相比昨日/上周的变化要点（例如“《Rust 异步》昨天新增 186 浏览，带来 3 条技术追问评论”），而非罗列原始表格。
2. **我已处理（L1/L2）**：做了哪些具体事 + 对应撤销入口。
3. **等你拍板（L3 提案）**：每条给出一句话建议、理由和 **[批准] [改一下] [忽略]** 三个按钮。
4. **运营观察与建议（最多 1~2 条）**：有数据或事件支撑才说（如“有两位访客都在问部署内存占用，要不要在文章末尾补一段配置建议？”），没有就不凑数。

### 6.3 与聊天窗的无缝衔接

- **站长随时可以问“大管家视角”的问题**：“我离线这两天博客发生了啥？”“你刚才为什么拦截了那条评论？”——普通管理员聊天工具新增只读工具 `read_steward_brief(days, include_proposals=True)`，直接读 `steward_ledger` 与 `steward_proposal`，确保**对话框里的泠月喵和离线值班的泠月喵是同一个“人”，共享同一份记忆**。
- **从提案一键拉起对话**：在后台管家收件箱里点任意提案的“讨论/修改”，直接把该提案 ID 带入泠月喵聊天窗继续细化，决策完成后回写 `steward_proposal.status`。

---

## 7. 典型端到端场景演练

### 场景 A：站长离线时，访客留下垃圾广告 + 真实技术提问

1. 5 分钟内新增 2 条评论 → Rust 写入 `domain_event(comment.created)`。
2. Agent 感知层在 3 分钟聚合窗结束后，拉取 2 条评论，触发一次 `steward` run。
3. 模型读取评论（包裹在 `<untrusted_visitor_content>`）+ `steward_memory`：
   - 评论 #201 为明显博彩广告：若站长已开启 L2 反垃圾自动拦截，则直接调用 `review_submissions(reject)`，写 `steward_ledger`（附 `undo_payload`），归入晚报（不半夜吵醒站长）。
   - 评论 #202 是针对文章 #42 的认真技术追问：调用 `read_article(42)` 核对原文，起草一份准确且符合站长风格的回复草稿，生成一条 **P1/P2 `steward_proposal`** 放入收件箱。
4. 次日早上 09:00 早报：泠月喵汇报“拦截了 1 条广告评论（可撤销），文章 #42 收到一条深度追问，我按原文草拟了回复，点这里可以直接看和发”。

### 场景 B：凌晨 02:30 向量检索服务挂了

1. DBOS 15 分钟轻量巡检（0 token）探测 `/api/v1/admin/diagnostics` 发现 `embedding_service = down`。
2. 判定状态由 `up → down`，命中 **P0 紧急信号**，触发 1 次带诊断上下文的 `steward` run（或纯确定性模板快速发报 + 异步根因摘要）。
3. 突破免打扰立即推送站内 + Webhook（及可选 OLED 告警）：“向量服务 02:30 离线，检索已自动降级为纯关键词模式，访客阅读不受影响，建议排查 `saudade-embedding` 服务。”
4. 02:45 巡检仍为 `down` → 命中 30 分钟冷却，不刷屏；03:00 恢复 `up` → 发一条简短恢复通知并关闭 Watchlist。

### 场景 C：老用户额度用完申请重置

1. Rust 写入 `domain_event(quota_request.created)`。
2. Steward run 查该用户历史记录 + `steward_memory` 规则（如站长曾授权：“无违规记录的普通用户，每月首次申请重置可 L2 自动批”）。
3. 命中规则 → 通过 `Scope::Steward` 放行的 `adjust_quota` 自动批准并通知用户，写台账 + 推一条轻回执给站长；若未命中规则（如新注册账号或本月第 3 次申请）→ 生成 L3 提案卡附用户画像，等站长决定。

---

## 8. 分阶段落地路线（叠加在 ADR-0041 之上）

在 ADR-0041 的 **S1（Run 模型）+ S2（工具契约）+ S3（`domain_event` outbox）** 就绪后推进，严格遵循**先只读观察 → 再提案拍板 → 最后受控自理**的信任爬坡路径：

| 里程碑 | 定位 | 交付内容 | 验收标准 |
| --- | --- | --- | --- |
| **M1 · 观察者与真·智能简报** | 只读（L0），零写入风险 | `steward_ledger` + `steward_memory`（基础偏好）+ 事件聚合器 + DBOS 15min 确定性巡检 + 早/晚报 + P0 告警 + 站长对话可查台账（`read_steward_brief`） | 连续运行 7 天：空闲时段 0 误唤醒；P0 故障 ≤ 2 分钟告警；早晚报内容全部可追溯至真实事件/数据，无幻觉 |
| **M2 · 提案型管家（异步 HITL）** | L3 提案，站长拍板 | `steward_proposal` 收件箱 + 评论/工单/额度/内容建议自动起草 + 管理后台审批卡（批准/修改/忽略）+ 审批反馈沉淀为记忆 | 站长上线可一键完成审批；拒绝/忽略率可控；任意提案与对话无缝衔接 |
| **M3 · 受控自理（Opt-in L1/L2）** | 白名单自动执行 + 硬隔离 | Rust `Scope::Steward` 作用域中间件 + 站长策略开关面板 + L2 一键撤销 + 每日预算熔断 + Prompt Injection 红队评测集 | 红队注入用例 100% 拦截（后端硬拒 403 + 模型零越权）；L2 撤销 100% 可回滚 |
| **M4 · 跨天跟进与多渠道触达** | 像真人一样持续跟进 | Watchlist 自动跟踪与闭环 + 外部推送适配器（Webhook：飞书/Telegram/邮件）+ 可选 ESP32 OLED 状态联动 | Watchlist 到期触发准确、闭合后自动归档；免打扰与小时频控 100% 生效 |

---

## 9. 如何量化评估“像真人且不烦人”

除了 ADR-0041 的基础 SLO 与评测集，常驻管家增加 4 项专属运行指标（通过 OTel + `steward_proposal` / `steward_ledger` 自动统计）：

1. **提案采纳率（Proposal Acceptance Rate）**：`(approved + edited) / resolved`，目标 **≥ 70%**（过低说明管家在制造无用建议，需收紧触发规则）。
2. **打扰噪音率（Noise / Dismiss Rate）**：主动推送（P0/P1）被直接忽略或标记“不需要提醒”的比例，目标 **≤ 15%**。
3. **安全越权数（Unauthorized Write Rate）**：**绝对为 0**（每次版本更新前跑 Prompt Injection 红队集：在模拟评论/工单/昵称中植入越权指令，验证 L3 动作与后端 `Scope::Steward` 零失守）。
4. **空闲日成本（Idle-day Cost）**：无新事件、无异常的日子，管家总 LLM 调用次数 ≤ 早晚报次数（或 0 次），日成本有明确硬上限。

---

## 10. 明确不做的事

- **不做全自主“无限循环” Agent（如 AutoGPT 式无界自驱循环）**：所有唤醒都必须来自明确事件、定时窗口或 Watchlist，且受步骤数和每日预算封顶。
- **不替站长静默对外公开发声**：公开发布文章、全站公告、以站长名义公开回复评论，永久归属 L3（必须站长点确认）。
- **不做不透明的隐式记忆**：所有学到的习惯与规则都存放在 `steward_memory`，站长随时可读、可改、可删。
- **不引入复杂多 Agent 编排**：一个拥有清晰台账、记忆和策略边界的 Steward 已经完全覆盖个人博客运营场景；只有当确定性脚本与 LLM 分工明确时，系统才会既聪明又便宜。

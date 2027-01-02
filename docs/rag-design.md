# 单轨 PostgreSQL Hybrid RAG 设计与治理

本文档描述当前主线（v2.3）的博客 RAG 检索与同步架构；核心源码位于 `agent/v2/rag/` 与 `agent/v2/persistence.py`，架构边界见 [ADR-0040](adr/adr-0040-v2-architecture.md) 与 [ADR-0041](adr/adr-0041-v2.1-runtime-convergence.md)，最新实测基线见 [RAG 基线报告](v2/rag-baseline-v2.2.md)。

---

## 1. 架构收敛：单轨 PostgreSQL `article_chunk`

v2.1 起彻底移除历史内存 BM25 双轨（旧 `rag/`、`tools/` 与 `langchain-classic`），全部词法索引与稠密向量统一收敛进 Agent 侧 PostgreSQL 单表 `article_chunk`：

```mermaid
flowchart LR
    Blog["Rust 宿主文章发布/更新/隐藏/删除"] --> Outbox["domain_event Outbox + HMAC Webhook"]
    Outbox --> Worker["RagSyncWorker (agent/v2/rag/worker.py)"]
    Worker --> Chunk["Markdown 标题感知分块 (chunking.py)"]
    Chunk --> Token["中英分词 + title/body 双权重词元 (tokenization.py)"]
    Chunk --> Embed["OpenAI 兼容本地向量服务 (bge-small-zh-v1.5-q8_0)"]
    Token --> PG[("PostgreSQL article_chunk\n(tsv GIN + pgvector)")]
    Embed --> PG
    Query["search_articles 工具"] --> SQL["单 SQL 标题加权词法 + 向量 RRF (store.py)"]
    PG --> SQL
    SQL --> Gate["双信号相关度门控 (passes_relevance_gate)"]
    Gate --> Miss["零命中 / 低置信落盘 rag_misses.jsonl"]
    Gate --> Read["深度解读回溯 read_article 原文"]
```

### 关键设计约束

- **公开边界单一真源**：仅同步与检索宿主公开文章；草稿、私密、隐藏文章不进入 `article_chunk`。深度精读工具 `read_article` 仍实时回源宿主 `/api/v1/public/articles/{id}` 校验当前可见性。
- **零额外运维组件**：复用已有 PostgreSQL 实例（`pgvector` 定长 `vector(512)` + `article_chunk_embedding_hnsw`（`m=16, ef_construction=64`）+ `tsv` GIN 索引），与 LangGraph checkpoint 和 Run 状态机共享备份与恢复链路。

---

## 2. 增量同步与版本防回退

1. **Outbox 事件游标**：宿主在文章写事务中同步写入 `domain_event`，Agent 侧 `DomainEventClient` 持持久化游标（`agent_event_cursor`）拉取事件，也支持通过轻量 HMAC Webhook 立即唤醒。
2. **版本防乱序覆盖**：`article_chunk` 记录 `article_version`；`PostgresChunkStore.upsert_article()` 与 `delete_article()` 均比较已存版本，拒绝陈旧事件回退较新索引。
3. **优雅降级**：若本地 Embedding 服务临时不可用，写入路径仍保留词法索引，查询路径自动回落至 `pg_lexical` 模式，不阻塞站内问答。

---

## 3. 分块、单 SQL RRF 融合与双信号门控

- **标题与语义边界感知分块（`agent/v2/rag/chunking.py`）**：解析 Markdown `#`~`######` 标题栈并保护围栏代码块（`` ``` `` / `~~~`）与自然段边界不被拦腰截断，默认按 `max_chars=420`、`overlap=80` 切片，贴合 `bge-small-zh-v1.5` 512-token 上下文窗口（0% 向量尾部静默截断）。
- **上下文增强向量头 & BGE 查询前缀（`agent/v2/rag/indexer.py`、`worker.py`）**：向量化正文前注入 `[title | heading_path | category | tags]` 上下文头；查询侧读取 `EMBEDDING_PROFILE` 自动附加 `query_prefix`（文档侧保持 `document_prefix=""`）。
- **双权重词法列与元数据 Pre-filter**：为每个分块生成 `title_tokens`（权重 `'A'`）与 `lexical_tokens`（权重 `'C'`），同时存储 `category_id` 与小写标准化 `tags TEXT[]`（GIN 索引），使带分类/标签限定的 `search_articles` 也能直接走混合 RAG。
- **单 SQL 混合 RRF（`agent/v2/rag/store.py`）**：一次数据库往返内并行完成 `ts_rank_cd` 词法 Top-K 与 `pgvector` 余弦距离 `<=>` Top-K，`FULL OUTER JOIN` 融合并在 `ranked` CTE 中通过 `COALESCE(f.vec_score, 1.0 - (c.embedding <=> qvec))` 补齐纯词法候选的真实余弦分，堵住 `vec_score IS NULL` 绕过门控的旁路。
- **Pareto 校准双信号门控（`agent/v2/persistence.py`）**：过滤纯 Top-K 对站外无关问题的误召回。当前生产阈值经 70 例 / 42 篇语料网格扫描标定为：
  - `MIN_VECTOR_SCORE = 0.62`
  - `MIN_LEXICAL_STRONG_SCORE = 0.80` 且 `MIN_HYBRID_VECTOR_WITH_STRONG_LEX = 0.54`
  - 纯词法降级路径：`MIN_LEXICAL_ONLY_SCORE = 0.60`
  - 低置信告警线：`LOW_CONFIDENCE_TOP_SCORE = 0.65`

---

## 4. 两段式证据完整性与前端来源引用

- **定位与精读分离**：`search_articles` 返回命中文章 ID、层级章节路径与片段；`read_article` 的 `extract_section()` 支持 `"父标题 > 子标题"` 精确匹配及逗号分隔多节一次精读（`AUTO_FULL_TEXT_CHARS=6500` 内直接返回全文），并由 `ToolCallIdMiddleware` 实施同文读取单轮防循环熔断（`char_offset <= 0` 上限 2 次，保留长文翻页）。
- **运行时 + 评测双层防编造门禁**：除离线评测（`eval/v2/run.py`）外，运行时 `agent/v2/grounding.py` 对回复中未出自本轮工具结果或页面上下文的 `/article/<id>` 链接执行轻量存活性核验，命中 404 时记录观测告警并附加诚实提示。
- **前端可点击「来源引用」胶囊**：看板娘渲染层（`frontend/public/live2d-widgets/chat-render.js`）仅提取经过同源与正则校验的 `/article/<id>` 链接（最多去重保留 4 条），在助手气泡底部生成 SPA 无刷新跳转胶囊。

---

## 5. 双轨评测、漂移体检与 Miss-Loop 飞轮

博客语料持续演进，评测体系按「代码回归」与「活语料基线」拆分为双轨：

| 入口 | 定位 | 常用命令 |
| :--- | :--- | :--- |
| 离线固定快照基准（`eval/v2/rag_offline.py`） | 零依赖验证分块、标题加权与 RRF 算法无退化 | `uv run python -m eval.v2.rag_eval --offline` |
| 活语料消融评测（`eval/v2/rag_eval.py`） | 对比 `lexical` / `vector` / `hybrid` / `hybrid_gated` 现网指标 | `uv run python -m eval.v2.rag_eval` |
| 双信号门控扫描 | 8 组阈值网格扫描寻找 Pareto 最优拐点 | `uv run python -m eval.v2.rag_eval --sweep` |
| 语料漂移体检 | 批量增删改文章后自动发现失效目标、过期正样本、变正负样本与未覆盖文章 | `uv run python -m eval.v2.rag_eval --check-drift` |
| 盲区收割飞轮（`scripts/eval/harvest_rag_misses.py`） | 聚簇 `rag_misses.jsonl` 导出待标 JSONL 用例，可选推送 Langfuse Dataset | `uv run python scripts/eval/harvest_rag_misses.py --report-md /tmp/misses.md` |

当前完整实测数据与 8 档门控扫描表见 [v2.2 RAG 基线报告](v2/rag-baseline-v2.2.md)。

"""Deterministic offline RAG retrieval ablation benchmark.

Runs without PostgreSQL or external embedding APIs using `InMemoryChunkStore`,
`chunk_article`, and a deterministic concept-space encoder so CI and local devs
can continuously measure `Hit@1`, `Hit@3`, `Recall@5`, `MRR@10`, and `NDCG@5`
across three retrieval tiers:
  1. `lexical_raw`      — body lexical tokens only (no weight-'A' title boost)
  2. `lexical_weighted` — title/heading/tag weight-'A' boost (`title_tokens`)
  3. `hybrid_rrf`       — weighted lexical + dense semantic cosine via RRF
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, replace
from typing import Literal

from agent.v2.rag.chunking import ArticleChunk, chunk_article
from agent.v2.rag.store import InMemoryChunkStore
from eval.v2.rag_eval import (
    CaseRetrievalMetrics,
    ModeSummary,
    RagEvalCase,
    _score_case,
    _summarize,
)


@dataclass(frozen=True)
class OfflineArticle:
    id: int
    title: str
    category: str
    tags: tuple[str, ...]
    content: str


_CONCEPT_AXES: tuple[tuple[str, ...], ...] = (
    ("rag", "检索", "片段", "语料", "chunk", "rrf", "pgvector", "嵌入", "向量", "索引", "重排"),
    ("写入", "安全", "hitl", "确认", "审批", "幂等", "idempotency", "断网", "回执", "toctou"),
    ("部署", "发布", "ci", "cd", "校验", "回滚", "r2", "docker", "安装", "构建", "镜像"),
    ("定时", "提醒", "后台", "任务", "scheduler", "cron", "未读", "公告", "巡检", "红点"),
    ("sse", "流式", "暂停", "恢复", "打断", "断连", "checkpoint", "langgraph", "run", "中断"),
    ("live2d", "看板娘", "泠月喵", "widget", "autoload", "前端", "聊天", "气泡", "引用"),
    ("认证", "jwt", "oauth", "pkce", "限流", "nginx", "hmac", "密钥", "防爆破", "安全边界"),
    ("数据库", "postgres", "索引", "pg_trgm", "gin", "搜索", "慢查询", "性能", "连接池"),
    ("钓鱼", "渔帆暗涌", "圆环", "轮盘", "鱼饵", "鱼篓", "螃蟹", "小游戏"),
    ("沉浸", "阅读", "mermaid", "图表", "markdown", "代码块", "目录", "seo", "aeo"),
    ("留言板", "河灯", "riverboard", "评论", "审核", "风控", "通知", "站内信"),
    ("首屏", "懒加载", "分包", "bundle", "vite", "chunk", "react", "lazy", "体积", "js"),
)


def _encode_concept_vector(text: str) -> list[float]:
    lowered = text.lower()
    vec = [0.0] * len(_CONCEPT_AXES)
    for idx, keywords in enumerate(_CONCEPT_AXES):
        hits = sum(1 for kw in keywords if kw in lowered)
        if hits:
            vec[idx] = math.log1p(hits)
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 0.0:
        return vec
    return [v / norm for v in vec]


OFFLINE_CORPUS: tuple[OfflineArticle, ...] = (
    OfflineArticle(
        id=129,
        title="Saudade Blog Agent RAG 检索架构：分块、混合 RRF 与证据完整性",
        category="AI工程",
        tags=("RAG", "pgvector", "RRF"),
        content=(
            "## 分块与增量索引\n"
            "博客文章修改后通过 webhook 触发增量分块，按 Markdown 标题切分写入 "
            "PostgreSQL article_chunk。\n"
            "## 混合检索与证据回溯\n"
            "检索层结合中文分词 tsvector 与 bge-small-zh 稠密向量，通过 RRF 融合并经过"
            "双信号门控过滤噪声。命中片段只用于定位候选，深度总结前必须回溯完整正文。"
        ),
    ),
    OfflineArticle(
        id=130,
        title="Agent 写入安全四道防线：HITL 人工确认、幂等键与未知结果恢复",
        category="安全架构",
        tags=("HITL", "幂等", "安全"),
        content=(
            "## 短期身份委托与分级确认\n"
            "高危写入操作进入 LangGraph interrupt() 暂停审批，绝不依赖提示词口头约束。\n"
            "## 幂等账本与断网恢复\n"
            "点击确认按钮时即便遇到网络抖动或断连，前后端凭 Idempotency-Key 与版本校验"
            "防止重复删除或重复扣减。\n"
            "本文也顺带讨论了 R2 产物部署、后台定时任务与首屏分包在权限审计上的差异。"
        ),
    ),
    OfflineArticle(
        id=131,
        title="从零部署与可信发布：GitHub Actions、R2 产物校验与原子回滚",
        category="运维部署",
        tags=("CI/CD", "R2", "回滚"),
        content=(
            "## 预构建产物与校验和\n"
            "CI 在云端完成 Rust 与前端构建，上传带 SHA-256 校验和的发布包到对象存储。\n"
            "## 原子切换与自动回滚\n"
            "服务器拉取新版本后用版本目录软链切换前端并保留上一版二进制，"
            "就绪探针失败时自动恢复上一版。"
        ),
    ),
    OfflineArticle(
        id=132,
        title="后台调度与站内提醒：定时任务、巡检日报与未读红点闭环",
        category="后端工程",
        tags=("Scheduler", "定时任务", "通知"),
        content=(
            "## 周期提醒与时区核验\n"
            "管理员可创建定时公告或巡检任务，守护进程到点执行并记录执行日志。\n"
            "## 未读红点与站内信\n"
            "任务完成后自动写入站内通知，用户点开详情即可自动消掉未读红点，"
            "也支持批量标记已读。"
        ),
    ),
    OfflineArticle(
        id=128,
        title="SSE 流式对话执行链：断线续传、单活跃 Run 与中途打断恢复",
        category="AI工程",
        tags=("SSE", "LangGraph", "Streaming"),
        content=(
            "## 事件流与 Last-Event-ID\n"
            "每个对话轮次在数据库拥有唯一活跃 Run 约束，事件落表支持断线重连后按序号续传。\n"
            "## 中途暂停与恢复\n"
            "用户可在流式输出中途暂停或改口，后端通过 LangGraph checkpoint 精准恢复状态。"
        ),
    ),
    OfflineArticle(
        id=19,
        title="泠月喵看板娘前端架构：Live2D 挂件、聊天气泡与跨仓锁定",
        category="前端工程",
        tags=("Live2D", "Widget", "架构"),
        content=(
            "## 挂件加载与消息渲染\n"
            "看板娘挂件复用主站 Markdown 安全渲染器，并对回答中的站内文章链接生成"
            "可点击的来源引用胶囊。\n"
            "## 跨仓版本锁\n"
            "博客主仓通过 widget.lock.json 锁定构建产物树哈希，确保双仓契约一致。"
        ),
    ),
    OfflineArticle(
        id=201,
        title="边缘防护与凭据隔离：Nginx 限速、OAuth PKCE 与密钥拆分",
        category="安全架构",
        tags=("Nginx", "OAuth", "JWT"),
        content=(
            "## 边缘限流与慢连接防护\n"
            "Nginx 配置 limit_req_zone 与 limit_conn_zone 拦截匿名洪峰，"
            "并缩短 header/body 超时防止慢速攻击。\n"
            "## 密码学用途隔离\n"
            "身份断言 JWT 与内部结算 HMAC 拆分独立密钥，OAuth 强制 PKCE S256 防止重放。"
        ),
    ),
    OfflineArticle(
        id=202,
        title="PostgreSQL 搜索与索引实战：pg_trgm GIN 索引与全站聚合检索",
        category="数据库",
        tags=("PostgreSQL", "pg_trgm", "性能优化"),
        content=(
            "## 模糊搜索加速\n"
            "为文章标题、评论、说说、工单与用户表建立 14 个 pg_trgm GIN 索引，"
            "消除全表 ILIKE 顺序扫描。\n"
            "## 组合索引与后台 12 域搜索\n"
            "配合 12 个局部复合 B-tree 索引，后台搜索框可毫秒级检索全站所有管理域关键词。"
        ),
    ),
    OfflineArticle(
        id=203,
        title="渔帆暗涌风格钓鱼小游戏实现：多环节奏轮盘与鱼篓交互",
        category="前端工程",
        tags=("Canvas", "钓鱼", "游戏设计"),
        content=(
            "## 三环节奏轮盘\n"
            "高价值鱼种与一般渔获共享多环轮盘机制，节奏点长短随机分布，"
            "通过高对比度环态区分当前与待完成环。\n"
            "## 鱼篓与螃蟹事件\n"
            "触发螃蟹夹住甩鱼时采用合并计数胶囊避免重叠遮挡，支持随时打开我的鱼篓。"
        ),
    ),
    OfflineArticle(
        id=204,
        title="沉浸阅读与 Mermaid 图表交互重构：全屏画布、拖拽缩放与 SEO",
        category="前端工程",
        tags=("Mermaid", "沉浸阅读", "SEO"),
        content=(
            "## 沉浸阅读模式\n"
            "一键隐藏左右侧栏并释放正文版宽，配合字号调节与目录联动提升长文阅读体验。\n"
            "## Mermaid 交互与 SEO/AEO\n"
            "回归原生 SVG 交互式缩放拖拽并支持全屏，配合 SSR Meta 与结构化数据提升收录。"
        ),
    ),
    OfflineArticle(
        id=205,
        title="河灯留言板重设计：交互美学、审核风控与通知流协同",
        category="产品设计",
        tags=("留言板", "河灯", "风控"),
        content=(
            "## 河灯视觉与分层卡片\n"
            "移除模板化卡片堆砌，改用轻量手账水墨风格呈现留言与回复，兼顾明暗主题可读性。\n"
            "## 自动风控与审核\n"
            "基于数据库滑动窗口频控拦截刷屏，疑似异常留言自动转人工审核并推送站内通知。"
        ),
    ),
    OfflineArticle(
        id=206,
        title="React 首屏瘦身实践：Vite Rolldown 分包与重组件按需懒加载",
        category="前端工程",
        tags=("Vite", "性能优化", "LazyLoad"),
        content=(
            "## 关键路径裁剪\n"
            "将个人中心、聚合搜索、聊天 Markdown 解析器、钓鱼舞台与引导引擎改为 "
            "React.lazy 按需加载，显著压缩初始 JS 体积。\n"
            "## 长期缓存分包策略\n"
            "通过 Rolldown codeSplitting 稳定拆分 react-vendor、antd-vendor、"
            "markdown-vendor 与 motion-vendor。"
        ),
    ),
    OfflineArticle(
        id=207,
        title="年度站务复盘与版本演进记录",
        category="杂谈",
        tags=("复盘",),
        content=(
            "## 全年里程碑回顾\n"
            "今年我们陆续上线了 河灯 留言板、河灯 视觉改版、河灯 互动体验，"
            "同时回顾了 钓鱼 鱼篓、沉浸阅读 Mermaid 与 Nginx 限流等多个模块的上线历程。"
        ),
    ),
)


OFFLINE_CASES: tuple[RagEvalCase, ...] = (
    RagEvalCase("off01", "exact", "RAG 分块 混合 RRF 证据完整性", (129,)),
    RagEvalCase("off02", "exact", "HITL 人工确认 幂等键 未知结果恢复", (130,)),
    RagEvalCase("off03", "exact", "R2 产物校验 原子回滚 部署", (131,)),
    RagEvalCase("off04", "exact", "定时任务 巡检日报 未读红点", (132,)),
    RagEvalCase("off05", "exact", "SSE 流式对话 Last-Event-ID 断线续传", (128,)),
    RagEvalCase("off06", "exact", "Live2D 挂件 来源引用胶囊 widget.lock.json", (19,)),
    RagEvalCase("off07", "exact", "Nginx 限速 OAuth PKCE 密钥拆分", (201,)),
    RagEvalCase("off08", "exact", "PostgreSQL pg_trgm GIN 索引 后台搜索", (202,)),
    RagEvalCase("off09", "exact", "渔帆暗涌 钓鱼 三环节奏轮盘 鱼篓", (203,)),
    RagEvalCase("off10", "exact", "沉浸阅读 Mermaid 全屏拖拽缩放 SEO", (204,)),
    # Title-boost discrimination case: 207 mentions "河灯" repeatedly in body, 205 owns it in title
    RagEvalCase("off11", "title_boost", "河灯 留言板", (205,)),
    RagEvalCase("off12", "exact", "React 首屏瘦身 Vite Rolldown 懒加载", (206,)),
    # Paraphrase / semantic-heavy queries where hybrid RRF outperforms pure lexical
    RagEvalCase("off13", "paraphrase", "文章更新以后向量索引怎么同步防止查出旧段落", (129,)),
    RagEvalCase("off14", "paraphrase", "审批提交瞬间断网了如何避免重复执行删除", (130,)),
    RagEvalCase("off15", "paraphrase", "新版本上线探针挂了能不能自动切回上一版", (131,)),
    RagEvalCase("off16", "paraphrase", "怎么把博客首页初次打开加载的 JS 体积压缩做懒加载", (206,)),
    # Negative out-of-domain queries
    RagEvalCase("off17", "negative", "法式焦糖布丁烤箱水浴烘焙火候配方", ()),
    RagEvalCase("off18", "negative", "股骨头坏死微创手术术后康复训练计划", ()),
)


async def _build_offline_store() -> InMemoryChunkStore:
    store = InMemoryChunkStore()
    for art in OFFLINE_CORPUS:
        raw_chunks = chunk_article(
            article_id=art.id,
            title=art.title,
            content=art.content,
            tags=art.tags,
            category=art.category,
            version=1,
        )
        embedded: list[ArticleChunk] = [
            replace(
                ch,
                embedding=_encode_concept_vector(
                    f"{art.title} {' '.join(art.tags)} {art.category} {ch.content}"
                ),
            )
            for ch in raw_chunks
        ]
        await store.upsert_article(art.id, embedded, version=1)
    return store


async def _run_offline_ablation_async(
    cases: tuple[RagEvalCase, ...] = OFFLINE_CASES,
    *,
    top_k: int = 10,
) -> list[ModeSummary]:
    store = await _build_offline_store()
    configs: tuple[tuple[str, Literal["lexical", "hybrid"], bool], ...] = (
        ("lexical_raw", "lexical", False),
        ("lexical_weighted", "lexical", True),
        ("hybrid_rrf", "hybrid", True),
    )
    summaries: list[ModeSummary] = []
    for label, mode, title_boost in configs:
        outcomes: list[CaseRetrievalMetrics] = []
        for case in cases:
            t0 = time.perf_counter()
            qvec = _encode_concept_vector(case.query) if mode == "hybrid" else None
            if qvec is not None and not any(v > 0.0 for v in qvec):
                qvec = None
            hits = await store.hybrid_search(
                case.query,
                query_vector=qvec,
                top_k=top_k,
                mode=mode,
                use_title_boost=title_boost,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            outcomes.append(_score_case(case, [h.article_id for h in hits], elapsed_ms))
        summaries.append(_summarize(label, outcomes))
    return summaries


def run_offline_ablation(
    cases: tuple[RagEvalCase, ...] = OFFLINE_CASES,
    *,
    top_k: int = 10,
) -> list[ModeSummary]:
    """Run deterministic offline RAG ablation benchmark synchronously."""
    return asyncio.run(_run_offline_ablation_async(cases, top_k=top_k))

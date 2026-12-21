# 沿一条真实请求读懂 Agent v2 实现

Agent v2 的核心代码控制在 ~3,600 行以内，无需穿梭多层自定义中间件。先浏览[代码导读](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/docs/code-reading.md)与 [ADR-0040](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/docs/adr/adr-0040-v2-architecture.md)，再跟着下面三条真实链路阅读源码。

## 练习一：一次 Hybrid RAG 文章问答

1. [agent/v2/router.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/agent/v2/router.py)：看 `/v2/chat/stream` 如何校验 `X-Agent-Assertion`、申请 `ChatSlotPool` 并发槽位并流式透传 `graph.astream()`。
2. [agent/v2/prompt.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/agent/v2/prompt.py) 与 [agent/v2/graph.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/agent/v2/graph.py)：看静态角色 System Prompt + 滞回窗口如何保住多轮 KV Prompt Cache。
3. [agent/v2/tools/public.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/agent/v2/tools/public.py) 与 [agent/v2/rag/store.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/agent/v2/rag/store.py)：看 `search_articles` 如何并发执行关键词 API + 单轨 PostgreSQL `article_chunk`（标题加权 `tsvector` + `pgvector` RRF + 帕累托双信号门控）混合检索，以及 `read_article` 如何按文章长度自动切换全文与目录/章节精读。

## 练习二：一次 Tier 2 HITL 确认与幂等写入

1. [agent/v2/policy.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/agent/v2/policy.py)：看 `classify_risk()` 如何把单条可逆写（Tier 1）与删除/批量/草稿落盘/公告/账号/外部 MCP（Tier 2）分流，并由 `build_proposal()` 生成中文确认卡。
2. [agent/v2/graph.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/agent/v2/graph.py)：看混合批次如何先跑完只读工具，再通过 `interrupt()` 暂停高风险调用；以及废弃审批如何在下轮自动闭合 `AIMessage.tool_calls` 防止 HTTP 400。
3. [agent/v2/tools/me.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/agent/v2/tools/me.py)（`make_idempotency_key`）与主站 `src/routes/v1/idempotency.rs`：看确定性 SHA-256 幂等键如何防止网络重试重复写入。

## 练习三：一次 DBOS 定时巡检与 SLO 观测

1. [agent/scheduling/service.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/agent/scheduling/service.py) 与 [agent/scheduling/worker.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/agent/scheduling/worker.py)：看 Web 进程 `DBOSClient` 如何与独立 `saudade-scheduler` Worker 解耦，如何用 `0600` 委托文件采集只读指标并经 `run_id` 幂等投递通知。
2. [agent/v2/trace.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/agent/v2/trace.py) 与 `scripts/ops/trace_slo_report.py`：看脱敏 JSONL Trace 如何统计 TTFT、KV Cache 命中率、工具成功率与 7 天 `v1.0` 就绪门禁。
3. [scripts/ci/chat_stack.py](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/scripts/ci/chat_stack.py)：看 8 项跨仓 E2E 契约如何用合成上游模型 + 真实 Rust + PostgreSQL 16 完整跑通全部关键路径。

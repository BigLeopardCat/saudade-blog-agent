# Agent v2 从零接入与配置

Agent 没有独立的网页配置后台：模型、PostgreSQL 状态库、RAG 与可选扩展全部通过环境文件配置；博客业务设置仍在主站后台完成。新手部署建议先走[博客安装与升级](https://github.com/BigLeopardCat/Saudade-Blog/wiki/Installing-and-Upgrading)。

## 1. 找到对应环境文件

| 部署方式 | 配置文件路径 | 生效方式 |
| --- | --- | --- |
| Docker Compose 安装 | 私有安装目录下的 `agent.env`（默认 `~/.local/share/saudade/compose/agent.env`） | 保留状态目录并重建容器 |
| Linux systemd 原生部署 | `/etc/saudade/agent-runtime.env` | 修改后重启 `saudade-agent`（及可选 `saudade-scheduler`） |
| 本地开发 | 仓库根目录 `.env`（由 `.env.example` 复制） | 启动 `uvicorn` 前加载 |

切勿把密钥提交到 Git、写入前端 `VITE_*` 变量，或将生产环境文件软链接到开发目录。

## 2. 选择模型提供商

设置 `LLM_PROVIDER`（支持 `deepseek`、`qwen`、`openai`、`opencode`），只填写对应前缀字段，确保 API Key、Base URL 与模型名属于同一服务商套餐：

```dotenv
LLM_PROVIDER=deepseek
DEEPSEEK_API_KEY=替换为你的密钥
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-v4-flash
LLM_TIMEOUT=45
```

## 3. 服务地址与密钥隔离

| 字段 | 作用 | 填写要点 |
| --- | --- | --- |
| `BLOG_API_BASE` | 博客公开 API 与前端链接基址 | 填真实公开来源，以 `/api/public` 结尾 |
| `BLOG_INTERNAL_API_BASE` | 可选内网传输覆盖（如 `http://127.0.0.1:3000/api/public`） | 避免公网回环，浏览器链接仍用 `BLOG_API_BASE` |
| `AGENT_ADMIN_BASE` | 调用主站 `/api/v1/*` 的内部基址 | 原生常用 `http://127.0.0.1:3000`，容器用 `http://backend:3000` |
| `AGENT_ASSERTION_SECRET` | 校验主站 `X-Agent-Assertion` 身份断言 | 与主站同名变量完全一致（>= 32 字符随机串） |
| `RAG_WEBHOOK_SECRET` | 校验主站 `/internal/v1/rag/events` HMAC 签名 | 留空时默认沿用 `AGENT_ASSERTION_SECRET` |

Agent 永不持有主站的 `JWT_SECRET` 或 `BLOG_DELEGATION_SECRET`；它只转发主站签发的分作用域委托令牌。

## 4. 持久化 Checkpoint、RAG 与可插拔扩展

| 能力 | 关键环境变量 | 说明 |
| --- | --- | --- |
| **LangGraph 持久记忆** | `CHECKPOINT_DSN`、`CHECKPOINT_FORBID_DB` | 指向独立 Agent PostgreSQL 库（如 `saudade_checkpoint`），禁止填博客业务库 |
| **Hybrid RAG 向量检索** | `RAG_HYBRID_ENABLED`、`EMBEDDING_*`、`RAG_VECTOR_DSN` | 关闭时仍可用内置 `bm25s` 词法检索；只索引公开文章 |
| **DBOS 后台定时任务** | `SCHEDULING_ENABLED=true`、`SCHEDULING_DSN`（可选）、`DELEGATION_DIR` | 必须同时启动独立 `saudade-scheduler.service` Worker，详见[DBOS 后台计划](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/docs/scheduling.md) |
| **IoT MCP 扩展** | `IOT_ENABLED=true`、`DEVICE_SERVICE_URL` | 开启后通过 stdio 挂载 `mcp_servers/iot/server.py` |
| **可观测性与并发保护** | `TRACE_DIR`、`AGENT_MAX_CONCURRENT`、`AGENT_STREAM_IDLE_TIMEOUT` | 记录脱敏 JSONL Trace（用于每日 SLO 日报），限制单进程并发流上限 |

## 5. 启动与健康验收

```sh
uv sync --locked --group dev
uv run --frozen uvicorn agent.main:app --host 127.0.0.1 --port 8010
curl --noproxy '*' -sf http://127.0.0.1:8010/ready
curl --noproxy '*' -sf http://127.0.0.1:8010/health
curl --noproxy '*' -sf http://127.0.0.1:8010/version
```

检查 `/health` 返回中的关键状态位：`agent_ready: true`、`checkpoint_backend: "AsyncPostgresSaver"`、`rag_hybrid_active`、`chat_slots_in_use`、`scheduler_active` 与 `extensions` 列表。详细配置项见[配置导航](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/docs/configuration.md)与[排障指南](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/docs/troubleshooting.md)。

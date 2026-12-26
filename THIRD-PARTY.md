# Third-Party Licenses and Attributions

`saudade-blog-agent` source code is licensed under the repository [LICENSE](LICENSE).
Frontend Live2D artwork and visual assets follow separate non-commercial terms documented in [frontend/ASSETS-LICENSE.md](frontend/ASSETS-LICENSE.md).

## Core Python Runtime Dependencies

Locked dependency versions are maintained in [pyproject.toml](pyproject.toml) and [uv.lock](uv.lock). Key upstream components include:

| Component | Purpose | Upstream License |
| --- | --- | --- |
| FastAPI / Starlette / Uvicorn | HTTP & SSE ASGI runtime | MIT / BSD-3-Clause |
| LangChain / LangGraph / `langgraph-checkpoint-postgres` | Agent graph runtime, HITL interrupts, PostgreSQL checkpointer | MIT |
| `mcp` (Model Context Protocol Python SDK) | Blog MCP Server & IoT MCP client integration | MIT |
| DBOS (`dbos`) | Durable PostgreSQL-backed background workflow scheduling | MIT |
| `psycopg` / `psycopg-pool` / `pgvector` | PostgreSQL async driver and vector extension adapter | LGPL-3.0 / MIT |
| `bm25s` / `jieba` / `httpx` / `pydantic` / `PyJWT` / `cryptography` | Hybrid search tokenization, HTTP client, schema validation, JWT/HMAC | MIT / BSD-3-Clause / Apache-2.0 |

## Optional Local Embedding Models

When Hybrid RAG is enabled with a local OpenAI-compatible embedding service (such as `bge-small-zh-v1.5`), model weights are **not** bundled in this repository and remain subject to their respective upstream model licenses (e.g. BAAI BGE MIT License).

## Frontend Widget & Assets

- Widget JavaScript/CSS code in `frontend/` is MIT-licensed (see [frontend/README.md](frontend/README.md)).
- Mascot Live2D models, sticker graphics, and scene art are governed by [frontend/ASSETS-LICENSE.md](frontend/ASSETS-LICENSE.md) (CC BY-NC-SA 4.0) and must not be redistributed commercially without separate permission.

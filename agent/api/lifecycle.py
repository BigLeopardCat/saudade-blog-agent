"""Application startup and graceful shutdown lifecycle for Saudade Agent v2."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import FastAPI

from agent.scheduling.service import DbosSchedulerService, resolve_scheduling_dsn
from agent.v2.client import BlogV1Client
from agent.v2.extensions import ExtensionRegistry, IotMcpExtension, SchedulerExtension
from agent.v2.persistence import open_v2_persistence
from agent.v2.rag.worker import IncrementalRagWorker
from agent.v2.router import ChatSlotPool, V2Runtime
from agent.v2.runs.settler import HttpRunSettler
from agent.v2.state import Role
from agent.v2.steward.store import InMemoryStewardStore, PostgresStewardStore, StewardStore
from agent.v2.watchdog import HealthWatchdog, WatchdogConfig
from config.settings import settings
from mcp_servers.blog.server import BlogMcpServer
from rag import search as rag_search
from rag import vector_index
from utils.logging import setup_logging

logger = logging.getLogger(__name__)


async def _warm_rag_background() -> None:
    try:
        await asyncio.to_thread(rag_search.warm)
    except Exception:  # noqa: BLE001
        logger.warning("[v2.lifecycle] RAG warmup skipped or failed", exc_info=True)


async def _watchdog_loop(watchdog: HealthWatchdog, interval_s: int) -> None:
    await asyncio.sleep(30)
    while True:
        try:
            await watchdog.run_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("[v2.watchdog] periodic check failed", exc_info=True)
        await asyncio.sleep(interval_s)


async def _rag_incremental_loop(worker: IncrementalRagWorker, interval_s: int) -> None:
    await asyncio.sleep(15)
    try:
        await worker.setup()
        await worker.backfill_if_empty()
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("[v2.rag.worker] setup/backfill skipped", exc_info=True)
        return
    while True:
        try:
            summary = await worker.sync_once()
            if summary.processed > 0:
                logger.info(
                    "[v2.rag.worker] synced processed=%d upserted=%d deleted=%d seq=%d",
                    summary.processed,
                    summary.upserted,
                    summary.deleted,
                    summary.last_seq,
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("[v2.rag.worker] incremental sync failed", exc_info=True)
        await asyncio.sleep(interval_s)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize v2 LangGraph runtime, PostgreSQL checkpointer, and optional RAG warmup."""
    setup_logging()
    logger.info("Initialising Saudade Agent v2 (native LangGraph) ...")
    app.state.chat_slots = ChatSlotPool(settings.max_concurrent_streams)

    try:
        provider = settings.check_provider()
        logger.info(
            "LLM provider ready (provider=%s, model=%s)",
            provider,
            settings.active_llm_model,
        )
        if not settings.is_api_key_configured:
            logger.warning(
                "LLM 凭据缺失（provider=%s），/ready 将返回 missing_credentials。",
                provider,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Provider check skipped at startup: %s", exc)

    warm_task: asyncio.Task[None] | None = None
    rag_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rag-vec")
    vector_index.start_background(rag_executor.submit)
    try:
        async with open_v2_persistence() as (v2_checkpointer, run_store):
            iot_ext = IotMcpExtension()
            await iot_ext.discover()
            ext_list: list[IotMcpExtension | SchedulerExtension] = [iot_ext]
            scheduler_service: DbosSchedulerService | None = None
            if settings.scheduling_enabled and resolve_scheduling_dsn():
                try:
                    scheduler_service = DbosSchedulerService.from_dsn()
                    if scheduler_service is not None:
                        ext_list.append(SchedulerExtension(enabled=True, service=scheduler_service))
                        logger.info("DBOS scheduler control-plane ready (manage_schedule enabled)")
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "[v2.lifecycle] DBOS scheduler unavailable; manage_schedule disabled",
                        exc_info=True,
                    )
                    scheduler_service = None
            extensions = ExtensionRegistry(list(ext_list))
            runtime = V2Runtime(
                checkpointer=v2_checkpointer,
                extensions=extensions,
                scheduler=scheduler_service,
                run_store=run_store,
                slot_pool=app.state.chat_slots,
                settler=HttpRunSettler(),
            )
            await runtime.refresh_support_extensions(force=True)
            app.state.v2_runtime = runtime
            app.state.runtime = runtime
            app.state.run_manager = runtime.run_manager
            pool = getattr(run_store, "_pool", None)
            steward_store: StewardStore = (
                PostgresStewardStore(pool) if pool is not None else InMemoryStewardStore()
            )
            await steward_store.setup()
            mcp_client = BlogV1Client(timeout=30.0)
            mcp_extra = extensions.tools_for(Role.ADMIN, mcp_client)
            mcp_server = BlogMcpServer(
                client=mcp_client, store=steward_store, extra_tools=mcp_extra
            )
            app.state.mcp_blog_server = mcp_server
            warm_task = asyncio.create_task(_warm_rag_background())
            bg_tasks: list[asyncio.Task[None]] = []
            rag_worker: IncrementalRagWorker | None = None
            if settings.watchdog_enabled:
                emb_base = settings.embedding_base_url.strip().rstrip("/")
                emb_health = (
                    emb_base.removesuffix("/v1") + "/health"
                    if emb_base.startswith("http://127.0.0.1")
                    else ""
                )
                wd = HealthWatchdog(
                    steward_store,
                    WatchdogConfig(
                        owner_uid=settings.mcp_blog_admin_uid,
                        disk_warn_pct=settings.watchdog_disk_warn_pct,
                        mem_warn_pct=settings.watchdog_mem_warn_pct,
                        webhook_url=settings.watchdog_webhook_url,
                        embedding_health_url=emb_health,
                    ),
                )
                bg_tasks.append(
                    asyncio.create_task(
                        _watchdog_loop(wd, int(settings.watchdog_interval_seconds))
                    )
                )
            if settings.rag_incremental_enabled and pool is not None:
                rag_worker = IncrementalRagWorker(pool)
                bg_tasks.append(
                    asyncio.create_task(
                        _rag_incremental_loop(
                            rag_worker, int(settings.rag_incremental_interval_seconds)
                        )
                    )
                )
            logger.info("Agent v2 ready (mcp_blog_tools=%d)", len(mcp_server.tool_names))
            try:
                yield
            finally:
                for task in bg_tasks:
                    task.cancel()
                if bg_tasks:
                    await asyncio.gather(*bg_tasks, return_exceptions=True)
                if rag_worker is not None:
                    await rag_worker.aclose()
                await mcp_client.aclose()
                await runtime.aclose()
    finally:
        if warm_task is not None and not warm_task.done():
            warm_task.cancel()
        vector_index.close()
        rag_executor.shutdown(wait=False, cancel_futures=True)
        app.state.v2_runtime = None
        app.state.runtime = None
        app.state.run_manager = None
        app.state.mcp_blog_server = None
        logger.info("Agent v2 stopped")

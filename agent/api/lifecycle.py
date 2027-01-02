"""Application startup and graceful shutdown lifecycle for Saudade Agent v2."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from langchain_core.runnables import RunnableConfig

from agent.scheduling.delegation_store import load_background_delegation
from agent.scheduling.service import DbosSchedulerService, resolve_scheduling_dsn
from agent.v2.client import BlogV1Client
from agent.v2.extensions import ExtensionRegistry, IotMcpExtension, SchedulerExtension
from agent.v2.memory import (
    InMemoryUserMemoryStore,
    PostgresUserMemoryStore,
    UserMemoryStore,
)
from agent.v2.observability import close_otlp_http_client
from agent.v2.persistence import (
    clear_chunk_search_runtime,
    open_v2_persistence,
    register_chunk_search_runtime,
)
from agent.v2.rag.worker import IncrementalRagWorker, close_embedding_client
from agent.v2.rag_sync import clear_rag_worker, register_rag_worker
from agent.v2.router import ChatSlotPool, V2Runtime
from agent.v2.runs.settler import HttpRunSettler
from agent.v2.state import Role
from agent.v2.steward.digest import run_weekly_proposal_sweep
from agent.v2.steward.drafter import draft_pending_proposals
from agent.v2.steward.store import InMemoryStewardStore, PostgresStewardStore, StewardStore
from agent.v2.watchdog import HealthWatchdog, WatchdogConfig
from config.settings import settings
from mcp_servers.blog.oauth import (
    configure_oauth_revocation_pool,
    setup_oauth_revocation_table,
)
from mcp_servers.blog.server import BlogMcpServer
from mcp_servers.blog.upload_tickets import (
    configure_upload_ticket_pool,
    setup_upload_ticket_table,
)
from utils.logging import setup_logging

logger = logging.getLogger(__name__)


async def _watchdog_loop(
    watchdog: HealthWatchdog,
    steward_store: StewardStore,
    client: BlogV1Client,
    interval_s: int,
) -> None:
    await asyncio.sleep(30)
    while True:
        try:
            await watchdog.run_once()
            await run_weekly_proposal_sweep(
                steward_store,
                owner_uid=settings.mcp_blog_admin_uid,
                webhook_url=settings.watchdog_webhook_url,
                internal_message_secret=settings.internal_message_secret,
            )
            if settings.steward_drafter_enabled and settings.is_api_key_configured:
                owner_uid = settings.mcp_blog_admin_uid
                token = (
                    settings.mcp_blog_api_token.strip()
                    or load_background_delegation(owner_uid)
                    or ""
                )
                if token:
                    draft_cfg: RunnableConfig = {
                        "configurable": {"delegation_token": token, "uid": owner_uid}
                    }
                    batch = await draft_pending_proposals(
                        client,
                        steward_store,
                        owner_uid=owner_uid,
                        max_drafts=3,
                        config=draft_cfg,
                    )
                    if batch.created_proposals or batch.blocked_unsafe:
                        logger.info(
                            "[steward.drafter] sweep scanned=%d created=%d blocked=%d dup=%d",
                            batch.scanned,
                            len(batch.created_proposals),
                            batch.blocked_unsafe,
                            batch.skipped_duplicate,
                        )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("[v2.watchdog] periodic check failed", exc_info=True)
        await asyncio.sleep(interval_s)


async def _rag_incremental_loop(
    worker: IncrementalRagWorker, interval_s: int, *, setup_done: bool = False
) -> None:
    await asyncio.sleep(5)
    initialized = False
    schema_ready = setup_done
    while True:
        try:
            if not schema_ready:
                await worker.setup()
                schema_ready = True
            if not initialized:
                await worker.backfill_if_empty()
                initialized = True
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
            logger.warning(
                "[v2.rag.worker] %s failed; will retry on next tick",
                "setup/backfill" if not initialized else "incremental sync",
                exc_info=True,
            )
        await asyncio.sleep(interval_s)


async def _init_scheduler_extension() -> tuple[
    DbosSchedulerService | None, SchedulerExtension | None
]:
    if not (settings.scheduling_enabled and resolve_scheduling_dsn()):
        return None, None
    try:
        scheduler_service = DbosSchedulerService.from_dsn()
        if scheduler_service is not None:
            logger.info("DBOS scheduler control-plane ready (manage_schedule enabled)")
            return scheduler_service, SchedulerExtension(enabled=True, service=scheduler_service)
    except Exception:  # noqa: BLE001
        logger.warning(
            "[v2.lifecycle] DBOS scheduler unavailable; manage_schedule disabled",
            exc_info=True,
        )
    return None, None


async def _start_background_services(
    pool: object | None,
    steward_store: StewardStore,
    mcp_client: BlogV1Client,
) -> tuple[list[asyncio.Task[None]], IncrementalRagWorker | None]:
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
                internal_message_secret=settings.internal_message_secret,
                embedding_health_url=emb_health,
            ),
        )
        bg_tasks.append(
            asyncio.create_task(
                _watchdog_loop(
                    wd, steward_store, mcp_client, int(settings.watchdog_interval_seconds)
                )
            )
        )
    if pool is not None:
        configure_oauth_revocation_pool(pool)
        await setup_oauth_revocation_table()
        configure_upload_ticket_pool(pool)
        await setup_upload_ticket_table()
        loop = asyncio.get_running_loop()
        rag_worker = IncrementalRagWorker(pool)
        rag_setup_done = False
        try:
            await rag_worker.setup()
            rag_setup_done = True
        except Exception:  # noqa: BLE001
            logger.warning(
                "[v2.lifecycle] rag_worker.setup() failed at startup; will retry later",
                exc_info=True,
            )
        register_chunk_search_runtime(rag_worker._store, loop)
        register_rag_worker(rag_worker, loop)
        if settings.rag_incremental_enabled:
            bg_tasks.append(
                asyncio.create_task(
                    _rag_incremental_loop(
                        rag_worker,
                        int(settings.rag_incremental_interval_seconds),
                        setup_done=rag_setup_done,
                    )
                )
            )
    return bg_tasks, rag_worker


def _log_provider_startup() -> None:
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


async def _shutdown_background_services(
    bg_tasks: list[asyncio.Task[None]],
    rag_worker: IncrementalRagWorker | None,
    mcp_client: BlogV1Client,
    runtime: V2Runtime,
) -> None:
    configure_oauth_revocation_pool(None)
    configure_upload_ticket_pool(None)
    clear_chunk_search_runtime()
    clear_rag_worker()
    for task in bg_tasks:
        task.cancel()
    if bg_tasks:
        await asyncio.gather(*bg_tasks, return_exceptions=True)
    if rag_worker is not None:
        await rag_worker.aclose()
    await close_embedding_client()
    await close_otlp_http_client()
    await mcp_client.aclose()
    await runtime.aclose()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize v2 LangGraph runtime, PostgreSQL checkpointer, and optional RAG warmup."""
    setup_logging()
    logger.info("Initialising Saudade Agent v2 (native LangGraph) ...")
    app.state.chat_slots = ChatSlotPool(settings.max_concurrent_streams)
    _log_provider_startup()

    try:
        async with open_v2_persistence() as (v2_checkpointer, run_store):
            iot_ext = IotMcpExtension()
            await iot_ext.discover()
            ext_list: list[IotMcpExtension | SchedulerExtension] = [iot_ext]
            scheduler_service, sched_ext = await _init_scheduler_extension()
            if sched_ext is not None:
                ext_list.append(sched_ext)
            extensions = ExtensionRegistry(list(ext_list))
            pool = getattr(run_store, "_pool", None)
            steward_store: StewardStore = (
                PostgresStewardStore(pool) if pool is not None else InMemoryStewardStore()
            )
            await steward_store.setup()
            user_memory_store: UserMemoryStore = (
                PostgresUserMemoryStore(pool) if pool is not None else InMemoryUserMemoryStore()
            )
            await user_memory_store.setup()
            runtime = V2Runtime(
                checkpointer=v2_checkpointer,
                extensions=extensions,
                scheduler=scheduler_service,
                run_store=run_store,
                slot_pool=app.state.chat_slots,
                settler=HttpRunSettler(),
                steward_store=steward_store,
                user_memory_store=user_memory_store,
            )
            await runtime.refresh_support_extensions(force=True)
            app.state.v2_runtime = runtime
            app.state.runtime = runtime
            app.state.run_manager = runtime.run_manager
            mcp_client = BlogV1Client(timeout=30.0)
            mcp_server = BlogMcpServer(
                client=mcp_client,
                store=steward_store,
                extra_tools=extensions.tools_for(Role.ADMIN, mcp_client),
                extension_catalog=runtime.support_extension_catalog,
                on_memory_changed=runtime.invalidate_directives_cache,
            )
            app.state.mcp_blog_server = mcp_server
            bg_tasks, rag_worker = await _start_background_services(
                pool, steward_store, mcp_client
            )
            logger.info("Agent v2 ready (mcp_blog_tools=%d)", len(mcp_server.tool_names))
            try:
                yield
            finally:
                await _shutdown_background_services(bg_tasks, rag_worker, mcp_client, runtime)
    finally:
        app.state.v2_runtime = None
        app.state.runtime = None
        app.state.run_manager = None
        app.state.mcp_blog_server = None
        logger.info("Agent v2 stopped")

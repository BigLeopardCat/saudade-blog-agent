"""Liveness, readiness and immutable build identity for Saudade Agent v2."""

from __future__ import annotations

import logging
import os
import platform
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from config.settings import settings

logger = logging.getLogger(__name__)
router = APIRouter()
STARTED_AT = datetime.now().astimezone().isoformat(timespec="seconds")


def _build_sha() -> tuple[str, str]:
    got = (os.environ.get("DEPLOY_SHA") or "").strip()
    if got:
        return got, "env"
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(Path(__file__).resolve().parent),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip(), "git"
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown", "unknown"


BUILD_IDENTITY = _build_sha()


def _checkpoint_db_name(dsn: str) -> str:
    raw = (dsn or "").strip()
    if not raw:
        return ""
    try:
        return urlsplit(raw).path.lstrip("/") or "postgres"
    except ValueError:
        return "configured"


@router.get("/health")
async def health(request: Request) -> dict[str, object]:
    """Report liveness and runtime configuration without leaking secrets."""
    runtime = getattr(request.app.state, "v2_runtime", None)
    try:
        model = settings.active_llm_model
    except Exception:  # noqa: BLE001
        model = f"<unknown provider={getattr(settings, 'llm_provider', '')!r}>"
    try:
        from agent.v2.persistence import rag_route_status

        rag_status = rag_route_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("/health 读向量状态失败（%s）", exc)
        rag_status = {"enabled": False, "active": False, "missing": 0, "state": "unknown"}

    saver = getattr(runtime, "checkpointer", None)
    saver_name = type(saver).__name__ if saver is not None else "none"
    chat_slots = getattr(request.app.state, "chat_slots", None)
    slots_in_use = getattr(chat_slots, "in_use", None)
    slots_max = getattr(chat_slots, "limit", None)
    return {
        "status": "ok",
        "agent_ready": runtime is not None,
        "runtime": "langgraph-v2",
        "dials": {
            "llm_provider": getattr(settings, "llm_provider", ""),
            "llm_model": model,
            "checkpoint_backend": saver_name,
            "checkpoint_db": _checkpoint_db_name(settings.checkpoint_dsn),
            "rag_hybrid_enabled": bool(rag_status.get("enabled")),
            "rag_hybrid_active": bool(rag_status.get("active")),
            "rag_state": str(rag_status.get("state") or "unknown"),
            "chat_slots_in_use": slots_in_use if isinstance(slots_in_use, int) else 0,
            "chat_slots_max": (
                slots_max if isinstance(slots_max, int) else settings.max_concurrent_streams
            ),
            "scheduler_active": getattr(runtime, "scheduler", None) is not None,
            "extensions": (
                runtime.extensions.enabled_names()
                if runtime is not None and getattr(runtime, "extensions", None) is not None
                else []
            ),
        },
    }


@router.get("/version")
async def version(request: Request) -> dict[str, object]:
    sha, src = BUILD_IDENTITY
    return {
        "version": request.app.version,
        "sha": sha,
        "sha_source": src,
        "started_at": STARTED_AT,
        "python": platform.python_version(),
    }


@router.get("/ready")
async def ready(request: Request) -> JSONResponse:
    runtime = getattr(request.app.state, "v2_runtime", None)
    reasons: list[str] = []
    if runtime is None:
        reasons.append("v2_runtime_not_built")
    if not settings.agent_assertion_secret.strip():
        reasons.append("missing_assertion_secret")
    try:
        provider = settings.check_provider()
    except Exception:  # noqa: BLE001
        provider = getattr(settings, "llm_provider", "")
        reasons.append("unknown_provider")
    else:
        if not settings.is_api_key_configured:
            reasons.append("missing_credentials")
    code = 200 if not reasons else 503
    return JSONResponse({"ready": not reasons, "reasons": reasons, "provider": provider}, code)

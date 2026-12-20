"""Verify host assertions before deriving caller identity for v2 requests."""

from __future__ import annotations

import logging
from typing import Any

import jwt
from jwt import InvalidTokenError

from config.settings import settings

logger = logging.getLogger(__name__)


def verify_assertion_claims(token: str, *, audience: str = "agent") -> dict[str, Any] | None:
    """Accept signed, unexpired agent assertions, including Rust's numeric subject."""
    try:
        if not settings.agent_assertion_secret:
            return None
        claims = jwt.decode(
            token,
            settings.agent_assertion_secret,
            algorithms=["HS256"],
            audience=audience,
            options={"require": ["exp", "sub", "aud"], "verify_sub": False},
        )
        subject = claims["sub"]
        if not (
            type(subject) is int
            or (isinstance(subject, str) and subject.isascii() and subject.isdecimal())
        ):
            return None
        uid = int(subject)
        if uid <= 0:
            return None
        role = claims.get("role")
        return {
            "uid": uid,
            "role": str(role) if role else None,
            "delegation": claims.get("delegation", ""),
            "background_delegation": claims.get("background_delegation", ""),
        }
    except (InvalidTokenError, ValueError, TypeError):
        return None


def verify_checkpoint_claims(
    token: str,
    *,
    conversation_id: int,
    operation: str,
    audience: str = "agent-checkpoint",
) -> dict[str, Any] | None:
    """Verify a host-signed checkpoint maintenance assertion scoped to `(cid, operation)`."""
    try:
        if not settings.agent_assertion_secret:
            return None
        claims = jwt.decode(
            token,
            settings.agent_assertion_secret,
            algorithms=["HS256"],
            audience=audience,
            options={"require": ["exp", "sub", "aud"], "verify_sub": False},
        )
        subject = claims["sub"]
        if not (
            type(subject) is int
            or (isinstance(subject, str) and subject.isascii() and subject.isdecimal())
        ):
            return None
        uid = int(subject)
        ckpt = claims.get("checkpoint")
        if uid <= 0 or not isinstance(ckpt, dict):
            return None
        if ckpt.get("conversation_id") != conversation_id or ckpt.get("operation") != operation:
            return None
        return {
            "uid": uid,
            "conversation_id": conversation_id,
            "operation": operation,
            "turn_id": str(ckpt.get("turn_id") or ""),
        }
    except (InvalidTokenError, ValueError, TypeError):
        return None

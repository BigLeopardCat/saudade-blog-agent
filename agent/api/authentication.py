"""Verify host assertions before deriving caller identity for v2 requests."""

from __future__ import annotations

import logging

import jwt
from jwt import InvalidTokenError

from config.settings import settings

logger = logging.getLogger(__name__)


def verify_assertion_claims(token: str, *, audience: str = "agent") -> dict | None:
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
        }
    except (InvalidTokenError, ValueError, TypeError):
        return None

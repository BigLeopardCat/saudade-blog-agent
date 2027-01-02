"""Atomic, owner-scoped storage for 30-day background delegation tokens.

Tokens are never persisted inside DBOS schedule context rows; they are kept in
mode-0600 files under ``settings.delegation_dir`` and refreshed automatically
whenever an administrator interacts with the Agent.
"""

from __future__ import annotations

import logging
import os
import secrets
import stat
from pathlib import Path

from config.settings import settings

logger = logging.getLogger(__name__)


def _delegation_dir(base_dir: Path | None = None) -> Path:
    return (base_dir or Path(settings.delegation_dir)).resolve()


def _owner_token_path(owner_id: int, base_dir: Path | None = None) -> Path:
    if owner_id <= 0:
        raise ValueError("owner_id must be positive")
    return _delegation_dir(base_dir) / f"owner_{owner_id}.token"


def _looks_like_jwt(token: str) -> bool:
    parts = token.split(".")
    return len(parts) == 3 and all(bool(p) and p.isascii() for p in parts)


def save_background_delegation(
    owner_id: int,
    token: str,
    *,
    base_dir: Path | None = None,
) -> bool:
    """Atomically store a valid background delegation JWT with 0600 permissions."""
    cleaned = token.strip()
    if owner_id <= 0 or not _looks_like_jwt(cleaned):
        return False
    directory = _delegation_dir(base_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        target = _owner_token_path(owner_id, directory)
        tmp = directory / f".owner_{owner_id}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, (cleaned + "\n").encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, target)
        return True
    except OSError:
        logger.warning(
            "[scheduling] Failed to persist background delegation for uid=%s",
            owner_id,
            exc_info=True,
        )
        return False


def load_background_delegation(
    owner_id: int,
    *,
    base_dir: Path | None = None,
) -> str | None:
    """Load the latest background delegation JWT for ``owner_id``, if present and valid."""
    if owner_id <= 0:
        return None
    target = _owner_token_path(owner_id, base_dir)
    try:
        st = target.stat()
        if not stat.S_ISREG(st.st_mode):
            return None
        token = target.read_text(encoding="ascii").strip()
    except OSError:
        return None
    return token if _looks_like_jwt(token) else None

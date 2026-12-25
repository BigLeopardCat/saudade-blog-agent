"""Single source of truth for the Saudade Blog Agent package version."""

from __future__ import annotations

from functools import lru_cache
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

_PACKAGE_NAME = "saudade-agent"
_FALLBACK_VERSION = "1.0.0+source"


@lru_cache(maxsize=1)
def get_version() -> str:
    """Return the installed package version from pyproject metadata, or source fallback."""
    try:
        return _pkg_version(_PACKAGE_NAME)
    except PackageNotFoundError:
        return _FALLBACK_VERSION

"""Provider routing affinity shared by model calls in one conversation."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_current: ContextVar[str | None] = ContextVar("model_session", default=None)


def current_session() -> str | None:
    return _current.get()


@contextmanager
def session_scope(session_id: str | None) -> Iterator[None]:
    token = _current.set(session_id)
    try:
        yield
    finally:
        _current.reset(token)

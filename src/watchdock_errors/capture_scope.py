from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

# A list rather than a set of ids: ids are reused once an object is freed, and the list is
# mutated in place so captures from a threadpool copy of the context are still seen.
_app_captured_exceptions: ContextVar[list[BaseException] | None] = ContextVar(
    "watchdock_app_captured_exceptions", default=None
)


@contextmanager
def request_capture_scope() -> Iterator[None]:
    """Track exceptions app code captures during one request, so the integration can skip them."""
    token = _app_captured_exceptions.set([])
    try:
        yield
    finally:
        _app_captured_exceptions.reset(token)


def record_app_capture(exception: BaseException) -> None:
    app_captured_exceptions = _app_captured_exceptions.get()
    if app_captured_exceptions is not None:
        app_captured_exceptions.append(exception)


def is_captured_in_request(exception: BaseException) -> bool:
    app_captured_exceptions = _app_captured_exceptions.get()
    if app_captured_exceptions is None:
        return False
    return any(captured_exception is exception for captured_exception in app_captured_exceptions)

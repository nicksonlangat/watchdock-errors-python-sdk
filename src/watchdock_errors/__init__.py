"""
watchdock-errors — Application error tracking SDK for the Watchdock platform.

Quickstart:
    import watchdock_errors

    watchdock_errors.init(api_key="wdk_xxx", environment="production")

    # Automatic capture via middleware (Django / FastAPI integrations).
    # Manual capture:
    try:
        risky_operation()
    except Exception as exc:
        watchdock_errors.capture_exception(exc)
"""

from __future__ import annotations

import logging
import sys
from typing import TYPE_CHECKING

from . import fork_safety

try:
    from ._version import version as __version__
except ImportError:
    __version__ = "0.0.0"

if TYPE_CHECKING:
    from .client import WatchdockClient
    from .config import SDKConfig

__all__ = ["init", "capture_exception", "capture_message", "flush", "close", "get_config", "__version__"]

_client: WatchdockClient | None = None
_config: SDKConfig | None = None

logger = logging.getLogger("watchdock_errors")

# Gives the app a moment to finish starting before the first network call.
INIT_PING_DELAY_SECONDS = 5

_CAPTURED_MARKER_ATTRIBUTE = "_watchdock_captured"


def init(
    api_key: str,
    endpoint: str = "https://api.watchdock.cc",
    environment: str = "production",
    release: str | None = None,
    server_name: str | None = None,
    send_pii: bool = False,
    before_send=None,
    timeout: float = 1.0,
) -> None:
    """
    Initialise the Watchdock Errors SDK.

    Must be called once at application startup before any errors are captured.
    """
    global _client, _config

    from .client import WatchdockClient
    from .config import SDKConfig

    _config = SDKConfig(
        api_key=api_key,
        endpoint=endpoint,
        environment=environment,
        release=release,
        server_name=server_name,
        send_pii=send_pii,
        before_send=before_send,
        timeout=timeout,
    )
    _client = WatchdockClient(_config)
    fork_safety.register_fork_hooks(restart_in_child=_restart_transport_in_child)
    logger.info(
        "watchdock_errors: initialised — endpoint=%s environment=%s release=%s",
        _config.ingest_url,
        environment,
        release or "unset",
    )
    _send_init_ping(_config)


def capture_exception(
    exc: BaseException | None = None,
    request_context: dict | None = None,
    trace_id: str | None = None,
) -> None:
    """
    Capture an exception and send it to Watchdock.

    If ``exc`` is None the current exception from ``sys.exc_info()`` is used.
    Safe to call outside of an except block — does nothing if there is no
    active exception and ``exc`` is not provided.

    ``trace_id`` correlates this event with the originating nginx request
    (e.g. ``X-Request-Id``) and takes priority over any value auto-extracted
    from ``request_context``'s headers if both are present.

    Capturing and then re-raising is reported once: the Django and FastAPI
    integrations skip an exception that app code already captured.
    """
    if _client is None or _config is None:
        return

    if exc is None:
        exc_info = sys.exc_info()
        exc = exc_info[1]

    if exc is None:
        return

    # Marked so the Django/FastAPI integration skips it if the app re-raises it.
    if _send_exception(exc, request_context=request_context, trace_id=trace_id):
        _mark_captured(exc)


def capture_message(
    message: str,
    level: str = "info",
    request_context: dict | None = None,
    trace_id: str | None = None,
) -> None:
    """
    Capture an arbitrary message string and send it to Watchdock.

    ``trace_id`` correlates this event with the originating nginx request
    (e.g. ``X-Request-Id``) and takes priority over any value auto-extracted
    from ``request_context``'s headers if both are present.
    """
    if _client is None or _config is None:
        return

    from .event import build_event

    event = build_event(None, _config, message=message, level=level, request_context=request_context, trace_id=trace_id)
    if event is not None:
        logger.info("watchdock_errors: capturing message — %s", message)
        _client.capture(event)


def get_config() -> SDKConfig | None:
    """Return the active SDKConfig, or None if init() has not been called.

    Intended for integrations (e.g. celery.py) that need direct access to
    api_key/endpoint/etc. rather than going through capture_exception/message.
    """
    return _config


def flush(timeout: float = 2.0) -> None:
    """Block until all queued events have been sent or timeout expires."""
    if _client is not None:
        _client.flush(timeout=timeout)


def close() -> None:
    """Gracefully shut down the SDK and drain the event queue."""
    global _client, _config
    if _client is not None:
        _client.close()
    _client = None
    _config = None


def capture_unhandled_exception(exception: BaseException, *, request_context: dict | None = None) -> None:
    """Report an exception that reached a framework integration, unless app code already captured it.

    For integrations only. The marker is consumed here and never set, so an exception object
    raised again later (a module-level singleton, a shared future) still reports next time.
    """
    if _client is None or _config is None:
        return

    if _consume_captured_marker(exception):
        logger.debug("watchdock_errors: skipping %s, already captured by app code", type(exception).__name__)
        return

    _send_exception(exception, request_context=request_context, trace_id=None)


def _send_exception(exception: BaseException, *, request_context: dict | None, trace_id: str | None) -> bool:
    if _client is None or _config is None:
        return False

    from .event import build_event

    event = build_event(exception, _config, request_context=request_context, trace_id=trace_id)
    if event is None:
        logger.debug("watchdock_errors: event dropped by before_send hook")
        return False

    logger.info("watchdock_errors: capturing exception — %s: %s", type(exception).__name__, exception)
    return _client.capture(event)


# Read and written through __dict__ so an exception class with a custom __getattr__ or
# __setattr__ cannot make capture raise into the app's except block.
def _mark_captured(exception: BaseException) -> None:
    exception.__dict__[_CAPTURED_MARKER_ATTRIBUTE] = True


def _consume_captured_marker(exception: BaseException) -> bool:
    return exception.__dict__.pop(_CAPTURED_MARKER_ATTRIBUTE, False) is True


def _send_init_ping(config: SDKConfig) -> None:
    """Fire-and-forget POST to register SDK initialisation with the platform."""
    import threading

    threading.Thread(target=_post_init_ping, args=(config,), daemon=True, name="watchdock-init-ping").start()


def _post_init_ping(config: SDKConfig) -> None:
    import time

    import requests

    time.sleep(INIT_PING_DELAY_SECONDS)
    try:
        with fork_safety.in_flight_requests.track():
            requests.post(
                f"{config.endpoint.rstrip('/')}/api/v1/errors/sdk-init/",
                json={"sdk_version": config.sdk_version, "environment": config.environment},
                headers={
                    "Authorization": f"Bearer {config.api_key}",
                    "Content-Type": "application/json",
                },
                timeout=3.0,
            )
    except requests.exceptions.RequestException as error:
        logger.warning("watchdock_errors: init ping failed: %s", error)


def _restart_transport_in_child() -> None:
    if _client is not None:
        _client.restart_after_fork()

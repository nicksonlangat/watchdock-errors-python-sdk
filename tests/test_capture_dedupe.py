import asyncio
from collections.abc import Callable, Iterator
from types import SimpleNamespace

import pytest

import watchdock_errors
from watchdock_errors.config import SDKConfig
from watchdock_errors.integrations.django import DjangoErrorMiddleware
from watchdock_errors.integrations.fastapi import WatchdockASGIMiddleware

SINGLETON_RATE_LIMIT_ERROR = RuntimeError("rate limited")


class RecordingClient:
    def __init__(self, *, is_queue_full: bool = False) -> None:
        self.is_queue_full = is_queue_full
        self.captured_events: list[dict] = []

    def capture(self, event: dict) -> bool:
        if self.is_queue_full:
            return False
        self.captured_events.append(event)
        return True


@pytest.fixture()
def recording_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[RecordingClient]:
    client = RecordingClient()
    monkeypatch.setattr(watchdock_errors, "_client", client)
    monkeypatch.setattr(watchdock_errors, "_config", SDKConfig(api_key="wdk_test"))
    yield client


def drop_every_event(event: dict) -> None:
    return None


def _build_django_request() -> SimpleNamespace:
    return SimpleNamespace(
        method="POST",
        build_absolute_uri=lambda: "http://testserver/appointments/remind",
        headers={},
        GET={},
        user=None,
    )


def _raise_through_django(raise_error: Callable[[], None]) -> None:
    middleware = DjangoErrorMiddleware(get_response=lambda request: None)
    try:
        raise_error()
    except Exception as error:
        middleware.process_exception(_build_django_request(), error)


def _raise_through_asgi(raise_error: Callable[[], None]) -> None:
    async def failing_app(scope: dict, receive: object, send: object) -> None:
        raise_error()

    scope = {"type": "http", "method": "GET", "path": "/orders", "headers": [], "query_string": b""}
    with pytest.raises(Exception):  # noqa: B017 - every lab error type must propagate unchanged
        asyncio.run(WatchdockASGIMiddleware(failing_app)(scope, None, None))


def _capture_then_reraise() -> None:
    try:
        raise ValueError("bad invoice number")
    except ValueError as error:
        watchdock_errors.capture_exception(error)
        raise


def _capture_then_reraise_singleton() -> None:
    try:
        raise SINGLETON_RATE_LIMIT_ERROR
    except RuntimeError as error:
        watchdock_errors.capture_exception(error)
        raise


def _raise_singleton() -> None:
    raise SINGLETON_RATE_LIMIT_ERROR


@pytest.mark.parametrize("raise_through_integration", [_raise_through_django, _raise_through_asgi])
def test_app_capture_then_reraise_reports_once(
    recording_client: RecordingClient, raise_through_integration: Callable[[Callable[[], None]], None]
) -> None:
    raise_through_integration(_capture_then_reraise)

    assert len(recording_client.captured_events) == 1


@pytest.mark.parametrize("raise_through_integration", [_raise_through_django, _raise_through_asgi])
def test_reused_exception_object_reports_on_every_request(
    recording_client: RecordingClient, raise_through_integration: Callable[[Callable[[], None]], None]
) -> None:
    for _ in range(2):
        raise_through_integration(_raise_singleton)
    for _ in range(2):
        raise_through_integration(_capture_then_reraise_singleton)

    assert len(recording_client.captured_events) == 4


def test_bare_capture_then_reraise_reports_once(recording_client: RecordingClient) -> None:
    def capture_current_then_reraise() -> None:
        try:
            raise KeyError("AccountBalance")
        except KeyError:
            watchdock_errors.capture_exception()
            raise

    _raise_through_django(capture_current_then_reraise)

    assert len(recording_client.captured_events) == 1


def test_wrapping_exception_still_reports(recording_client: RecordingClient) -> None:
    def capture_then_wrap() -> None:
        try:
            raise ValueError("gateway refused")
        except ValueError as error:
            watchdock_errors.capture_exception(error)
            raise RuntimeError("reminder not sent") from error

    _raise_through_django(capture_then_wrap)

    exception_types = [event["exception"]["type"] for event in recording_client.captured_events]
    assert exception_types == ["ValueError", "RuntimeError"]


def test_app_capture_dropped_by_before_send_lets_integration_report(
    recording_client: RecordingClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped_error = ValueError("dropped")
    monkeypatch.setattr(watchdock_errors, "_config", SDKConfig(api_key="wdk_test", before_send=drop_every_event))
    watchdock_errors.capture_exception(dropped_error)
    monkeypatch.setattr(watchdock_errors, "_config", SDKConfig(api_key="wdk_test"))

    watchdock_errors.capture_unhandled_exception(dropped_error)

    assert len(recording_client.captured_events) == 1


def test_app_capture_dropped_by_full_queue_lets_integration_report(
    recording_client: RecordingClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued_error = ValueError("queue full")
    monkeypatch.setattr(watchdock_errors, "_client", RecordingClient(is_queue_full=True))
    watchdock_errors.capture_exception(queued_error)
    monkeypatch.setattr(watchdock_errors, "_client", recording_client)

    watchdock_errors.capture_unhandled_exception(queued_error)

    assert len(recording_client.captured_events) == 1


def test_exception_with_custom_attribute_hooks_is_captured(recording_client: RecordingClient) -> None:
    class StrictAttributeError(Exception):
        def __getattr__(self, name: str) -> object:
            raise LookupError(name)

        def __setattr__(self, name: str, value: object) -> None:
            raise LookupError(name)

    _raise_through_django(lambda: _capture_then_reraise_strict(StrictAttributeError("frozen")))

    assert len(recording_client.captured_events) == 1


def _capture_then_reraise_strict(strict_error: Exception) -> None:
    try:
        raise strict_error
    except Exception as error:
        watchdock_errors.capture_exception(error)
        raise

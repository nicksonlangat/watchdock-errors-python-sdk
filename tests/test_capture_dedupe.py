import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from conftest import ENDPOINT, MockIngest

import watchdock_errors
from watchdock_errors.integrations.django import DjangoErrorMiddleware
from watchdock_errors.integrations.fastapi import WatchdockASGIMiddleware

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse
    from starlette.types import Message, Receive, Scope, Send

SINGLETON_RATE_LIMIT_ERROR = RuntimeError("rate limited")

ViewFunction = Callable[[], None]
RunRequest = Callable[[ViewFunction], None]


def drop_every_event(event: dict[str, object]) -> None:
    return None


def _run_django_request(view: ViewFunction) -> None:
    def get_response(request: "HttpRequest") -> "HttpResponse | None":
        try:
            view()
        except Exception as error:
            middleware.process_exception(request, error)
        return None

    middleware = DjangoErrorMiddleware(get_response)
    request = SimpleNamespace(
        method="POST", build_absolute_uri=lambda: "http://testserver/remind", headers={}, GET={}, user=None
    )
    middleware(cast("HttpRequest", request))


def _run_asgi_request(view: ViewFunction) -> None:
    async def endpoint(scope: "Scope", receive: "Receive", send: "Send") -> None:
        view()

    async def receive() -> "Message":
        return {"type": "http.request"}

    async def send(message: "Message") -> None:
        return None

    scope: Scope = {"type": "http", "method": "GET", "path": "/orders", "headers": [], "query_string": b""}
    try:
        asyncio.run(WatchdockASGIMiddleware(endpoint)(scope, receive, send))
    except (ValueError, RuntimeError, KeyError) as error:
        assert error.__traceback__ is not None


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


def _capture_and_handle_singleton() -> None:
    try:
        raise SINGLETON_RATE_LIMIT_ERROR
    except RuntimeError as error:
        watchdock_errors.capture_exception(error)


def _raise_singleton() -> None:
    raise SINGLETON_RATE_LIMIT_ERROR


def _capture_current_then_reraise() -> None:
    try:
        raise KeyError("AccountBalance")
    except KeyError:
        watchdock_errors.capture_exception()
        raise


def _capture_then_wrap() -> None:
    try:
        raise ValueError("gateway refused")
    except ValueError as error:
        watchdock_errors.capture_exception(error)
        raise RuntimeError("reminder not sent") from error


def _flush_posted_exception_types(ingest: MockIngest) -> list[str]:
    watchdock_errors.flush()
    return ingest.posted_exception_types()


@pytest.mark.parametrize("run_request", [_run_django_request, _run_asgi_request])
def test_app_capture_then_reraise_reports_once(initialised_sdk: MockIngest, run_request: RunRequest) -> None:
    run_request(_capture_then_reraise)

    assert _flush_posted_exception_types(initialised_sdk) == ["ValueError"]


@pytest.mark.parametrize("run_request", [_run_django_request, _run_asgi_request])
def test_reused_exception_object_reports_on_every_request(initialised_sdk: MockIngest, run_request: RunRequest) -> None:
    run_request(_raise_singleton)
    run_request(_capture_then_reraise_singleton)
    run_request(_capture_and_handle_singleton)
    run_request(_raise_singleton)

    assert _flush_posted_exception_types(initialised_sdk) == ["RuntimeError"] * 4


def test_capture_outside_a_request_does_not_hide_a_later_request(initialised_sdk: MockIngest) -> None:
    _capture_and_handle_singleton()

    _run_django_request(_raise_singleton)

    assert _flush_posted_exception_types(initialised_sdk) == ["RuntimeError"] * 2


def test_bare_capture_then_reraise_reports_once(initialised_sdk: MockIngest) -> None:
    _run_django_request(_capture_current_then_reraise)

    assert _flush_posted_exception_types(initialised_sdk) == ["KeyError"]


def test_wrapping_exception_still_reports(initialised_sdk: MockIngest) -> None:
    _run_django_request(_capture_then_wrap)

    assert _flush_posted_exception_types(initialised_sdk) == ["ValueError", "RuntimeError"]


def test_app_capture_dropped_by_before_send_lets_integration_report(
    mock_ingest: MockIngest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("watchdock_errors._send_init_ping", lambda config: None)
    watchdock_errors.init(api_key="wdk_test", endpoint=ENDPOINT, before_send=drop_every_event)
    dropped_error = ValueError("dropped by before_send")

    def capture_dropped_then_reraise() -> None:
        watchdock_errors.capture_exception(dropped_error)
        monkeypatch.setattr(watchdock_errors.get_config(), "before_send", None)
        raise dropped_error

    _run_django_request(capture_dropped_then_reraise)

    assert _flush_posted_exception_types(mock_ingest) == ["ValueError"]
    watchdock_errors.close()


def test_app_capture_dropped_by_full_queue_lets_integration_report(initialised_sdk: MockIngest) -> None:
    def capture_while_queue_full_then_reraise() -> None:
        initialised_sdk.fill_queue(lambda: watchdock_errors.capture_message("filler"))
        try:
            raise ValueError("queue full")
        except ValueError as error:
            watchdock_errors.capture_exception(error)
            initialised_sdk.released.set()
            watchdock_errors.flush()
            raise

    _run_django_request(capture_while_queue_full_then_reraise)

    posted_error_types = [
        exception_type
        for exception_type in _flush_posted_exception_types(initialised_sdk)
        if exception_type != "Message"
    ]
    assert posted_error_types == ["ValueError"]

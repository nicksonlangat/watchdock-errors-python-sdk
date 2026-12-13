import json
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import pytest
import responses as rsps_lib
from requests import PreparedRequest

import watchdock_errors
from watchdock_errors.client import EVENT_QUEUE_MAX_SIZE
from watchdock_errors.config import SDKConfig

ENDPOINT = "https://api.watchdock.cc"
INGEST_URL = SDKConfig(api_key="wdk_test", endpoint=ENDPOINT).ingest_url
TRANSPORT_WAIT_TIMEOUT_SECONDS = 5


@dataclass
class MockIngest:
    """Ingest endpoint that records posted events and can hold the transport so the client queue fills."""

    started: threading.Event = field(default_factory=threading.Event)
    released: threading.Event = field(default_factory=threading.Event)
    posted_events: list[dict[str, object]] = field(default_factory=list)

    def respond(self, request: PreparedRequest) -> tuple[int, dict[str, str], str]:
        self.started.set()
        self.released.wait(timeout=TRANSPORT_WAIT_TIMEOUT_SECONDS)
        assert isinstance(request.body, (str, bytes))
        self.posted_events.append(json.loads(request.body))
        return 202, {}, ""

    def fill_queue(self, capture_event: Callable[[], object]) -> None:
        self.released.clear()
        capture_event()
        assert self.started.wait(timeout=TRANSPORT_WAIT_TIMEOUT_SECONDS)
        for _ in range(EVENT_QUEUE_MAX_SIZE):
            capture_event()

    def posted_exception_types(self) -> list[str]:
        exception_types: list[str] = []
        for event in self.posted_events:
            exception = event.get("exception")
            if isinstance(exception, dict):
                exception_types.append(str(exception.get("type")))
        return exception_types


@pytest.fixture()
def mock_ingest() -> Iterator[MockIngest]:
    ingest = MockIngest()
    ingest.released.set()
    with rsps_lib.RequestsMock(assert_all_requests_are_fired=False) as mocked_http:
        mocked_http.add_callback(rsps_lib.POST, INGEST_URL, callback=ingest.respond)
        yield ingest
        ingest.released.set()


@pytest.fixture()
def initialised_sdk(mock_ingest: MockIngest, monkeypatch: pytest.MonkeyPatch) -> Iterator[MockIngest]:
    monkeypatch.setattr("watchdock_errors._send_init_ping", lambda config: None)
    watchdock_errors.init(api_key="wdk_test", endpoint=ENDPOINT)
    yield mock_ingest
    mock_ingest.released.set()
    watchdock_errors.close()

import logging
import os
import signal
import threading
from collections.abc import Callable, Iterator
from types import FrameType

import pytest
import responses as rsps_lib
from requests import PreparedRequest

import watchdock_errors
from watchdock_errors import fork_safety
from watchdock_errors.config import SDKConfig
from watchdock_errors.fork_safety import InFlightRequests, in_flight_requests
from watchdock_errors.integrations import celery as celery_integration

pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is POSIX only")

CHILD_EXIT_TIMEOUT_SECONDS = 10
# Bounds how long an unguarded fork gets to return early; a guarded fork never depends on it.
UNGUARDED_FORK_GRACE_SECONDS = 0.5
EVENT_WAIT_TIMEOUT_SECONDS = 5
ENDPOINT = "https://api.watchdock.cc"
CONFIG = SDKConfig(api_key="wdk_test", endpoint=ENDPOINT)
INIT_PING_URL = f"{ENDPOINT}/api/v1/errors/sdk-init/"
CELERY_HEARTBEAT_URL = f"{ENDPOINT}/api/v1/celery/heartbeat/"

ResponseTuple = tuple[int, dict[str, str], str]


class ChildHungError(AssertionError):
    pass


def _raise_child_hung(signal_number: int, frame: FrameType | None) -> None:
    raise ChildHungError("forked child hung")


def _wait_for_child_exit_code(child_pid: int) -> int:
    previous_handler = signal.signal(signal.SIGALRM, _raise_child_hung)
    signal.alarm(CHILD_EXIT_TIMEOUT_SECONDS)
    try:
        _, wait_status = os.waitpid(child_pid, 0)
    except ChildHungError:
        os.kill(child_pid, signal.SIGKILL)
        os.waitpid(child_pid, 0)
        raise
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_handler)
    return os.waitstatus_to_exitcode(wait_status)


def _fork_and_run_child(child_body: Callable[[], int]) -> int:
    child_pid = os.fork()
    if child_pid == 0:
        exit_code = 1
        try:
            exit_code = child_body()
        finally:
            os._exit(exit_code)
    return child_pid


class HeldRequest:
    """A mocked endpoint that holds each request open until released, recording the order of events."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.order: list[str] = []
        self._order_lock = threading.Lock()

    def record(self, label: str) -> None:
        with self._order_lock:
            self.order.append(label)

    def respond(self, request: PreparedRequest) -> ResponseTuple:
        self.started.set()
        self.release.wait(timeout=EVENT_WAIT_TIMEOUT_SECONDS)
        self.record("request finished")
        return 202, {}, ""


@pytest.fixture()
def held_request() -> HeldRequest:
    return HeldRequest()


@pytest.fixture()
def initialised_sdk(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr("watchdock_errors._send_init_ping", lambda config: None)
    watchdock_errors.init(api_key="wdk_test", endpoint=ENDPOINT)
    yield
    watchdock_errors.close()


def _assert_fork_waits_for(held_request: HeldRequest) -> None:
    assert held_request.started.wait(timeout=EVENT_WAIT_TIMEOUT_SECONDS)
    child_pids: list[int] = []

    def fork_child() -> None:
        child_pids.append(_fork_and_run_child(lambda: 0))
        held_request.record("fork returned")

    forking_thread = threading.Thread(target=fork_child)
    forking_thread.start()
    forking_thread.join(timeout=UNGUARDED_FORK_GRACE_SECONDS)
    held_request.release.set()
    forking_thread.join(timeout=EVENT_WAIT_TIMEOUT_SECONDS)

    assert _wait_for_child_exit_code(child_pids[0]) == 0
    assert held_request.order.index("request finished") < held_request.order.index("fork returned")


@rsps_lib.activate
def test_fork_waits_for_client_event_send(initialised_sdk: None, held_request: HeldRequest) -> None:
    rsps_lib.add_callback(rsps_lib.POST, CONFIG.ingest_url, callback=held_request.respond)

    watchdock_errors.capture_exception(ValueError("in flight during fork"))

    _assert_fork_waits_for(held_request)


def test_fork_waits_for_init_ping(monkeypatch: pytest.MonkeyPatch, held_request: HeldRequest) -> None:
    monkeypatch.setattr("watchdock_errors.INIT_PING_DELAY_SECONDS", 0)
    with rsps_lib.RequestsMock() as requests_mock:
        requests_mock.add_callback(rsps_lib.POST, INIT_PING_URL, callback=held_request.respond)
        watchdock_errors.init(api_key="wdk_test", endpoint=ENDPOINT)
        try:
            _assert_fork_waits_for(held_request)
        finally:
            watchdock_errors.close()


@rsps_lib.activate
def test_fork_waits_for_celery_report(initialised_sdk: None, held_request: HeldRequest) -> None:
    rsps_lib.add_callback(rsps_lib.POST, CELERY_HEARTBEAT_URL, callback=held_request.respond)
    report_thread = threading.Thread(
        target=celery_integration._send_heartbeat, args=(watchdock_errors.get_config(), "billing.sync")
    )
    report_thread.start()

    _assert_fork_waits_for(held_request)
    report_thread.join(timeout=EVENT_WAIT_TIMEOUT_SECONDS)


def test_requests_stay_blocked_until_every_concurrent_fork_resumes() -> None:
    requests_tracker = InFlightRequests()
    requests_tracker.wait_before_fork()
    requests_tracker.wait_before_fork()
    request_entered = threading.Event()

    def start_request() -> None:
        with requests_tracker.track():
            request_entered.set()

    request_thread = threading.Thread(target=start_request)
    request_thread.start()
    requests_tracker.resume_after_fork_in_parent()
    assert not request_entered.wait(timeout=UNGUARDED_FORK_GRACE_SECONDS)

    requests_tracker.resume_after_fork_in_parent()
    assert request_entered.wait(timeout=EVENT_WAIT_TIMEOUT_SECONDS)
    request_thread.join(timeout=EVENT_WAIT_TIMEOUT_SECONDS)


def test_fork_gives_up_waiting_and_warns_after_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(fork_safety, "FORK_WAIT_TIMEOUT_SECONDS", 0.1)
    requests_tracker = InFlightRequests()

    with requests_tracker.track(), caplog.at_level(logging.WARNING, logger="watchdock_errors"):
        requests_tracker.wait_before_fork()
        requests_tracker.resume_after_fork_in_parent()

    assert "forking with 1 SDK request(s) still in flight" in caplog.text


def test_child_can_send_after_fork_timed_out_on_a_stuck_request(
    initialised_sdk: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fork_safety, "FORK_WAIT_TIMEOUT_SECONDS", 0.1)
    request_held = threading.Event()
    release_request = threading.Event()

    def stuck_request() -> None:
        with in_flight_requests.track():
            request_held.set()
            release_request.wait(timeout=EVENT_WAIT_TIMEOUT_SECONDS)

    def child_body() -> int:
        with in_flight_requests.track():
            return 0

    request_thread = threading.Thread(target=stuck_request)
    request_thread.start()
    assert request_held.wait(timeout=EVENT_WAIT_TIMEOUT_SECONDS)
    try:
        assert _wait_for_child_exit_code(_fork_and_run_child(child_body)) == 0
    finally:
        release_request.set()
        request_thread.join(timeout=EVENT_WAIT_TIMEOUT_SECONDS)


@rsps_lib.activate
def test_capture_exception_in_forked_child_is_delivered(initialised_sdk: None) -> None:
    read_fd, write_fd = os.pipe()

    def child_body() -> int:
        os.close(read_fd)
        rsps_lib.add(rsps_lib.POST, CONFIG.ingest_url, status=202)
        watchdock_errors.capture_exception(ValueError("raised in a forked worker"))
        watchdock_errors.flush()
        delivered_child_events = [
            call for call in rsps_lib.calls if b"raised in a forked worker" in (call.request.body or b"")
        ]
        os.write(write_fd, str(len(delivered_child_events)).encode())
        return 0

    child_pid = _fork_and_run_child(child_body)
    os.close(write_fd)
    assert _wait_for_child_exit_code(child_pid) == 0
    with os.fdopen(read_fd) as child_output:
        assert child_output.read() == "1"

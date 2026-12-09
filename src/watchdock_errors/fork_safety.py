"""Keep the SDK's background HTTP calls from deadlocking forked children (Celery prefork, gunicorn).

Forking while another thread is inside ``getaddrinfo`` copies a held glibc resolver lock into the
child, whose first DNS lookup then blocks forever. Every SDK request runs inside
``in_flight_requests.track()``, and a fork waits until none are in flight.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

logger = logging.getLogger("watchdock_errors")

# Long enough for a slow resolver retry to finish; a fork never waits on the SDK for longer.
# requests timeouts don't bound DNS, so a lookup slower than this can still be forked over.
FORK_WAIT_TIMEOUT_SECONDS = 10.0


class InFlightRequests:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._in_flight_count = 0
        # A count, not a flag: two threads can fork at once, and one finishing must not unblock requests.
        self._pending_fork_count = 0

    @contextmanager
    def track(self) -> Iterator[None]:
        with self._condition:
            self._condition.wait_for(lambda: self._pending_fork_count == 0)
            self._in_flight_count += 1
        try:
            yield
        finally:
            with self._condition:
                self._in_flight_count -= 1
                self._condition.notify_all()

    def wait_before_fork(self) -> None:
        with self._condition:
            self._pending_fork_count += 1
            has_drained = self._condition.wait_for(
                lambda: self._in_flight_count == 0, timeout=FORK_WAIT_TIMEOUT_SECONDS
            )
            still_in_flight_count = self._in_flight_count
        if not has_drained:
            logger.warning(
                "watchdock_errors: forking with %d SDK request(s) still in flight after %ss",
                still_in_flight_count,
                FORK_WAIT_TIMEOUT_SECONDS,
            )

    def resume_after_fork_in_parent(self) -> None:
        with self._condition:
            self._pending_fork_count -= 1
            self._condition.notify_all()

    def reset_after_fork_in_child(self) -> None:
        # The child has only the forking thread, so nothing is in flight and the old lock may be held.
        self._condition = threading.Condition()
        self._in_flight_count = 0
        self._pending_fork_count = 0


in_flight_requests = InFlightRequests()

_is_registered = False


def register_fork_hooks(*, restart_in_child: Callable[[], None]) -> None:
    """Install the fork hooks once per process; ``register_at_fork`` can't be undone."""
    global _is_registered
    if _is_registered or not hasattr(os, "register_at_fork"):
        return

    def after_fork_in_child() -> None:
        in_flight_requests.reset_after_fork_in_child()
        restart_in_child()

    os.register_at_fork(
        before=in_flight_requests.wait_before_fork,
        after_in_parent=in_flight_requests.resume_after_fork_in_parent,
        after_in_child=after_fork_in_child,
    )
    _is_registered = True

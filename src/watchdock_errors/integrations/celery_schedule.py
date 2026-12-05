"""Reading the Celery beat schedule: which tasks are periodic, and how often they run."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from celery import Celery


class PeriodicTaskNames:
    """Task names in the beat schedule, read on first use rather than when register() runs.

    Apps often set app.conf.beat_schedule after calling register(); reading it eagerly
    left the set empty, so periodic tasks never sent a heartbeat and showed as never run.
    Read once per process: prefork children start before worker_ready fires in the parent.
    """

    def __init__(self, app: Celery) -> None:
        self._app = app
        self._names: frozenset[str] | None = None

    def __contains__(self, task_name: object) -> bool:
        if self._names is None:
            self._names = frozenset(periodic_schedules_by_task_name(self._app))
        return task_name in self._names


def periodic_schedules_by_task_name(app: Celery) -> dict:
    beat_schedule = app.conf.beat_schedule or {}
    schedules_by_task_name = {}
    for entry in beat_schedule.values():
        task_name = entry.get("task") if isinstance(entry, dict) else getattr(entry, "task", None)
        if task_name:
            schedules_by_task_name[task_name] = serialize_schedule(entry)
    return schedules_by_task_name


def serialize_schedule(entry) -> dict | None:
    schedule = entry.get("schedule") if isinstance(entry, dict) else getattr(entry, "schedule", None)
    if schedule is None:
        return None

    if hasattr(schedule, "_orig_minute"):  # celery.schedules.crontab
        return {
            "type": "crontab",
            "minute": schedule._orig_minute,
            "hour": schedule._orig_hour,
            "day_of_week": schedule._orig_day_of_week,
            "day_of_month": schedule._orig_day_of_month,
            "month_of_year": schedule._orig_month_of_year,
        }

    # timedelta.seconds is only the seconds component (a 1-day timedelta has 0), so use the total.
    if isinstance(schedule, timedelta):
        seconds = schedule.total_seconds()
    else:
        seconds = getattr(schedule, "seconds", schedule)  # celery.schedules.schedule or plain number
    try:
        return {"type": "interval", "every_seconds": float(seconds)}
    except (TypeError, ValueError):
        return {"type": "unknown"}

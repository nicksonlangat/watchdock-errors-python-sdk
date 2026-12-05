from datetime import timedelta
from types import SimpleNamespace

from watchdock_errors.integrations.celery_schedule import PeriodicTaskNames, serialize_schedule


def _app_with_beat_schedule(beat_schedule: dict | None) -> SimpleNamespace:
    return SimpleNamespace(conf=SimpleNamespace(beat_schedule=beat_schedule))


def test_number_is_an_interval():
    assert serialize_schedule({"schedule": 300}) == {"type": "interval", "every_seconds": 300.0}


def test_timedelta_uses_total_seconds():
    assert serialize_schedule({"schedule": timedelta(minutes=5)})["every_seconds"] == 300.0
    assert serialize_schedule({"schedule": timedelta(days=1)})["every_seconds"] == 86400.0
    assert serialize_schedule({"schedule": timedelta(days=1, hours=2)})["every_seconds"] == 93600.0


def test_celery_schedule_object_uses_its_seconds():
    assert serialize_schedule({"schedule": SimpleNamespace(seconds=86400.0)})["every_seconds"] == 86400.0


def test_crontab_is_not_an_interval():
    cron = SimpleNamespace(
        _orig_minute="0", _orig_hour="3", _orig_day_of_week="*", _orig_day_of_month="*", _orig_month_of_year="*"
    )
    assert serialize_schedule({"schedule": cron})["type"] == "crontab"


def test_missing_schedule():
    assert serialize_schedule({}) is None


def test_beat_schedule_set_after_register_still_gets_heartbeats():
    # Shukran's celery.py calls register(app) and only then assigns app.conf.beat_schedule.
    app = _app_with_beat_schedule(None)
    periodic_task_names = PeriodicTaskNames(app)

    app.conf.beat_schedule = {"hourly-balance": {"task": "mpesa.tasks.update_balance", "schedule": 3600}}

    assert "mpesa.tasks.update_balance" in periodic_task_names
    assert "mpesa.tasks.not_scheduled" not in periodic_task_names


def test_beat_schedule_is_read_once_per_process():
    app = _app_with_beat_schedule({"tick": {"task": "lab.tick", "schedule": 30}})
    periodic_task_names = PeriodicTaskNames(app)
    assert "lab.tick" in periodic_task_names

    app.conf.beat_schedule = {}

    assert "lab.tick" in periodic_task_names

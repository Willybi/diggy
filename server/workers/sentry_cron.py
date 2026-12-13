"""Sentry Cron check-ins for the scheduled Celery tasks (E3 L3).

A scheduled task that stops running (dead worker, beat not firing, task killed
before it logs anything) leaves no crawl_logs row to look at: only an external
"expected a check-in, got none" catches it. Each monitored task is wrapped in
``sentry_sdk.crons.monitor``, whose ``monitor_config`` upserts the monitor on
Sentry's side (schedule + margins), so no manual Sentry setup is needed.

The schedules below MUST match the beat entries of ``workers/celery_app.py``
(a source-level test compares them). They are spelled out here rather than read
from the beat schedule at runtime so the Sentry config stays readable and
importable without a configured Celery app (the test harness mocks it).

No-op when SENTRY_DSN is unset — same guard as ``snapshot_backlogs`` (which keeps
its own pre-existing check-in, deliberately not routed through this helper).
"""

import contextlib
import functools
import math
import os

# Timezone of the Celery beat (celery_app.conf.timezone): the crontabs below are
# Paris wall-clock hours, so Sentry must evaluate them in the same zone.
CRON_TIMEZONE = "Europe/Paris"

# Minutes a check-in may arrive late before Sentry flags a "missed" run. The
# beat fires on time, but the task can queue behind a long run on its worker.
DEFAULT_CHECKIN_MARGIN = 10

# task name → crontab "minute hour day-of-month month day-of-week", copied from
# the matching beat entry of workers/celery_app.py.
CRON_SCHEDULES = {
    "workers.tasks.enrich_catalog_beatport": "0 * * * *",
    "workers.tasks.enrich_catalog": "0 5 * * *",
    "workers.tasks.analyze_bpm_previews": "0 0-4 * * *",
    "workers.tasks.backfill_trackid_sets": "0 2 * * *",
    "workers.tasks.crawl_youtube_channels": "30 1 * * *",
    "workers.tasks.fetch_youtube_tracklists": "30 2 * * *",
    "workers.tasks.match_community_tracklists": "40 5 * * *",
    "workers.tasks.check_followed_artists": "45 4 * * *",
    "workers.tasks.refresh_beatport_token": "40 */6 * * *",
    "workers.tasks.discover_playlists": "0 9 * * 6",
    "workers.tasks.ingest_beatport_charts": "20 1 * * *",
    "workers.tasks.classify_new_genres": "15 6 * * *",
    "workers.tasks.recompute_genre_families": "50 6 * * *",
}


def monitor_slug(task_name: str) -> str:
    """``workers.tasks.enrich_catalog_beatport`` → ``enrich-catalog-beatport``."""
    return task_name.rsplit(".", 1)[-1].replace("_", "-")


def build_monitor_config(
    schedule: str, time_limit: int, checkin_margin: int = DEFAULT_CHECKIN_MARGIN
) -> dict:
    """Sentry ``monitor_config`` for a crontab ``schedule``.

    ``max_runtime`` (minutes) is derived from the task's hard ``time_limit``
    (seconds), rounded up plus one minute: Celery kills the task at that limit,
    so a check-in still "in progress" past it is a run that died without
    reporting.
    """
    return {
        "schedule": {"type": "crontab", "value": schedule},
        "checkin_margin": checkin_margin,
        "max_runtime": math.ceil(time_limit / 60) + 1,
        "timezone": CRON_TIMEZONE,
        "failure_issue_threshold": 1,
        "recovery_threshold": 1,
    }


def cron_monitor(
    task_name: str, *, time_limit: int, checkin_margin: int = DEFAULT_CHECKIN_MARGIN
):
    """Context manager sending the Sentry Cron check-ins of one task run.

    A ``nullcontext`` when SENTRY_DSN is unset or the task has no registered
    schedule. Read at call time (not import time) so a test or an .env change
    needs no module reload.
    """
    schedule = CRON_SCHEDULES.get(task_name)
    if not os.environ.get("SENTRY_DSN") or schedule is None:
        return contextlib.nullcontext()
    from sentry_sdk.crons import monitor

    return monitor(
        monitor_slug=monitor_slug(task_name),
        monitor_config=build_monitor_config(schedule, time_limit, checkin_margin),
    )


def cron_monitored(
    task_name: str, *, time_limit: int, checkin_margin: int = DEFAULT_CHECKIN_MARGIN
):
    """Decorator form of :func:`cron_monitor`, placed UNDER ``@celery_app.task``.

    It wraps the whole task body, lock check included: a run that skips because
    another instance holds the lock still checks in OK (the slot was served).
    ``functools.wraps`` keeps the signature Celery inspects (``bind=True``).
    """

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with cron_monitor(
                task_name, time_limit=time_limit, checkin_margin=checkin_margin
            ):
                return fn(*args, **kwargs)

        return wrapper

    return decorator

"""Graceful stop of the long enrich drains when their worker shuts down.

A deploy (``docker compose up -d``) or an autoheal restart sends SIGTERM to the
Celery master (PID 1 of the container). Celery then does a WARM shutdown: it
stops consuming and waits for the running tasks to finish, until Docker's
``stop_grace_period`` runs out and SIGKILLs everything. An hourly drain runs up
to ~50 min, so it used to be SIGKILLed mid-run: the batch in flight was lost and
its Redis lock stayed orphaned until its TTL, so the NEXT hourly run skipped
(measured 2026-12-05/06: the 15:00 and 01:00 Beatport runs killed by deploys,
16:00 and 02:00 skipped).

The pool children are not signalled by the warm shutdown, so the master leaves
a short-lived Redis flag keyed by its node name (``worker_shutting_down``
handler in ``celery_app``). The drains read it before each batch — like the AV9
deadline — and stop cleanly: committed work kept, entries never reached left
untouched (E1), lock released by the task's ``finally``. ``stop_grace_period``
on the container only has to cover ONE batch.

Every Redis failure is fail-open: no flag read = the drain carries on exactly
as before.
"""

import logging
import os

logger = logging.getLogger(__name__)

SHUTDOWN_KEY_PREFIX = "worker:shutdown:"

# Outlives the longest grace period by far; a recreated container gets a new
# node name, so a leftover flag never stops a fresh worker.
SHUTDOWN_FLAG_TTL = int(os.environ.get("WORKER_SHUTDOWN_FLAG_TTL", "1800"))


def shutdown_key(hostname: str) -> str:
    return f"{SHUTDOWN_KEY_PREFIX}{hostname}"


def mark_shutting_down(redis_client, hostname) -> bool:
    """Raise the shutdown flag of ``hostname``. Returns True when written."""
    if not isinstance(hostname, str) or not hostname:
        return False
    try:
        redis_client.set(shutdown_key(hostname), "1", ex=SHUTDOWN_FLAG_TTL)
        return True
    except Exception:
        logger.warning("could not raise the shutdown flag of %s", hostname)
        return False


def make_shutdown_check(hostname, redis_url: str | None = None):
    """Return a no-arg callable telling whether ``hostname`` is shutting down.

    ``hostname`` is the task's ``request.hostname`` (the Celery node name, the
    same value the master passes to ``worker_shutting_down``). Without a usable
    node name or Redis client the check always answers False.
    """
    if not isinstance(hostname, str) or not hostname:
        return lambda: False
    try:
        import redis as redis_lib

        if redis_url is None:
            from workers.celery_app import REDIS_URL

            redis_url = REDIS_URL
        client = redis_lib.from_url(redis_url, socket_timeout=2)
    except Exception:
        logger.warning("shutdown check disabled: no Redis client")
        return lambda: False
    key = shutdown_key(hostname)

    def _requested() -> bool:
        try:
            return bool(client.exists(key))
        except Exception:
            return False

    return _requested

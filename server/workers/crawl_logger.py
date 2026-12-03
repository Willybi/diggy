"""CrawlLogger — context manager that records crawl runs to the crawl_logs table.

Usage:
    with CrawlLogger(session, task_type="crawl_playlist", target_id=123,
                      target_label="My Playlist", source="deezer") as log:
        # ... pipeline logic ...
        log.set_stats({"inserted": 12, "enriched": 8})
    # The "running" row is committed at __enter__ so a killed worker's run
    # stays visible in admin; __exit__ UPDATEs it with duration_ms + status.
    # On success: status="success"; on exception: status="error",
    # error_message="<ExcType>: <str(e)>" (type-prefixed so it is never blank).
    # A run that finished WITHOUT raising but did no real work (mostly errors,
    # or a drain aborted by a run-wide stop) calls log.mark_degraded(reason):
    # status="degraded", error_message=reason, plus a Sentry warning (E3 L3).
"""

import logging
import os
import sys
import time
from datetime import datetime, timezone

from sqlalchemy.orm import Session

sys.path.insert(0, "/app")
from models import CrawlLog

logger = logging.getLogger(__name__)

# E3 L3 — "dead in silence" threshold. The Beatport drain ran 26 days at 550
# errors out of 550 per run while staying status=success with no alert. A run
# whose error share reaches DRAIN_DEGRADED_ERROR_RATIO over at least
# DRAIN_DEGRADED_MIN_TOTAL entries is recorded as "degraded" instead. The floor
# keeps a tiny run (3 entries, 3 errors) from paging anyone. Read at call time
# so an .env change only needs a worker recreate.
DEFAULT_DEGRADED_ERROR_RATIO = 0.9
DEFAULT_DEGRADED_MIN_TOTAL = 50


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def silent_failure_reason(
    stats: dict,
    *,
    total: int,
    errors: int,
    ratio: float | None = None,
    min_total: int | None = None,
) -> str | None:
    """Readable reason when a run "succeeded" while mostly failing, else None.

    Pure: ``total``/``errors`` are passed explicitly because each drain names
    its counters differently; ``stats`` only enriches the message with the
    useful-work counter when the run reports one. ``ratio``/``min_total``
    default to the env thresholds (DRAIN_DEGRADED_ERROR_RATIO /
    DRAIN_DEGRADED_MIN_TOTAL).
    """
    if ratio is None:
        ratio = _env_float("DRAIN_DEGRADED_ERROR_RATIO", DEFAULT_DEGRADED_ERROR_RATIO)
    if min_total is None:
        min_total = _env_int("DRAIN_DEGRADED_MIN_TOTAL", DEFAULT_DEGRADED_MIN_TOTAL)
    if total <= 0 or total < min_total:
        return None
    share = errors / total
    if share < ratio:
        return None
    reason = f"{errors}/{total} entries in error ({share:.0%} >= {ratio:.0%})"
    enriched = (stats or {}).get("enriched")
    if isinstance(enriched, int) and not isinstance(enriched, bool):
        reason += f", {enriched} enriched"
    return reason


class CrawlLogger:
    def __init__(
        self,
        session: Session,
        task_type: str,
        target_id: int | None = None,
        target_label: str | None = None,
        source: str | None = None,
        celery_task_id: str | None = None,
    ):
        self._session = session
        self._log = CrawlLog(
            task_type=task_type,
            target_id=target_id,
            target_label=target_label,
            source=source,
            status="running",
            started_at=datetime.now(timezone.utc),
            celery_task_id=celery_task_id,
        )
        self._start_mono = 0.0
        # Cache the identifying labels as plain strings so __exit__ can log them
        # even when a failed task left the ORM row's attributes expired on an
        # aborted transaction — reading self._log.task_type there would trigger an
        # autoflush on the dead tx and mask the real error (DIGGY-APP-1P/-4).
        self._task_type = task_type
        self._target_label = target_label
        self._degraded_reason: str | None = None

    def mark_degraded(self, reason: str):
        """Record the run as "degraded" at exit (only if it does not raise).

        For a run that completed without an exception but did no real work —
        the case a plain "success" hides (E3: 26 days of 0 enriched unnoticed).
        An exception still wins: the run is then recorded as "error".
        """
        self._degraded_reason = reason or "degraded"

    def set_stats(self, stats: dict):
        self._log.stats = stats

    def update_stats(self, **kwargs):
        if self._log.stats is None:
            self._log.stats = {}
        self._log.stats.update(kwargs)

    def __enter__(self):
        # Commit the "running" row up front (short transaction) so a worker
        # killed mid-run (SIGKILL on deploy, OOM) before __exit__ still leaves
        # a durable, visible row in crawl_logs. A plain flush() would stay in an
        # open transaction and be rolled back when the dead connection is reaped,
        # making the killed run invisible in admin. The row stays attached to the
        # session so __exit__ can UPDATE it in place.
        self._session.add(self._log)
        self._session.commit()
        self._start_mono = time.monotonic()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        elapsed_ms = int((time.monotonic() - self._start_mono) * 1000)

        if exc_type is not None:
            # The task body may have left the session in an aborted transaction
            # (e.g. the radar_trends FK race, DIGGY-APP-1P/-4: a concurrent catalog
            # delete makes the bulk INSERT raise an IntegrityError). Roll back
            # FIRST so the final UPDATE below runs on a clean transaction and
            # nothing here triggers an autoflush on the dead tx — that masked the
            # real error as a confusing autoflush InternalError and moved the task
            # to the DLQ.
            try:
                self._session.rollback()
            except Exception:
                logger.warning(
                    "CrawlLogger: rollback failed in __exit__", exc_info=True
                )
            self._log.status = "error"
            # Prefix with the exception type name: some exceptions carry an empty
            # str() (e.g. a re-raised httpx.ReadTimeout, a bare TimeoutError()),
            # which left error_message blank in prod ("failed after 261027ms: ")
            # and made the root cause undiagnosable. Keeping the type guarantees a
            # non-empty, informative message. Still truncated to 2000 chars.
            self._log.error_message = f"{exc_type.__name__}: {exc_val}"[:2000]
            logger.error(
                "CrawlLog[%s] %s failed after %dms: %s: %s",
                # Cached plain strings — never lazy-load the (possibly expired)
                # ORM attributes on an aborted tx (the DIGGY-APP-1P cascade).
                self._task_type,
                self._target_label,
                elapsed_ms,
                exc_type.__name__,
                exc_val,
                # Full traceback so Sentry's logging integration captures the
                # frames — exc_val alone is worthless when its str() is empty.
                exc_info=(exc_type, exc_val, exc_tb),
            )
        elif self._degraded_reason is not None:
            self._log.status = "degraded"
            self._log.error_message = self._degraded_reason[:2000]
            logger.warning(
                "CrawlLog[%s] %s degraded after %dms: %s",
                self._task_type,
                self._target_label,
                elapsed_ms,
                self._degraded_reason,
            )
            self._report_degraded()
        else:
            self._log.status = "success"

        self._log.finished_at = datetime.now(timezone.utc)
        self._log.duration_ms = elapsed_ms

        # UPDATE of the row already persisted at __enter__ (running → final).
        try:
            self._session.commit()
        except Exception:
            logger.warning(
                "CrawlLogger: could not persist final crawl_logs row",
                exc_info=True,
            )
            self._session.rollback()

        return False  # don't suppress exceptions

    def _report_degraded(self):
        """Sentry warning for a degraded run. Best-effort: an uninitialised SDK
        (no SENTRY_DSN) is a no-op, and a missing/failing SDK never costs the
        crawl_logs row. The fingerprint groups every degraded run of one task in
        ONE issue instead of one per distinct message."""
        try:
            import sentry_sdk

            sentry_sdk.capture_message(
                f"[{self._task_type}] degraded: {self._degraded_reason}",
                level="warning",
                fingerprint=["crawl-degraded", self._task_type],
            )
        except Exception:
            logger.debug("CrawlLogger: Sentry capture failed", exc_info=True)

    @property
    def log_id(self) -> int | None:
        return self._log.id

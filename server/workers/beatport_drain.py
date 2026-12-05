"""Beatport hourly drain sizing — single source of truth (stdlib only).

Shared by the beat schedule (``celery_app``) and the monitoring flux alert
(``tasks/monitoring``) so the alert compares the flux backlog to the drain's
REAL daily capacity. Kept out of ``tasks/catalog`` on purpose: ``celery_app``
cannot import a tasks module (circular import), and the test harness mocks
``workers.celery_app`` wholesale.
"""

# Per-run cap of the hourly drain (enrich_catalog_beatport kwargs). Calibrated to
# finish under the 3000s soft limit (see the beat comment in celery_app.py).
# E3 (2026-12-05): 550 → 700. On the API v4 a run of 550 took 20-33 min
# (avg 26), so 700 lands at ~34 min avg / ~42 min worst, still under the
# internal deadline (soft 3000s - BEATPORT_DEADLINE_MARGIN 360s = 44 min).
BEATPORT_DRAIN_BATCH_SIZE = 700

# Runs per day of the hourly drain — crontab(minute=0, hour="*") = 24.
BEATPORT_DRAIN_RUNS_PER_DAY = 24


def beatport_daily_capacity(budget: int) -> int:
    """Real daily Beatport enrichment capacity.

    The per-source budget (ENRICH_NIGHTLY_BUDGET_BEATPORT) is a PER-RUN
    ``min()`` bound with no cross-run accounting, so the daily ceiling is
    runs/day × min(batch_size, budget) — NOT the budget itself.
    """
    return BEATPORT_DRAIN_RUNS_PER_DAY * min(BEATPORT_DRAIN_BATCH_SIZE, max(budget, 0))

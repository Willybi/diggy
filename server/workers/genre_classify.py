"""Signals → decision → write of the model genre (C16 L6) — SHARED, sync session.

WHY — the ~441k visible tracks without a Beatport genre are classified by the C16
statistical model (invariant #5: no LLM). Two callers run the SAME chain:

* the OPS catch-up ``server/api/scripts/classify_genres.py`` (stock), which INJECTS
  the audio neighbours computed EXACTLY on the operator's PC
  (``worker/genre_backfill/knn_backfill.py``) through ``knn_by_id`` — the VPS never
  runs the ~73 h of pgvector KNN;
* the nightly task of the next lot (new tracks), which asks ``collect_signals`` for
  the pgvector neighbours (``with_knn=True``) on a bounded budget.

This module is that chain: ``collect_signals`` (L5a) → ``decide`` (L5b) →
``apply_genre(source="model")`` (L2). It never recodes the authority rule: a track
whose genre comes from ``beatport`` or ``admin`` (or is forced) is skipped through
``can_write`` — the model only ever writes an empty block or its own previous
opinion.

What is written per decision:

* electronic   → ``genre_id`` (fine genre, or None when only the family is sure),
                 ``genre_family``, ``genre_confidence``; ``sub_genre_id`` None;
* other        → ``genre_family='other'``, ``genre_id`` None, ``genre_detail`` (first
                 non-electronic Deezer album genre, may be None), confidence;
* unclassified → if the track carries a ``model`` genre from a previous pass, the
                 block is CLEARED (the latest opinion of the model wins: it is no
                 longer sure); otherwise nothing. Clearing goes through
                 ``genre_authority.clear_genre(source="model")`` (the single erase
                 gate: only a non-forced ``model`` block is ever cleared).

Pass marker (C16 L7): every track that goes through ``decide`` gets
``genre_model_at = now`` when the column is NULL — or always with ``restamp=True``
(the nightly task, whose retry list is ordered by that date). The OPS catch-up keeps
``restamp=False`` so that a second pass writes nothing. ``genre_model_at`` is NOT part
of the genre block (an evaluation date, whatever the outcome).

``genre_confidence`` is rounded to ``CONFIDENCE_DIGITS`` decimals so that a tiny
numeric drift between two passes does not rewrite the row (an unchanged value is
never UPDATEd — autovacuum churn on ``catalog``, AV10).

Never commits (the caller owns the transaction). Masked tracks
(``hidden_reason IS NOT NULL``) are skipped.
"""

from collections import Counter

from workers.genre_authority import GENRE_FIELDS, apply_genre, can_write, clear_genre
from workers.genre_classifier import (
    KIND_ELECTRONIC,
    KIND_OTHER,
    KIND_UNCLASSIFIED,
    decide,
)
from workers.genre_families import OTHER
from workers.genre_signals import collect_signals

SOURCE = "model"
CONFIDENCE_DIGITS = 4

_COUNTER_KEYS = (
    "seen",
    "skipped_missing",
    "skipped_hidden",
    "skipped_authority",
    "electronic",
    "electronic_fine",
    "electronic_family_only",
    "other",
    "other_with_detail",
    "unclassified",
    "written",
    "cleared",
    "unchanged",
    "deferred",
    "knn_missing_embedded",
    "stamped",
    "rows_updated",
)


def new_stats():
    """Empty stats dict (counters + per-family Counter + last processed id)."""
    stats = {k: 0 for k in _COUNTER_KEYS}
    stats["electronic_by_family"] = Counter()
    stats["last_id"] = None
    return stats


def merge_stats(total, part):
    """Add ``part`` into ``total`` (in place) and return ``total``."""
    for k in _COUNTER_KEYS:
        total[k] += part[k]
    total["electronic_by_family"].update(part["electronic_by_family"])
    if part["last_id"] is not None:
        total["last_id"] = max(total["last_id"] or part["last_id"], part["last_id"])
    return total


def _load_entries(session, ids):
    from models import CatalogEntry
    from sqlalchemy import select
    from sqlalchemy.orm import load_only

    rows = session.execute(
        select(CatalogEntry)
        .options(
            load_only(
                CatalogEntry.id,
                CatalogEntry.hidden_reason,
                CatalogEntry.genre_model_at,
                *(getattr(CatalogEntry, f) for f in GENRE_FIELDS),
            )
        )
        .where(CatalogEntry.id.in_(list(ids)))
    ).scalars()
    return {row.id: row for row in rows}


def _round(confidence):
    return None if confidence is None else round(float(confidence), CONFIDENCE_DIGITS)


def _write(entry, decision, now):
    """Apply one decision on ``entry`` → 'written' | 'cleared' | 'unchanged'."""
    if decision.kind == KIND_UNCLASSIFIED:
        return "cleared" if clear_genre(entry, source=SOURCE, now=now) else "unchanged"
    if decision.kind == KIND_OTHER:
        values = {
            "genre_id": None,
            "family": OTHER,
            "detail": decision.detail,
        }
    else:
        values = {
            "genre_id": decision.genre_id,
            "family": decision.family,
            "detail": None,
        }
    changed = apply_genre(
        entry,
        source=SOURCE,
        sub_genre_id=None,
        confidence=_round(decision.confidence),
        now=now,
        **values,
    )
    return "written" if changed else "unchanged"


def classify_tracks(
    session,
    catalog_ids,
    model,
    *,
    knn_by_id=None,
    with_knn=False,
    now=None,
    max_writes=None,
    restamp=False,
):
    """Classify ``catalog_ids`` with ``model`` and write the model genre.

    ``knn_by_id`` (``{catalog_id: [genre_id, …]}``), when given, REPLACES the ``knn``
    field of every record (a track absent from the dict gets ``None``, exactly like a
    track without embedding) and the pgvector KNN is not run. Otherwise ``with_knn``
    is passed to ``collect_signals``.

    ``max_writes`` (optional) caps ``rows_updated`` for this call = the number of
    catalog rows MODIFIED (at least one column changed: genre written, genre cleared,
    or only ``genre_model_at`` stamped), each row counted once. Tracks are processed
    by ascending id and, once the cap is hit, the remaining ones are left untouched
    and counted ``deferred`` (``stats['last_id']`` = last id processed). It bounds
    the UPDATE wave on ``catalog`` (autovacuum churn, AV10).

    ``restamp``: every track that went through ``decide`` gets
    ``genre_model_at = now`` when it is NULL (counted ``stamped``), or always when
    ``restamp`` is True. Skipped / deferred tracks are not evaluated → not stamped.
    ``written`` / ``cleared`` / ``unchanged`` / ``stamped`` keep their own meaning;
    ``rows_updated`` counts a track once whatever changed on it.

    Returns ``(stats, decisions)`` — ``decisions`` = ``{catalog_id: GenreDecision}``
    for every track that went through ``decide``. Never commits nor flushes
    explicitly.
    """
    from datetime import datetime, timezone

    now = now or datetime.now(timezone.utc)
    stats = new_stats()
    decisions = {}
    ids = sorted({int(i) for i in catalog_ids})
    if not ids:
        return stats, decisions

    entries = _load_entries(session, ids)
    eligible = []
    for cid in ids:
        stats["seen"] += 1
        entry = entries.get(cid)
        if entry is None:
            stats["skipped_missing"] += 1
        elif entry.hidden_reason is not None:
            stats["skipped_hidden"] += 1
        elif not can_write(entry.genre_source, bool(entry.genre_forced), SOURCE):
            stats["skipped_authority"] += 1
        else:
            eligible.append(cid)
    if not eligible:
        stats["last_id"] = ids[-1]
        return stats, decisions

    records = collect_signals(
        session, eligible, with_knn=with_knn and knn_by_id is None
    )

    budget = None if max_writes is None else max(int(max_writes), 0)
    last_id = None
    for pos, cid in enumerate(eligible):
        if budget is not None and stats["rows_updated"] >= budget:
            stats["deferred"] += len(eligible) - pos
            break
        last_id = cid
        record = records.get(cid)
        if record is None:  # vanished between the two reads
            stats["skipped_missing"] += 1
            continue
        if knn_by_id is not None:
            record = dict(record, knn=knn_by_id.get(cid))
            if record["knn"] is None and (record.get("raw") or {}).get("has_embedding"):
                stats["knn_missing_embedded"] += 1

        decision = decide(record, model)
        decisions[cid] = decision
        if decision.kind == KIND_ELECTRONIC:
            stats["electronic"] += 1
            stats["electronic_by_family"][decision.family] += 1
            stats["electronic_fine" if decision.genre_id is not None
                  else "electronic_family_only"] += 1
        elif decision.kind == KIND_OTHER:
            stats["other"] += 1
            if decision.detail:
                stats["other_with_detail"] += 1
        else:
            stats["unclassified"] += 1

        entry = entries[cid]
        outcome = _write(entry, decision, now)
        stats[outcome] += 1
        row_changed = outcome != "unchanged"
        if restamp or entry.genre_model_at is None:
            if entry.genre_model_at != now:
                row_changed = True
            entry.genre_model_at = now
            stats["stamped"] += 1
        if row_changed:
            stats["rows_updated"] += 1

    if stats["deferred"]:
        stats["last_id"] = last_id
    else:
        stats["last_id"] = ids[-1]
    return stats, decisions


# ── nightly work list + batch runner (C16 L7, classify_new_genres) ────────────

DEFAULT_RETRY_DAYS = 30


def select_classify_worklist(session, *, budget, retry_days=DEFAULT_RETRY_DAYS, now=None):
    """Ids the nightly task evaluates → ``(fresh_ids, retry_ids)``.

    Population = rows the model may write: visible (``hidden_reason IS NULL``) with
    an empty or ``model`` genre — never a ``beatport`` / ``admin`` / forced block
    (``classify_tracks`` re-checks it through the authority rule anyway).

    1. ``fresh``: never evaluated (``genre_model_at IS NULL``), newest first (id desc);
    2. ``retry``: with the budget left, the UNCLASSIFIED rows (empty genre) evaluated
       more than ``retry_days`` ago, oldest evaluation first — a model genre is never
       retried (its next re-evaluation is a model change, i.e. the OPS catch-up).

    Both queries are served by the partial index ``ix_catalog_genre_model_queue``.
    """
    from datetime import datetime, timedelta, timezone

    from models import CatalogEntry
    from sqlalchemy import or_, select

    now = now or datetime.now(timezone.utc)
    budget = max(int(budget), 0)
    if budget == 0:
        return [], []
    fresh = list(
        session.execute(
            select(CatalogEntry.id)
            .where(
                CatalogEntry.hidden_reason.is_(None),
                or_(
                    CatalogEntry.genre_source.is_(None),
                    CatalogEntry.genre_source == SOURCE,
                ),
                CatalogEntry.genre_model_at.is_(None),
            )
            .order_by(CatalogEntry.id.desc())
            .limit(budget)
        ).scalars()
    )
    left = budget - len(fresh)
    retry = []
    if left > 0:
        cutoff = now - timedelta(days=retry_days)
        retry = list(
            session.execute(
                select(CatalogEntry.id)
                .where(
                    CatalogEntry.hidden_reason.is_(None),
                    CatalogEntry.genre_source.is_(None),
                    CatalogEntry.genre_model_at.isnot(None),
                    CatalogEntry.genre_model_at < cutoff,
                )
                .order_by(CatalogEntry.genre_model_at, CatalogEntry.id)
                .limit(left)
            ).scalars()
        )
    return fresh, retry


def new_run_stats():
    """``new_stats()`` + the per-run counters of the nightly task."""
    stats = new_stats()
    stats.update(
        total=0,
        fresh=0,
        retry=0,
        evaluated=0,
        evaluated_fresh=0,
        evaluated_retry=0,
        batches=0,
        batches_failed=0,
        errors=0,
        deadline_hit=False,
        shutdown_hit=False,
    )
    return stats


def run_classify_batches(
    session,
    model,
    fresh_ids,
    retry_ids,
    *,
    batch_size,
    now=None,
    should_stop=None,
    with_knn=True,
    reraise=(),
    stats=None,
):
    """Classify ``fresh_ids`` then ``retry_ids`` by batches, ONE COMMIT PER BATCH.

    ``should_stop`` (optional callable) is checked at the head of every batch and
    returns ``None`` to go on, or ``"deadline"`` / ``"shutdown"`` to stop cleanly
    (``stats['<reason>_hit'] = True``; nothing is touched on the rows not reached).

    A batch that raises (``classify_tracks`` or its commit) is ROLLED BACK and
    counted (``batches_failed``, ``errors += len(batch)``) — the run goes on with the
    next batch; its rows stay unstamped, so they come back next night. Exceptions in
    ``reraise`` (the task passes Celery's ``SoftTimeLimitExceeded``, which IS an
    ``Exception``) are rolled back then propagated. ``stats`` (optional, mutated in
    place) lets the caller keep the partial counters on such an exception.
    """
    import logging
    from datetime import datetime, timezone

    log = logging.getLogger(__name__)
    now = now or datetime.now(timezone.utc)
    stats = stats if stats is not None else new_run_stats()
    fresh_set = set(fresh_ids)
    ids = list(fresh_ids) + list(retry_ids)
    stats["total"] = len(ids)
    stats["fresh"] = len(fresh_ids)
    stats["retry"] = len(retry_ids)
    size = max(int(batch_size), 1)

    for start in range(0, len(ids), size):
        reason = should_stop() if should_stop is not None else None
        if reason:
            stats[f"{reason}_hit"] = True
            log.warning(
                "classify genres: %s reached, stopping before batch %d (%d/%d done)",
                reason, stats["batches"] + 1, start, len(ids),
            )
            break
        batch = ids[start : start + size]
        stats["batches"] += 1
        try:
            part, decisions = classify_tracks(
                session, batch, model, with_knn=with_knn, now=now, restamp=True
            )
            session.commit()
        except reraise:
            session.rollback()
            raise
        except Exception:
            session.rollback()
            stats["batches_failed"] += 1
            stats["errors"] += len(batch)
            log.exception(
                "classify genres: batch of %d (ids %d..%d) rolled back, its rows stay "
                "unstamped for the next run", len(batch), batch[0], batch[-1],
            )
        else:
            merge_stats(stats, part)
            stats["evaluated"] += len(decisions)
            n_fresh = sum(1 for cid in decisions if cid in fresh_set)
            stats["evaluated_fresh"] += n_fresh
            stats["evaluated_retry"] += len(decisions) - n_fresh
        finally:
            session.expunge_all()
    return stats


def run_stats_for_log(stats):
    """JSON-safe copy of the run stats (Counter → plain dict)."""
    out = dict(stats)
    out["electronic_by_family"] = dict(stats.get("electronic_by_family") or {})
    return out

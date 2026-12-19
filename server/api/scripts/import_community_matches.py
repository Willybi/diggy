#!/usr/bin/env python
"""OPS import: write the community-tracklist links found by the LOCAL tool (C14.c L5b).

CONTEXT — the nightly ``match_community_tracklists`` (VPS, ~500 lines/night) links
the TEXT-ONLY lines of the YouTube community tracklists. The initial STOCK (~35k
lines) is too heavy for the VPS (mass Deezer search is forbidden there — AV10 — and
the Beatport quota is the account's, shared with the drain). So the LOCAL tool
``worker/yt_tracklist_backfill/backfill.py lines`` extracts the eligible lines,
searches them from the operator's residential IP and emits an NDJSON of results
WITH the platform payloads. This script WRITES those results on the VPS with ZERO
search call, through the L5a write module ``workers.yt_tracklist_link`` AS IS
(``catalog_entry_from_deezer`` → ``_crawl_track``, ``catalog_entry_from_beatport``
→ ``bulk_get_or_create_catalog`` + ``enrich_from_beatport``, ``apply_line_link``,
``refresh_set_completion``) — the catch-up and the fil-de-l'eau share one write
path and cannot drift.

NDJSON CONTRACT (one JSON object per line, stdin by default or --file):

    {"set_track_id": int, "set_id": int, "raw_artist": str|null, "raw_title": str|null,
     "status": "deezer"|"beatport"|"none"|"skipped"|"error",
     "orientation": ..., "deezer_track": dict|null, "beatport_track": dict|null,
     "version_rejected": int}

  * ``deezer``   → ``deezer_track`` = the full Deezer ``/track/{id}`` payload;
  * ``beatport`` → ``beatport_track`` = the normalized Beatport track;
  * ``none`` / ``skipped`` → searched, nothing validated / nothing searchable;
  * ``error``    → outage (or Beatport stopped before its second resort): NOTHING
    is written, the line stays eligible (E1 — an outage is not an attempt).

PER SET, ONE transaction (atomic per set; the set row and its lines are locked
``FOR UPDATE``):

  1. FRESHNESS GUARD per record — the line must still be exactly the one the local
     tool searched. Otherwise SKIPPED and counted by reason:
       - ``stale_missing``  — the ``set_track`` no longer exists (or moved set);
       - ``stale_source``   — the set is no longer ``tracklist_source='community'``;
       - ``stale_linked``   — ``catalog_id`` is already set (nightly task, a
         previous import…);
       - ``stale_changed``  — ``raw_artist``/``raw_title`` differ from the
         extraction (the tracklist was replaced by L4 in the meantime: a link
         computed on the old line must never land on the new one).
  2. ``deezer`` → ``catalog_entry_from_deezer`` then ``apply_line_link``;
     ``beatport`` → ``catalog_entry_from_beatport`` then ``apply_line_link``. Each
     catalog creation runs in a SAVEPOINT: a failure costs its line only (left
     untouched, ``write_errors``). ``CrawlIsrcBlocked`` → the line is stamped
     (``match_attempted_at``) but not linked (``isrc_blocked``); same for
     ``CrawlKeyConflict`` (the hit's key belongs to another recording,
     ``key_conflicts``)
  3. ``none`` / ``skipped`` → ``match_attempted_at = now`` only. A line already
     attempted within ``RELINK_DAYS`` (365, like the task's eligibility) is NOT
     re-stamped (``already_attempted``): this is what makes a re-run write nothing.
  4. ``refresh_set_completion`` on the set if a line was linked, then the virtual
     parent (if any) is rematerialized like ``match_community_tracklists`` does
     (in a savepoint: a failure is logged + counted, the links stay).

The async/sync bridge is the one of ``import_trackid_clean``: an ``AsyncSession``
per set, the sync write module driven through ``AsyncSession.run_sync`` (same
connection, same transaction), ``materialize_parent`` awaited on the session.

DRY-RUN by default: every set is fully resolved against the LIVE DB (the reused
write code runs, so the counters are real) then ROLLED BACK; the cover upload
(``ImageService.upload_from_url``, the only non-transactional side effect of
``_crawl_track`` / ``enrich_from_beatport``) is neutralised for the whole dry-run →
NO external write of any kind. A SAMPLE of 30 links "raw line → linked track" is
printed for human review. NB: each set is rolled back on its own, so a track that
two sets would create is counted ``created_entries`` twice in a dry-run.

``--apply`` commits each set. Idempotent: a re-run finds the lines linked
(``stale_linked``) or already stamped (``already_attempted``) → 0 new write.

>>> ``--apply`` MUTATES rows. DUMP PROD FIRST (see docs/restore.md). <<<

Usage (from the VPS — ships in the image under api/):
    ssh diggy-vps "cd /root/diggy && docker compose exec -T api python scripts/import_community_matches.py" < data/lines_matches.ndjson
    ssh diggy-vps "cd /root/diggy && docker compose exec -T api python scripts/import_community_matches.py --apply" < data/lines_matches.ndjson
"""

import argparse
import contextlib
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))  # server/api -> models, services
sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
)  # server/ -> workers

logger = logging.getLogger("import_community_matches")

COMMUNITY = "community"

# Same window as the task's eligibility (``DEFAULT_RELINK_DAYS``): a none/skipped
# line stamped within it is not re-stamped.
RELINK_DAYS = 365

SAMPLE_SIZE = 30

STATUS_DEEZER = "deezer"
STATUS_BEATPORT = "beatport"
STATUS_NONE = "none"
STATUS_SKIPPED = "skipped"
STATUS_ERROR = "error"
_STATUSES = frozenset(
    {STATUS_DEEZER, STATUS_BEATPORT, STATUS_NONE, STATUS_SKIPPED, STATUS_ERROR}
)

_STAT_KEYS = (
    "total",
    "malformed",
    "sets",
    "linked_deezer",
    "linked_beatport",
    "attempted_none",
    "attempted_skipped",
    "already_attempted",
    "isrc_blocked",
    "key_conflicts",
    "created_entries",
    "errors_ignored",
    "write_errors",
    "stale_missing",
    "stale_linked",
    "stale_changed",
    "stale_source",
    "sets_completion_refreshed",
    "parents_rematerialized",
    "parent_errors",
    "set_errors",
)


# ── pure helpers ─────────────────────────────────────────────────────────────


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _opt_str(value):
    return value is None or isinstance(value, str)


def validate_record(record):
    """Return the record if it honours the NDJSON contract, else ``None``.

    ``set_track_id``/``set_id`` ints (not bools), ``raw_artist``/``raw_title`` str
    or null, ``status`` known; a ``deezer`` record needs a dict ``deezer_track``
    with an ``id``, a ``beatport`` record a dict ``beatport_track``.
    """
    if not isinstance(record, dict):
        return None
    if not _is_int(record.get("set_track_id")) or not _is_int(record.get("set_id")):
        return None
    if not _opt_str(record.get("raw_artist")) or not _opt_str(record.get("raw_title")):
        return None
    status = record.get("status")
    if status not in _STATUSES:
        return None
    if status == STATUS_DEEZER:
        track = record.get("deezer_track")
        if not isinstance(track, dict) or not track.get("id"):
            return None
    if status == STATUS_BEATPORT and not isinstance(record.get("beatport_track"), dict):
        return None
    return record


def parse_records(lines):
    """Raw NDJSON lines → ``(records_by_set, malformed, total)``.

    ``records_by_set`` keeps the set order of first appearance and the record
    order within a set. A bad line is counted, never fatal.
    """
    by_set, malformed, total = {}, 0, 0
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        total += 1
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            malformed += 1
            continue
        rec = validate_record(obj)
        if rec is None:
            malformed += 1
            continue
        by_set.setdefault(rec["set_id"], []).append(rec)
    return by_set, malformed, total


def _as_utc(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def freshness_reason(set_track, set_id, record):
    """Why the stored line no longer matches the extracted one, else ``None``.

    The set-level ``stale_source`` check is done by the caller (it needs the set).
    """
    if set_track is None or set_track.set_id != set_id:
        return "stale_missing"
    if set_track.catalog_id is not None:
        return "stale_linked"
    if (
        set_track.raw_artist != record.get("raw_artist")
        or set_track.raw_title != record.get("raw_title")
    ):
        return "stale_changed"
    return None


def _sample_line(record, entry, kind, created):
    raw = " - ".join(p for p in (record.get("raw_artist"), record.get("raw_title")) if p)
    linked = " - ".join(p for p in (entry.artist, entry.title) if p)
    flag = " (créé)" if created else ""
    return f"[{kind}] {raw}  →  {linked} (catalog {entry.id}){flag}"


@contextlib.contextmanager
def _suppress_artwork_upload():
    """Neutralise ``ImageService.upload_from_url`` (dry-run must write nothing).

    Same device as ``import_beatport_matches``: the reused write code
    (``_crawl_track`` → ``enrich_entry`` / album link, ``enrich_from_beatport``)
    uploads a missing cover from the platform CDN to MinIO; a no-op returning False
    keeps ``has_artwork`` untouched. The original descriptor is restored.
    """
    from services.image_service import ImageService

    original = ImageService.__dict__["upload_from_url"]
    ImageService.upload_from_url = staticmethod(lambda *a, **k: False)
    try:
        yield
    finally:
        ImageService.upload_from_url = original


# ── per-set write ────────────────────────────────────────────────────────────


def _create_entry(session, status, record):
    from workers.yt_tracklist_link import (
        catalog_entry_from_beatport,
        catalog_entry_from_deezer,
    )

    if status == STATUS_DEEZER:
        return catalog_entry_from_deezer(session, record["deezer_track"])
    return catalog_entry_from_beatport(session, record["beatport_track"])


async def _process_set(factory, set_id, records, *, apply, now, stats, sample):
    """Apply ONE set's records in its own transaction. Mutates ``stats``/``sample``."""
    from models import DJSet, SetTrack
    from services.set_dedup_service import materialize_parent
    from sqlalchemy import select
    from workers.tasks.artists import CrawlIsrcBlocked, CrawlKeyConflict
    from workers.yt_tracklist_link import apply_line_link, refresh_set_completion

    cutoff = now - timedelta(days=RELINK_DAYS)
    local = {k: 0 for k in _STAT_KEYS}
    local_sample = []

    async with factory() as db:
        dj_set = (
            await db.execute(
                select(DJSet).where(DJSet.id == set_id).with_for_update()
            )
        ).scalar_one_or_none()
        st_ids = [r["set_track_id"] for r in records]
        rows = (
            (
                await db.execute(
                    select(SetTrack)
                    .where(SetTrack.id.in_(st_ids))
                    .order_by(SetTrack.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        by_id = {st.id: st for st in rows}

        linked_any = False
        for rec in records:
            status = rec["status"]
            if status == STATUS_ERROR:
                local["errors_ignored"] += 1
                continue
            st = by_id.get(rec["set_track_id"])
            reason = freshness_reason(st, set_id, rec)
            if reason is None and (
                dj_set is None or dj_set.tracklist_source != COMMUNITY
            ):
                reason = "stale_source"
            if reason is not None:
                local[reason] += 1
                continue

            if status in (STATUS_NONE, STATUS_SKIPPED):
                attempted = _as_utc(st.match_attempted_at)
                if attempted is not None and attempted >= cutoff:
                    local["already_attempted"] += 1
                    continue
                st.match_attempted_at = now
                local[
                    "attempted_none" if status == STATUS_NONE else "attempted_skipped"
                ] += 1
                continue

            try:
                async with db.begin_nested():
                    entry, created = await db.run_sync(
                        lambda s, k=status, r=rec: _create_entry(s, k, r)
                    )
            except CrawlIsrcBlocked:
                st.match_attempted_at = now
                local["isrc_blocked"] += 1
                continue
            except CrawlKeyConflict:
                st.match_attempted_at = now
                local["key_conflicts"] += 1
                continue
            except Exception:
                logger.warning(
                    "catalog write failed for set_track %s, line left untouched",
                    rec["set_track_id"],
                    exc_info=True,
                )
                local["write_errors"] += 1
                continue
            if entry is None:
                # Unusable payload (no title…): a completed, fruitless attempt.
                st.match_attempted_at = now
                local["attempted_none"] += 1
                continue
            await db.run_sync(lambda s, t=st, e=entry: apply_line_link(s, t, e, now))
            local["linked_deezer" if status == STATUS_DEEZER else "linked_beatport"] += 1
            if created:
                local["created_entries"] += 1
            linked_any = True
            if len(sample) + len(local_sample) < SAMPLE_SIZE:
                local_sample.append(_sample_line(rec, entry, status, created))

        if linked_any:
            await db.run_sync(lambda s: refresh_set_completion(s, set_id))
            local["sets_completion_refreshed"] += 1
            parent_id = dj_set.parent_set_id if dj_set is not None else None
            if parent_id is not None:
                # The virtual parent mirrors its children's tracklists: rebuild it
                # (as match_community_tracklists does). A failure keeps the links.
                try:
                    async with db.begin_nested():
                        await materialize_parent(db, parent_id)
                    local["parents_rematerialized"] += 1
                except Exception:
                    logger.warning(
                        "materialize_parent failed for set %s", parent_id, exc_info=True
                    )
                    local["parent_errors"] += 1

        if apply:
            await db.commit()
        else:
            await db.rollback()

    for key, value in local.items():
        stats[key] += value
    sample.extend(local_sample)


async def import_matches(factory, lines, *, apply=False, now=None):
    """Import the NDJSON ``lines``. Returns ``(stats, sample)``.

    The testable core: ``factory`` is an async ``sessionmaker``. A set whose
    processing raises is rolled back and counted (``set_errors`` = its record
    count) — one bad set never aborts the run; the operation is idempotent, so a
    re-run retries it.
    """
    now = now or datetime.now(timezone.utc)
    stats = {k: 0 for k in _STAT_KEYS}
    sample = []
    by_set, malformed, total = parse_records(lines)
    stats["total"] = total
    stats["malformed"] = malformed

    guard = contextlib.nullcontext() if apply else _suppress_artwork_upload()
    with guard:
        for set_id, records in by_set.items():
            stats["sets"] += 1
            try:
                await _process_set(
                    factory, set_id, records, apply=apply, now=now,
                    stats=stats, sample=sample,
                )
            except Exception:
                stats["set_errors"] += len(records)
                logger.warning("failed to process set %s", set_id, exc_info=True)
    return stats, sample


def _print_report(stats, sample, apply):
    verb = "écrit" if apply else "écrirait"
    print(f"\n{stats['total']} enregistrement(s) lus sur {stats['sets']} set(s) ; {verb} :")
    print(f"    linked_deezer            : {stats['linked_deezer']}")
    print(f"    linked_beatport          : {stats['linked_beatport']}")
    print(f"    created_entries          : {stats['created_entries']}  (lignes catalog créées)")
    print(f"    attempted_none           : {stats['attempted_none']}  (cherchée, rien de validé → pointée)")
    print(f"    attempted_skipped        : {stats['attempted_skipped']}  (rien de cherchable → pointée)")
    print(f"    isrc_blocked             : {stats['isrc_blocked']}  (ISRC bloqué → pointée, non reliée)")
    print(f"    key_conflicts            : {stats['key_conflicts']}  (clé d'un AUTRE enregistrement → pointée, non reliée)")
    print(f"    already_attempted        : {stats['already_attempted']}  (déjà pointée < {RELINK_DAYS} j, ignorée)")
    print(f"    stale_missing            : {stats['stale_missing']}  (ligne disparue)")
    print(f"    stale_linked             : {stats['stale_linked']}  (déjà reliée)")
    print(f"    stale_changed            : {stats['stale_changed']}  (ligne modifiée depuis l'extraction)")
    print(f"    stale_source             : {stats['stale_source']}  (set plus 'community')")
    print(f"    errors_ignored           : {stats['errors_ignored']}  (panne côté outil, ligne laissée éligible)")
    print(f"    write_errors             : {stats['write_errors']}  (écriture catalog en échec, ligne intacte)")
    print(f"    sets_completion_refreshed: {stats['sets_completion_refreshed']}")
    print(f"    parents_rematerialized   : {stats['parents_rematerialized']}")
    print(f"    parent_errors            : {stats['parent_errors']}")
    print(f"    set_errors               : {stats['set_errors']}  (set entier annulé)")
    print(f"    malformed                : {stats['malformed']}  (ligne NDJSON illisible)")
    if not apply and sample:
        print(f"\nÉchantillon de {len(sample)} lien(s) (ligne brute → morceau relié) :")
        for line in sample:
            print(f"    {line}")


async def main(apply, file_path=None):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        sys.exit("DATABASE_URL is not set")
    engine = create_async_engine(database_url, echo=False)
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    if apply:
        print("=== APPLY — écriture des rattachements de tracklists communautaires ===")
    else:
        print("=== DRY-RUN — rien ne sera écrit (utiliser --apply) ===")

    def _lines():
        if file_path:
            with open(file_path, "r", encoding="utf-8") as fh:
                yield from fh
        else:
            yield from sys.stdin

    try:
        stats, sample = await import_matches(factory, _lines(), apply=apply)
    finally:
        await engine.dispose()

    _print_report(stats, sample, apply)
    if apply:
        print(
            "\nTerminé. Idempotent : un nouveau passage compte les lignes reliées en "
            "stale_linked et les lignes pointées en already_attempted (rien de réécrit)."
        )
    else:
        print(
            "\nDry-run seulement : chaque set a été résolu en base puis annulé (rollback), "
            "upload des pochettes neutralisé — AUCUNE écriture externe. Relire "
            "l'échantillon, FAIRE UN DUMP PROD (docs/restore.md), puis --apply."
        )


if __name__ == "__main__":
    import asyncio

    parser = argparse.ArgumentParser(
        description="Écrit les rattachements de lignes de tracklists communautaires "
        "calculés par l'outil local (C14.c L5b), via le module d'écriture L5a, sans "
        "aucun appel de recherche. NDJSON sur stdin ou --file. Dry-run par défaut."
    )
    parser.add_argument("--apply", action="store_true", help="écrire (défaut : dry-run annulé)")
    parser.add_argument("--file", dest="file_path", default=None, help="lire le NDJSON depuis ce fichier")
    args = parser.parse_args()
    asyncio.run(main(apply=args.apply, file_path=args.file_path))

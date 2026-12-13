import logging
import os

from celery import Celery
from celery.schedules import crontab
from celery.signals import (
    celeryd_init,
    setup_logging,
    task_failure,
    worker_shutting_down,
)
from workers.beatport_drain import BEATPORT_DRAIN_BATCH_SIZE

logger = logging.getLogger(__name__)

SENTRY_DSN = os.environ.get("SENTRY_DSN", "")


@celeryd_init.connect
def init_sentry(**kwargs):
    if SENTRY_DSN:
        import sentry_sdk

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            traces_sample_rate=0.2,
            environment=os.environ.get("SENTRY_ENV", "production"),
        )


class CeleryTaskFilter(logging.Filter):
    """Inject task_id into all log records for correlation."""

    def filter(self, record):
        from celery._state import get_current_task

        task = get_current_task()
        if task and task.request:
            record.task_id = task.request.id or "-"
            record.task_name = task.name or "-"
        else:
            record.task_id = "-"
            record.task_name = "-"
        return True


@setup_logging.connect
def configure_worker_logging(**kwargs):
    """Configure structured logging with task_id for all worker log output."""
    handler = logging.StreamHandler()
    handler.addFilter(CeleryTaskFilter())
    formatter = logging.Formatter(
        "[%(asctime)s %(levelname)s] [%(task_name)s:%(task_id)s] %(name)s — %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)


REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")


@worker_shutting_down.connect
def flag_worker_shutdown(sender=None, **kwargs):
    """Warm shutdown (deploy SIGTERM): tell this node's running drains to stop
    before their next batch instead of being SIGKILLed at the end of the grace
    period (see workers/shutdown.py). Runs in the master; never raises."""
    try:
        import redis as redis_lib
        from workers.shutdown import mark_shutting_down

        client = redis_lib.from_url(REDIS_URL, socket_timeout=2)
        if mark_shutting_down(client, sender):
            logger.warning("worker %s shutting down: drains will stop cleanly", sender)
    except Exception:
        logger.warning("could not flag the shutdown of %s", sender)

# Configurable via env vars with sensible defaults
WORKER_CONCURRENCY = int(os.environ.get("CELERY_WORKER_CONCURRENCY", "4"))
TASK_SOFT_TIME_LIMIT = int(os.environ.get("CELERY_SOFT_TIME_LIMIT", "1800"))
TASK_TIME_LIMIT = int(os.environ.get("CELERY_TIME_LIMIT", "3600"))

celery_app = Celery(
    "diggy",
    broker=REDIS_URL,
    backend=REDIS_URL,
    include=["workers.tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_track_started=True,
    timezone="Europe/Paris",
    enable_utc=True,
    # Worker concurrency & reliability
    worker_concurrency=WORKER_CONCURRENCY,
    task_soft_time_limit=TASK_SOFT_TIME_LIMIT,
    task_time_limit=TASK_TIME_LIMIT,
    task_acks_late=True,  # re-deliver on crash
    worker_prefetch_multiplier=1,  # don't hoard tasks
    task_reject_on_worker_lost=True,  # requeue if worker crashes mid-task
    # Must exceed the longest task time_limit (enrich_catalog Deezer: 9000s),
    # otherwise Redis re-delivers still-running tasks and spawns concurrent duplicates
    broker_transport_options={"visibility_timeout": 30000},
    # Task routing
    task_routes={
        "workers.tasks.crawl_single_playlist": {"queue": "crawl"},
        "workers.tasks.enrich_catalog_beatport": {"queue": "enrich"},
        "workers.tasks.enrich_catalog": {"queue": "enrich"},
        # Beatport token renewal (E3 L3) — same worker as the drain it serves
        "workers.tasks.refresh_beatport_token": {"queue": "enrich"},
        # Estimates BPM from Deezer previews (Deezer API, rate-limited) → enrich
        "workers.tasks.analyze_bpm_previews": {"queue": "enrich"},
        # Talks to the Deezer API (rate-limited) → dedicated enrich worker
        "workers.tasks.check_followed_artists": {"queue": "enrich"},
        "workers.tasks.link_artists_deezer": {"queue": "enrich"},
        "workers.tasks.fetch_artist_artworks": {"queue": "enrich"},
        # Hit rate-limited external APIs (Deezer / Beatport) → enrich worker
        "workers.tasks.sync_artists": {"queue": "enrich"},
        "workers.tasks.autosplit_with_artists": {"queue": "enrich"},
        "workers.tasks.auto_resolve_artist_flags": {"queue": "enrich"},
        "workers.tasks.backfill_multi_artists": {"queue": "enrich"},
        "workers.tasks.reclassify_genres_chunk": {"queue": "enrich"},
        # Verifies set-artist candidates against Deezer (rate-limited) → enrich
        "workers.tasks.link_set_artists": {"queue": "enrich"},
        # C15.0 — playlist discovery reads the Deezer/Tidal APIs (rate-limited)
        "workers.tasks.discover_playlists": {"queue": "enrich"},
        "workers.tasks.ingest_beatport_charts": {"queue": "enrich"},
        # C14.c L5a — links community tracklist lines via Deezer/Beatport
        "workers.tasks.match_community_tracklists": {"queue": "enrich"},
    },
    # Dead letter queue — consumed by default queue list, inspectable via Redis
    task_default_queue="celery",
    beat_schedule={
        "crawl-radar-daily": {
            "task": "workers.tasks.crawl_radar",
            "schedule": crontab(hour=3, minute=0),  # tous les jours à 3h
        },
        "recrawl-incomplete-sets-daily": {
            "task": "workers.tasks.recrawl_incomplete_sets",
            "schedule": crontab(hour=4, minute=0),  # tous les jours à 4h
        },
        "enrich-catalog-daily": {
            "task": "workers.tasks.enrich_catalog",
            "schedule": crontab(hour=5, minute=0),  # tous les jours à 5h
        },
        # Drain Beatport HORAIRE 24/24 (étendu de 6h-23h → toutes les heures le
        # 2026-10-19 : backlog Beatport ~117k encore à résorber, CPU VPS très
        # dispo). L'overlap avec la fenêtre de nuit (BPM 0h-4h, Deezer 5h, crawls,
        # artistes) est sûr : Beatport a son PROPRE rate limiter (aucune contention
        # avec le 10 req/s Deezer) et est réseau-bound (~0 CPU, le gouverneur est le
        # rate 0,66 req/s par IP), donc il coexiste sur le worker enrich -c 2 sans
        # se disputer ni le rate Deezer ni les cœurs Essentia du BPM.
        # batch_size=700/run depuis E3 (2026-12-05, 550 avant ; API v4 ~1,9 appel/
        # titre, run de 550 = 20-33 min). La taille est
        # calibrée pour finir SOUS le soft_time_limit=3000s même quand le taux
        # d'introuvables monte (chaque not_found coûte 3-4 req en fallback release) :
        # à 800 la majorité des runs tapaient le soft/hard limit → status error +
        # stats perdues + risque de lock orphelin sur hard-kill (constaté 2026-07-23).
        # Le lock single-instance + le time_limit court (3300s) bornent chaque
        # créneau : un kill de deploy coûte ≤1h au lieu de ~8h. Un run sans candidat
        # éligible est un no-op en secondes (auto-throttle quand le backlog est vide).
        "enrich-catalog-beatport-hourly": {
            "task": "workers.tasks.enrich_catalog_beatport",
            "schedule": crontab(minute=0, hour="*"),
            # Shared with the monitoring flux alert (workers/beatport_drain.py).
            "kwargs": {"batch_size": BEATPORT_DRAIN_BATCH_SIZE},
        },
        # E3 L3 — renouvellement proactif du jeton Beatport toutes les 6 h, à
        # :40 pour ne jamais tomber sur le :00 du drain horaire. Vérifie aussi le
        # jeton sur /my/account : une auth cassée lève (crawl_logs "error" +
        # Sentry) des heures avant que le drain n'en ait besoin. No-op sans
        # identifiants Beatport.
        "refresh-beatport-token-6h": {
            "task": "workers.tasks.refresh_beatport_token",
            "schedule": crontab(minute=40, hour="*/6"),
        },
        "compute-trends-daily": {
            "task": "workers.tasks.compute_trends",
            "schedule": crontab(hour=7, minute=0),  # tous les jours à 7h
        },
        # Pré-calcul nightly des recos "Pour toi" — pré-chauffe le cache Redis
        # reco:<uid> de chaque user actif pour que le feed /radar tape toujours
        # le chemin chaud (~1,7s) au lieu du cold compute ~30s qui timeoutait
        # sous nginx (504, mesuré 2026-08-13). Queue "celery" (aucune API externe)
        # à 05h45, créneau où diggy_worker est idle (crawls finis à 04h, trends à
        # 07h) ; un run est un no-op rapide si aucun user actif. Pic mémoire d'un
        # compte ~433 Mo → cap worker relevé 1G→2G.
        "precompute-recommendations-daily": {
            "task": "workers.tasks.precompute_recommendations",
            "schedule": crontab(hour=5, minute=45),  # tous les jours à 5h45
        },
        # C16 L7 — classement nocturne des nouveaux titres par le modèle de genre
        # (fil de l'eau ; le stock passe par l'OPS scripts/classify_genres.py).
        # Queue "celery" (aucune API externe, pas de task_route). 06h15 : après
        # precompute_recommendations (05h45, qq min) et la fenêtre d'enrichissement
        # Deezer/artistes (05h→05h40, qui apporte les signaux albums/artistes des
        # titres du jour), avant compute_trends (07h) ; hors du :30 de
        # snapshot_backlogs. Budget ~1000 titres ≈ 10 min (KNN pgvector), lock
        # single-instance, soft limit 30 min ; modèle absent = no-op.
        "classify-new-genres-daily": {
            "task": "workers.tasks.classify_new_genres",
            "schedule": crontab(hour=6, minute=15),  # tous les jours à 6h15
        },
        # C16 L8 — famille dominante des sets et artistes (sets.genre_family /
        # artists.genre_family) depuis la famille canonique des titres. 06h50 :
        # APRÈS classify_new_genres (06h15, ~10 min attendues, time_limit 35 min
        # → au plus tard 06h50) pour compter les classements de la nuit, et AVANT
        # compute_trends (07h) ; hors du :30 de snapshot_backlogs. Queue "celery"
        # (aucune API externe). Quelques requêtes groupées + UPDATE des seuls
        # changements : < 1 min attendue, lock single-instance, soft limit 15 min.
        "recompute-genre-families-daily": {
            "task": "workers.tasks.recompute_genre_families",
            "schedule": crontab(hour=6, minute=50),  # tous les jours à 6h50
        },
        # Estimation BPM depuis les previews Deezer — drain HORAIRE borné 00h→04h
        # (E2.c). Placé AVANT la fenêtre Deezer (enrich_catalog 05h) et la fenêtre
        # Beatport (06h→23h) pour ne pas se disputer le rate limit Deezer, et hors
        # des crawls de nuit. batch_size=2000/run × 5 créneaux ≈ 10000/nuit (plafond
        # min()-borné par ANALYSIS_BPM_NIGHTLY_BUDGET). Créneau 04h ajouté (2026-08-21)
        # pour la capacité, le débit utile par run étant plombé par le throttle CDN
        # (voir deezer_preview). Lock single-instance + time_limit court (3300s) : un
        # kill de deploy coûte ≤1 créneau. Un run sans candidat éligible = no-op.
        "analyze-bpm-previews-hourly": {
            "task": "workers.tasks.analyze_bpm_previews",
            "schedule": crontab(minute=0, hour="0-4"),
            "kwargs": {"batch_size": 2000},
        },
        "crawl-trackid-latest-daily": {
            "task": "workers.tasks.crawl_trackid_latest",
            "schedule": crontab(hour=3, minute=30),  # tous les jours à 3h30
        },
        # Hydratation progressive des sets TrackID par priorité (C12 L4).
        # Ne crawle plus le listing : consomme trackid_index trié par score
        # décroissant (les sets non scorés ne sont jamais hydratés). Retirée du
        # beat en C11 Étape 0 (le rattrapage chronologique injectait ~4000
        # tracks/j hors cluster) ; ré-activée ici avec son horaire d'origine
        # (2h00, queue "celery" inchangée). No-op tant qu'aucun score n'est
        # présent (score IS NOT NULL vide) → sûre au déploiement. Single-instance
        # via lock:backfill_trackid_sets ; l'enrichissement Beatport en aval
        # (06h→23h) traite ses tracks par enrich_priority (= score).
        "backfill-trackid-sets-daily": {
            "task": "workers.tasks.backfill_trackid_sets",
            "schedule": crontab(hour=2, minute=0),  # tous les jours à 2h
        },
        # C14.a — recompute the derived artist watch cohort (auto-promotion /
        # rétrogradation from in-DB signals). Read-mostly sweep, no external API
        # → queue "celery" par défaut (aucune task_route). Placé à 04h15, AVANT
        # check-followed-artists (04h45) qui consommera la cohorte dans un lot
        # ultérieur. No-op-safe : n'UPSERTe/prune que la table artist_cohort.
        "recompute-artist-cohort-daily": {
            "task": "workers.tasks.recompute_artist_cohort",
            "schedule": crontab(hour=4, minute=15),  # tous les jours à 4h15
        },
        # C14.b/C14.d — liaison artiste → chaîne YouTube. Depuis C14.d L6 le run
        # combine Wikidata (deezer_id P2722 → P2397, requête SPARQL groupée),
        # MusicBrainz (1 req/s), Discogs (DISCOGS_TOKEN, seulement sans pick
        # officiel) et les chaînes hébergeant les sets de l'artiste ; la décision
        # est dans workers/channel_link_rules.py. Cas sûrs → lien auto, reste →
        # channel_link_proposals (« à valider »), organisateurs → propositions.
        # Mode CHANNEL_AUTOLINK_MODE : shadow (DÉFAUT, aucun lien créé, les
        # décisions auto deviennent des propositions decision='auto') | live.
        # Ordre : synchro surveillance → remplissage sets.channel_external_id
        # (CHANNEL_SET_FILL_MAX_UNITS) → cohorte T1 → T2 → reste (hors cohorte,
        # lien DJ sur un set fiable) → organisateurs. Dédup Redis par artiste
        # yt:chanlink:v1:{id} (CHANNEL_LINK_DEDUP_TTL, 60 j). Budget YouTube par
        # run CHANNEL_AUTOLINK_YT_UNITS_PER_RUN (défaut 500, jamais search.list).
        # Placé à 04h30, APRÈS recompute-artist-cohort (04h15) pour voir la
        # cohorte fraîche. Aucune API Deezer/Beatport → queue par défaut
        # "celery". Single-instance via lock:autolink_official_channels.
        # LIER ≠ SURVEILLER — une chaîne liée n'est surveillée (RSS + backfill
        # historique, ~20 unités de quota) que si l'artiste est en tier 1 ; la
        # synchro en tête de run suit le tier sur les lignes auto-gérées (sauf
        # bascule manuelle admin, signals.watch_manual).
        # Plafonds : CHANNEL_AUTOLINK_MAX_PER_RUN = liens auto créés (shadow :
        # propositions auto ; défaut 2000, 0 = kill switch) ;
        # CHANNEL_AUTOLINK_MAX_WATCHED_PER_RUN = chaînes surveillées créées +
        # backfills lancés (défaut 100).
        "autolink-official-channels-daily": {
            "task": "workers.tasks.autolink_official_channels",
            "schedule": crontab(hour=4, minute=30),  # tous les jours à 4h30
        },
        "check-followed-artists-daily": {
            "task": "workers.tasks.check_followed_artists",
            "schedule": crontab(hour=4, minute=45),  # tous les jours à 4h45
        },
        # Auto-split "X with Y" artist strings that Deezer doesn't know as one
        # artist (04:30, Deezer-idle window). Runs BEFORE link_artists_deezer
        # (05:10) so a split lands before the link task wastes a search attempt on
        # the combined string. Budget-capped + locked; no-op in seconds when the
        # small "with" backlog is drained.
        "autosplit-with-artists-daily": {
            "task": "workers.tasks.autosplit_with_artists",
            "schedule": crontab(hour=4, minute=30),  # tous les jours à 4h30
        },
        # Auto-resolve the artist-flag queue: Deezer-gated auto-split of collab
        # flags (whole string absent from Deezer, every token present). 04:40 —
        # after autosplit-with (04:30), still BEFORE link_artists_deezer (05:10) so
        # the freshly split tokens get linked/artworked the same night. Budget-capped
        # + locked; no-op in seconds when the flag queue holds nothing splittable.
        "auto-resolve-artist-flags-daily": {
            "task": "workers.tasks.auto_resolve_artist_flags",
            "schedule": crontab(hour=4, minute=40),  # tous les jours à 4h40
        },
        # Artist backlog drain (loop-safe, budget-capped) — placed in the
        # Deezer-idle window: enrich_catalog (05:00) finishes in seconds and
        # enrich_beatport (06:00) uses the separate Beatport rate window, so
        # these have the shared 10 req/s Deezer limit to themselves.
        "link-artists-deezer-daily": {
            "task": "workers.tasks.link_artists_deezer",
            "schedule": crontab(hour=5, minute=10),  # tous les jours à 5h10
        },
        "fetch-artist-artworks-daily": {
            "task": "workers.tasks.fetch_artist_artworks",
            "schedule": crontab(hour=5, minute=20),  # tous les jours à 5h20
        },
        # C2c-2b — bounded fil-de-l'eau linking of DJ-set artists derived from the
        # set title/channel (extractor+resolver chain, base-first then Deezer). In
        # the Deezer-idle window (05:30) after link-artists-deezer (05:10) /
        # fetch-artist-artworks (05:20), before the Beatport drain (06:00). Newest
        # unlinked roots only, capped (LINK_SET_ARTISTS_MAX_SETS_PER_RUN); the ~42k
        # existing backlog is C3's local/OPS job. Locked single-instance + no
        # autoretry; a no-op once the recent window is drained.
        "link-set-artists-daily": {
            "task": "workers.tasks.link_set_artists",
            "schedule": crontab(hour=5, minute=30),  # tous les jours à 5h30
        },
        # C14.c L5a — rattachement nocturne des lignes de tracklists communautaires
        # (sets YouTube, texte seul posé par la lecture de 02h30) au catalog :
        # recherche Deezer dans les 2 ordres puis Beatport en second recours,
        # garde-fou de version, création/récupération du morceau, pose de
        # catalog_id. APIs rate-limitées → queue enrich. 05h40 : après la
        # liaison des DJ de sets (05h30), dans la fenêtre Deezer creuse ; côté
        # DRAIN du quota Beatport (s'arrête à plafond − BEATPORT_TRENDS_RESERVE).
        # Plafond YT_TRACKLIST_LINK_MAX_LINES_PER_RUN, relance d'une ligne non
        # reliée après YT_TRACKLIST_RELINK_DAYS. Single-instance via
        # lock:match_community_tracklists, sans autoretry.
        "match-community-tracklists-daily": {
            "task": "workers.tasks.match_community_tracklists",
            "schedule": crontab(hour=5, minute=40),  # tous les jours à 5h40
        },
        # Backlog time-series sample — toutes les heures à :30 (décalé des runs
        # d'enrichissement à :00 pour ne pas s'y agréger). 24/24 → courbe
        # continue. Read-only sur les tables domaine, pas d'API externe → queue
        # par défaut "celery", pas de task_route.
        "snapshot-backlogs-hourly": {
            "task": "workers.tasks.snapshot_backlogs",
            "schedule": crontab(minute=30),
        },
        # C14.b — veille nocturne des sets DJ YouTube. Itère les chaînes
        # surveillées (channels, platform='youtube'), tire le flux RSS de chacune,
        # garde les vidéos « longues » (= des sets) et crée des sets metadata-only.
        # Ne tape pas les fenêtres rate-limitées Deezer/Beatport du worker enrich
        # (bucket 'youtube' dédié) → queue par défaut "celery", pas de task_route.
        # 01h30 : créneau nocturne LIBRE (avant backfill 02h / radar 03h / trackid
        # 03h30). Single-instance via lock:crawl_youtube_channels ; no-op sûr quand
        # aucune chaîne n'est surveillée.
        "crawl-youtube-channels-daily": {
            "task": "workers.tasks.crawl_youtube_channels",
            "schedule": crontab(hour=1, minute=30),  # tous les jours à 1h30
        },
        # C14.c — lecture nocturne des tracklists des sets YouTube (description +
        # commentaires via l'API Data), stockées en texte seul (rattachement au
        # catalog = tâche suivante). Relectures à ancre +0/+2/+7/+90 j, plafond
        # YT_TRACKLIST_MAX_VIDEOS_PER_RUN (≈ 1 unité de quota par vidéo, quota de
        # 10 000/j PARTAGÉ avec la veille YouTube 01h30 et l'autolink 04h30 ;
        # arrêt net sur quota épuisé). Bucket 'youtube' dédié, pas d'API Deezer/
        # Beatport → queue par défaut "celery", pas de task_route. 02h30 : après
        # la veille des chaînes (01h30, ses nouveaux sets sont lus le soir même).
        # Single-instance via lock:fetch_youtube_tracklists.
        "fetch-youtube-tracklists-daily": {
            "task": "workers.tasks.fetch_youtube_tracklists",
            "schedule": crontab(hour=2, minute=30),  # tous les jours à 2h30
        },
        # C15.0 — découverte hebdomadaire des playlists éditoriales Deezer/Tidal
        # (candidates pour l'admin + suivi/retrait « auto » derrière l'interrupteur
        # PLAYLIST_DISCOVERY_AUTO_FOLLOW, OFF par défaut). Lit les API Deezer/Tidal
        # (rate-limitées) → queue enrich. Samedi 09h00 : hors de la fenêtre de nuit
        # (BPM, Deezer 05h) ; coexiste avec le drain Beatport horaire (sources et
        # quotas distincts). Single-instance via lock:discover_playlists.
        "discover-playlists-weekly": {
            "task": "workers.tasks.discover_playlists",
            "schedule": crontab(day_of_week=6, hour=9, minute=0),  # samedi 9h
        },
        # C15 lot 3 — Top 100 Beatport par genre pertinent + charts DJ publiés
        # récemment → editorial_chart_entries (lu par compute_trends). API
        # Beatport v4 (~200 appels/run, plafond quotidien COMPLET, sans réserve)
        # → queue enrich. 01h20 : juste après le renouvellement du compteur
        # quotidien UTC (en heure d'hiver ; 23h20 UTC en heure d'été). Coexiste
        # avec le drain Beatport horaire (même fenêtre de débit partagée).
        # Single-instance via lock:ingest_beatport_charts.
        "ingest-beatport-charts-daily": {
            "task": "workers.tasks.ingest_beatport_charts",
            "schedule": crontab(hour=1, minute=20),  # tous les jours à 1h20
        },
    },
)


# DLQ: on final failure (after all retries exhausted), push task info to dead_letter queue
@task_failure.connect
def on_task_failure(
    sender=None,
    task_id=None,
    exception=None,
    args=None,
    kwargs=None,
    traceback=None,
    einfo=None,
    **kw,
):
    """Route permanently failed tasks to the dead_letter Redis queue."""
    # `task_failure` only fires on a FINAL failure (a retry emits `task_retry`),
    # so by the time we get here the failure is terminal by definition. The old
    # `task.request.retries < task.max_retries` guard wrongly dropped every
    # modern task WITHOUT autoretry (Celery's default `max_retries=3`, but they
    # fail with `retries=0 < 3`) → the DLQ was structurally empty (A3-06).
    # Belt-and-suspenders: still ignore a `Retry` if one ever reaches here.
    from celery.exceptions import Retry

    if isinstance(exception, Retry):
        return

    import json
    from datetime import datetime, timezone

    import redis as redis_lib

    try:
        r = redis_lib.from_url(REDIS_URL, decode_responses=True)
        entry = json.dumps(
            {
                "task_id": task_id,
                "task_name": sender.name if sender else "unknown",
                "args": list(args) if args else [],
                "kwargs": kwargs or {},
                "exception": str(exception),
                "failed_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        r.lpush("dead_letter", entry)
        r.ltrim("dead_letter", 0, 999)  # keep last 1000 entries
        logger.error(
            "Task %s [%s] moved to DLQ after final failure: %s",
            sender.name if sender else "unknown",
            task_id,
            exception,
        )
    except Exception as dlq_err:
        logger.error("Failed to push task %s to DLQ: %s", task_id, dlq_err)

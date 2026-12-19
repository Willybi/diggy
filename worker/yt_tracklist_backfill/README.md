# Rattachement des tracklists YouTube — local (C14.c L2)

Outillage **local** (pattern A7-07 : tourne sur le PC de l'opérateur, pas sur le
VPS) qui rattache les **lignes des tracklists YouTube** à des morceaux Deezer —
Beatport en second recours, optionnel — et produit un **fichier de revue humaine**.

Le parseur L1 ([`server/workers/yt_tracklist.py`](../../server/workers/yt_tracklist.py))
coupe chaque ligne en deux côtés sans savoir lequel est l'artiste (les listes de
la communauté sont souvent écrites « Titre - Artiste »). Le module L2
[`server/workers/yt_tracklist_match.py`](../../server/workers/yt_tracklist_match.py)
essaie **les deux ordres** et laisse les **validateurs existants** trancher :

1. Deezer — `workers.enrichment._search_deezer_async` (cascade + validation X3/X4
   `deezer_enrich._deezer_hit_matches` : titre remix-aware + artiste plié), ordre
   « gauche = artiste » (`forward`) puis « droite = artiste » (`reverse`) ;
2. Beatport (`--beatport`) — `workers.enrichment._search_beatport_async` (API v4 +
   garde-fous `beatport.client`), même ordre, seulement si Deezer a échoué.

Zéro vendoring : le conteneur exécute le **vrai code serveur** (image de prod).
**L'outil n'écrit RIEN en base.** Le contrôle humain qui suit (~200 liens vérifiés
à la main, seuil 95 % de liens justes) décide de la suite du chantier.

Une **panne n'est pas une recherche infructueuse** (E1) : une erreur HTTP Deezer
sur une ligne la sort en `status="error"` (jamais `none`), comptée à part. Un arrêt
Beatport de niveau run (429, jeton indisponible, plafond) **désactive Beatport pour
la suite** sans tuer le run Deezer — le résumé le signale.

## Commande `gate`

Depuis la racine du repo :

```bash
# Deezer seul (défaut : 1 req/s Deezer, revue de 200 liens, graine fixe 14)
python worker/yt_tracklist_backfill/backfill.py gate \
    --corpus worker/yt_tracklist_backfill/data/corpus_gate.ndjson

# avec Beatport en second recours (identifiants du compte dans VOTRE environnement)
export BEATPORT_USERNAME=…   BEATPORT_PASSWORD=…
python worker/yt_tracklist_backfill/backfill.py gate \
    --corpus worker/yt_tracklist_backfill/data/corpus_gate.ndjson \
    --beatport --review 200 --review-beatport 50

# re-tirer la revue / le résumé sans relancer le conteneur
python worker/yt_tracklist_backfill/backfill.py gate --corpus … --reuse-matches --seed 7
```

Étapes : `docker build` de l'image serveur (`server/Dockerfile`) puis de l'image
fine `FROM` elle (`--skip-build` pour réutiliser les images), `docker run` du
driver `match_driver.py` (corpus sur son stdin, NDJSON sur son stdout, progression
sur stderr), puis écriture dans `data/` :

| Fichier | Contenu |
|---|---|
| `matches.ndjson` | une ligne JSON par ligne de tracklist : `set_id`, `video_id`, `group`, `position`, `raw`, `left`, `right`, `kind`, `status`, `orientation`, `deezer_track_id`, `beatport_id`, `matched_artist`, `matched_title` (+ `origin`, `mode`, `beatport_tried`, `error`) |
| `matches.raw.ndjson` | sortie brute du driver (ordre de fin de traitement) — base de `--reuse-matches` |
| `review.csv` | N liens Deezer + N' liens Beatport tirés au hasard (graine fixe), UTF-8 avec BOM, séparateur `;` (s'ouvre en colonnes dans Excel FR) |
| `summary.txt` | le résumé (aussi affiché) |
| `driver_stats.json` | compteurs du driver (dont la raison d'un arrêt Beatport) |

`data/` n'est **jamais versionné** (`.gitignore`). Débit : `--deezer-rate` (défaut
1.0 req/s, leçon C9 IP résidentielle — ne jamais relever le débit prod) et
`--deezer-concurrency` (défaut 5). Compter large : chaque ligne coûte jusqu'à ~8
requêtes Deezer quand aucun ordre ne valide (cascade × 2 ordres).

## Lire le résumé

- **Vidéos avec tracklist** : vidéos où le parseur L1 a trouvé une liste
  (description d'abord, sinon le meilleur commentaire), ventilées par groupe et par
  source.
- **Lignes** par `kind` : `clean` (deux côtés exploitables), `id` (« ID - ID »,
  « ??? »), `unsplit` (pas de séparateur). Seules les `clean` sont cherchées ; les
  autres sortent en `skipped`.
- **Rattachées Deezer** : part des lignes `clean` cherchées qui ont un lien Deezer
  validé, avec le détail `forward` / `reverse` (combien de lignes étaient écrites
  « Titre - Artiste »).
- **Rattrapées par Beatport** : parmi les échecs Deezer où Beatport a VRAIMENT été
  tenté (`beatport_tried`), la part rattachée sur Beatport.
- **none** : cherchées, rien de validé. **Erreurs** : pannes (à relancer), ni
  `none` ni rattachées.

## Procédure du contrôle

1. Ouvrir `data/review.csv` dans Excel (ou LibreOffice, séparateur `;`).
2. Pour chaque ligne, comparer `raw` (la ligne de la tracklist) au morceau proposé
   (`matched_artist` / `matched_title`, ouvrir `lien` en cas de doute). Remplir
   `verdict` avec **OK** (bon morceau, version comprise : un remix proposé pour
   l'original est **KO**) ou **KO**, et `commentaire` au besoin.
3. **Seuil** : ≥ **95 % de OK sur les lignes Deezer** (les 200 premières lignes,
   `plateforme = deezer`). Les lignes Beatport sont **jugées à part** : leur taux
   ne compte pas dans le seuil Deezer, il décide seulement si Beatport vaut d'être
   gardé en second recours.
4. Les KO alimentent l'analyse (côté inversé à tort ? remix ? homonyme ?) avant
   toute écriture en prod dans un lot suivant.

> **⚠ Quota Beatport** : le quota est celui du **COMPTE** Beatport, **partagé avec
> le drain horaire du VPS**, et le plafond quotidien `BEATPORT_DAILY_REQUEST_CAP`
> n'est **pas appliqué en local** (pas de Redis). Garder `--beatport` pour des
> corpus de taille gate, idéalement drain VPS en pause ou en heures creuses.
> Les identifiants passent au conteneur **par nom** (`docker run -e NAME`), jamais
> en clair sur une ligne de commande ni dans un fichier.

## Sous-commande `lines` — rattachement du stock (C14.c L5b)

Sur le VPS, `fetch_youtube_tracklists` (02h30) stocke les lignes en **texte seul**
et `match_community_tracklists` (05h40) en relie ~500 par nuit. Le **stock** initial
(~10k sets YouTube, ~35 000 lignes) est trop lourd pour le VPS : recherche Deezer de
masse interdite là-bas (AV10), quota Beatport partagé avec le drain. On le rattache
donc depuis le PC (IP résidentielle), en trois temps :

1. **Extraction** (lecture seule, canal `ssh diggy-vps … psql` comme
   `set_artist_backfill`) des lignes éligibles, avec **exactement** les critères de
   la tâche de nuit : set `tracklist_source='community'`, `catalog_id` NULL,
   `is_id` faux, `raw_artist` non NULL, `match_attempted_at` NULL ou de plus de
   365 jours. Sortie : `data/lines_pull.ndjson` (`set_track_id`, `set_id`,
   `position`, `raw_artist`, `raw_title`).
2. **Recherche** en salves dans le conteneur (même `match_line` que la tâche) :
   `data/lines_matches.ndjson`, **avec les payloads** (le `/track/{id}` Deezer
   complet, le morceau Beatport normalisé) pour que l'écriture ne fasse aucun appel.
3. **Écriture** sur le VPS par le script OPS
   [`server/api/scripts/import_community_matches.py`](../../server/api/scripts/import_community_matches.py),
   qui réutilise tel quel le module d'écriture L5a (`workers/yt_tracklist_link.py`).

```bash
# 1. Extraction (option : --limit N lignes arrondi au set entier, --after-set-id, --shard M/N)
python worker/yt_tracklist_backfill/backfill.py lines --pull --limit 5000
#    → affiche le dernier set_id, à passer en --after-set-id pour la salve suivante

# 2. Recherche en salves (reprenable : relancer la même commande reprend où on s'est arrêté)
python worker/yt_tracklist_backfill/backfill.py lines \
    --input worker/yt_tracklist_backfill/data/lines_pull.ndjson --limit 2000
#    avec Beatport en second recours (voir l'avertissement quota ci-dessous)
python worker/yt_tracklist_backfill/backfill.py lines --input … --beatport --skip-build

# 3. Export du fichier à écrire : SANS les none par défaut (voir ci-dessous)
python worker/yt_tracklist_backfill/backfill.py lines --export
# 3a. Dry-run de l'écriture (résout tout en base puis ROLLBACK, upload des pochettes neutralisé)
ssh diggy-vps "cd /root/diggy && docker compose exec -T api python scripts/import_community_matches.py" \
    < worker/yt_tracklist_backfill/data/lines_import.ndjson
# 3b. Relire les compteurs + l'échantillon de 30 liens, FAIRE UN DUMP PROD (docs/restore.md), puis :
ssh diggy-vps "cd /root/diggy && docker compose exec -T api python scripts/import_community_matches.py --apply" \
    < worker/yt_tracklist_backfill/data/lines_import.ndjson
# 3c. Re-dry-run : doit ne plus rien écrire (lignes en stale_linked / already_attempted)
```

**Pourquoi exclure les `none`** : l'écriture pointe une ligne `none`
(`match_attempted_at = now`), ce qui la sort pour 365 jours de la tâche de nuit ET
des `--pull` suivants. Après une passe **Deezer seule**, ce serait lui retirer sa
chance Beatport (environ la moitié des liens). `--export` ne garde donc que
`deezer` / `beatport` / `skipped` ; `--export --include-none` ajoute les `none`, à
réserver à la passe finale (après Beatport). Rejouer un export déjà écrit est sans
effet (lignes en `stale_linked` / `already_attempted`).

Fichiers de `data/` pour `lines` :

| Fichier | Contenu |
|---|---|
| `lines_pull.ndjson` | lignes extraites de prod (écrasé à chaque `--pull`) |
| `lines_input.ndjson` | la salve réellement envoyée au conteneur (après filtrage) |
| `lines_matches.raw.ndjson` | sortie brute de la dernière salve |
| `lines_matches.ndjson` | **cumul** des résultats de toutes les salves (source de `--export`) |
| `lines_import.ndjson` | sortie de `--export` — c'est lui qu'on envoie au script OPS |
| `lines_done_set_ids.txt` | checkpoint : sets dont **toutes** les lignes ont un résultat hors `error` |
| `lines_driver_stats.json` | compteurs du driver (dont la raison d'un arrêt Beatport) |

**Reprise** : un set checkpointé n'est plus envoyé ; une ligne déjà résolue (statut
autre que `error`) dans `lines_matches.ndjson` n'est jamais recherchée à nouveau ;
une ligne en `error` est retentée à la salve suivante. Un run tué laisse ses lignes
(sortie en flux), récupérées à la fin. Pour repartir de zéro : supprimer
`lines_matches.ndjson` et `lines_done_set_ids.txt` (l'écriture reste idempotente).

**Statuts** d'une ligne : `deezer` / `beatport` (lien validé, payload joint), `none`
(cherchée, rien de validé → pointée par l'écriture, re-cherchée dans 365 j par la
tâche de nuit), `skipped` (rien de cherchable → pointée), `error` (panne, fetch
`/track` raté, ou **Beatport arrêté avant d'avoir pu servir de second recours** :
la ligne n'est PAS pointée, elle reste éligible). Le champ `error` en donne la cause.

**Script OPS** — par set, en une transaction (set et lignes verrouillés) :
- garde de fraîcheur : une ligne disparue (`stale_missing`), déjà reliée
  (`stale_linked`), modifiée depuis l'extraction (`stale_changed` : `raw_artist` /
  `raw_title` différents — tracklist remplacée par L4) ou dont le set n'est plus
  `community` (`stale_source`) est ignorée ;
- `deezer` → `catalog_entry_from_deezer` + `apply_line_link` ; `beatport` →
  `catalog_entry_from_beatport` + `apply_line_link` ; ISRC bloqué → ligne pointée
  (`isrc_blocked`) ;
- `none` / `skipped` → `match_attempted_at = now` (sauf si déjà pointée il y a
  moins de 365 j : `already_attempted`) ; `error` → rien (`errors_ignored`) ;
- puis `completion_pct` recalculé et parent virtuel rematérialisé.

NB dry-run : chaque set est annulé séparément, donc un morceau que deux sets
créeraient compte deux fois dans `created_entries`.

> **⚠ Quota Beatport (stock)** : avec `--beatport`, les salves consomment le quota du
> **COMPTE** Beatport, **partagé avec le drain horaire du VPS** (24/24) et avec la
> tâche de nuit ; le plafond `BEATPORT_DAILY_REQUEST_CAP` n'est **pas** appliqué en
> local. Lancer les salves Beatport **hors créneau** (drain mis en pause) ou en
> petites salves (`--limit`), et surveiller la santé Beatport dans l'admin. Un arrêt
> Beatport (429, jeton, plafond) coupe Beatport pour la suite de la salve : les
> lignes non reliées par Deezer sortent alors en `error` et seront retentées.

## Tests

```bash
pytest worker/yt_tracklist_backfill/test_backfill.py -q   # hôte (stdlib pur)
pytest tests/worker/test_yt_tracklist_match.py tests/worker/test_yt_tracklist_match_driver.py -q
pytest tests/worker/test_import_community_matches.py -q    # script OPS
```

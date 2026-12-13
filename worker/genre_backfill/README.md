# worker/genre_backfill — rattrapage des genres d'album Deezer (C16 L4)

Outil **local** (PC de l'opérateur, IP résidentielle, Python stdlib seul) qui remplit
`albums.deezer_genres` pour le stock existant. Le genre de l'album Deezer
(`genres.data[].name` de `GET /album/{id}`) est le meilleur indice externe mesuré pour
les ~441k titres visibles sans genre Beatport (présent sur ~75 % des titres). Le
classifieur C16 le consommera ; cet outil n'écrit **aucun** genre canonique sur `catalog`.

> **Jamais sur le VPS.** ~714k appels Deezer = charge de masse interdite sur le VPS
> (fair-use CPU + rate limiting, leçon AV10 de CLAUDE.md). Le VPS ne fait que l'import
> (`server/api/scripts/import_album_genres.py`, zéro appel réseau).

Au fil de l'eau, les chemins qui lisent déjà `/album/{id}` (veille des sorties
`check_followed_artists`, drain des covers `backfill_albums.py --source deezer`) posent
les genres sans appel en plus : cet outil ne traite que le stock.

## Prérequis

- Python 3.11+ sur l'hôte (aucune dépendance), alias SSH `diggy-vps` configuré.
- Le script OPS `import_album_genres.py` **déployé** (push → CI → image) avant le push.

## Séquence

1. **pull** (lecture seule, canal `ssh diggy-vps … psql`) :
   ```bash
   python worker/genre_backfill/backfill_album_genres.py pull
   ```
   Écrit dans `worker/genre_backfill/data/` :
   - `albums_todo.csv` — albums avec `deezer_album_id`, `deezer_genres IS NULL` et au
     moins un titre lié visible (`hidden_reason IS NULL`) sans genre canonique Beatport ;
   - `tracks_todo.csv` — titres visibles sans genre canonique Beatport, `deezer_id`
     numérique, **aucun** lien `catalog_albums` ;
   - `albums_known.csv` — albums dont les genres sont déjà stockés (jamais relus).

2. **fetch** par salves, en parallèle par shards (un terminal par shard) :
   ```bash
   python worker/genre_backfill/backfill_album_genres.py fetch --shard 0/3
   python worker/genre_backfill/backfill_album_genres.py fetch --shard 1/3
   python worker/genre_backfill/backfill_album_genres.py fetch --shard 2/3
   ```
   - (a) `GET /album/{id}` par album à lire ; (b) `GET /track/{deezer_id}` → id d'album
     → `GET /album/{id}`. Un album déjà lu (dans le run, dans n'importe quel NDJSON de
     `data/out/`, ou présent dans `albums_known.csv`) n'est **jamais** relu.
   - Débit `DEEZER_RATE` (env, défaut `1.0` req/s par process), back-off sur le code
     d'erreur Deezer 4 (quota), une erreur réseau n'arrête pas le run (comptée, retentée
     au run suivant), `--limit N` borne le nombre d'éléments traités.
   - **Reprise** : chaque shard ajoute à `data/out/shard-M-of-N.ndjson` (faits) et
     `.done` (réponses définitives sans fait : not-found, titre sans album). Au
     démarrage tous les fichiers de `data/out/` sont relus → relancer ne refait pas le
     travail fait (même après un kill, même avec un autre découpage de shards).

3. **push** vers le script OPS (dry-run par défaut) :
   ```bash
   python worker/genre_backfill/backfill_album_genres.py push          # dry-run
   # → lire les compteurs ; DUMP PROD chiffré (docs/restore.md)
   python worker/genre_backfill/backfill_album_genres.py push --apply  # écrit
   python worker/genre_backfill/backfill_album_genres.py push          # re-dry-run : 0 changement
   ```

## Format NDJSON

Un fait par ligne ; un fait `album` précède toujours les `track_album` qui le citent :

```json
{"kind": "album", "deezer_album_id": "302127", "album": {"id": "302127", "title": "Discovery", "record_type": "album", "release_date": "2001-03-07", "label": "Parlophone", "genres": ["Dance", "Electro"]}}
{"kind": "track_album", "catalog_id": 42, "deezer_track_id": "3135556", "deezer_album_id": "302127"}
```

`genres` = `[]` si Deezer n'a pas de genre pour l'album (valeur écrite), `null` si le
payload ne portait pas de clé `genres` (colonne laissée intacte).

## Volumes attendus

~714k appels au total (albums connus + titres sans album → album). Le benchmark C16
(`docs/c16-benchmark/dz_fetch.py`, ~4 req/s par process) donne **12-15 h** avec 2-3
shards en parallèle — soit `DEEZER_RATE=4`. Au défaut prudent `DEEZER_RATE=1.0`, compter
~66 h (3 shards) à ~100 h (2 shards). Monter le débit seulement si les codes 4 restent
rares (compteur `quota_errors` en fin de salve). Lancer par salves (`--limit`) depuis un terminal perso : un run
long piloté depuis une session Claude meurt au redémarrage de la session.

---

# Rattrapage du classement — voisins audio exacts (C16 L6)

Le classifieur de genre vote sur les genres Beatport des **20 plus proches voisins audio**
d'un titre (embeddings EffNet 1280-d de `track_embeddings`). Sur le VPS, c'est une requête
pgvector par titre (~0,6 s) → ~73 h pour le stock de ~441k titres : interdit (fair-use
CPU, leçon AV10). On rapatrie donc les embeddings **une fois** sur le PC et on calcule les
voisins ici, exactement ; le VPS ne fait que lire le résultat.

## Prérequis

- Python 3.11+ et numpy sur l'hôte : `pip install -r worker/genre_backfill/requirements.txt`
  (pas de Docker), alias SSH `diggy-vps`.
- `server/api/scripts/classify_genres.py` **déployé** et le modèle
  `server/workers/genre_model/model.json` livré dans l'image (sinon le script refuse, code 2).

## Séquence

1. **pull** (lecture seule, canal `ssh diggy-vps … psql`, lots keyset reprenables) :
   ```bash
   python worker/genre_backfill/knn_backfill.py pull            # pool puis cibles
   python worker/genre_backfill/knn_backfill.py pull --only targets
   ```
   - `data/pool/` : titres étiquetés Beatport visibles (`genre_source='beatport'`,
     `genre_id` renseigné, `hidden_reason IS NULL`) embeddés pour le modèle courant —
     `catalog_id`, `genre_id`, vecteur ;
   - `data/targets/` : titres visibles embeddés sans genre `beatport`/`admin` — `catalog_id`,
     vecteur.
   - Transfert : `COPY … TO STDOUT` au format texte (vecteur pgvector `[f1,…]`), compressé
     par `gzip -1` **sur le VPS** dans le tube ssh, décompressé ici en flux. Stockage : un
     `.npz` par lot (vecteurs **float16**) + `checkpoint.json`. Un lot est écrit puis
     renommé avant que le checkpoint avance : une interruption ne perd que le lot en cours,
     relancer reprend au dernier id. `--lot-size` (défaut 20000), `--restart` repart de zéro.

2. **knn** (calcul local, aucun réseau) :
   ```bash
   python worker/genre_backfill/knn_backfill.py knn                 # toutes les cibles
   python worker/genre_backfill/knn_backfill.py knn --shard 0/2     # un terminal par shard
   python worker/genre_backfill/knn_backfill.py knn --limit 5000    # salve d'essai
   ```
   - Voisins **exacts** par similarité cosinus, cibles contre pool, k=20 (le même k que
     `collect_signals`). Le pool ne contient que des étiquetés, donc « les 20 premiers du
     pool » = « les 20 premiers voisins étiquetés » de la prod. Du plus proche au plus loin,
     égalités départagées par le plus petit `catalog_id`, un titre n'est jamais son propre
     voisin.
   - Calcul par blocs float32 : mémoire ≈ pool float16 + `--pool-block` × 5 Ko +
     `--target-block` × `--pool-block` × 4 o (défauts 32768 / 2048 → ~0,4 Go en plus du pool).
   - Sortie `data/knn/shard-M-of-N.ndjson`, une ligne par cible :
     `{"catalog_id": 123, "knn": [genre_id, …]}`. Reprise : checkpoint par bloc de cibles
     (dernier id + offset du fichier, tronqué à la relance).

3. **push** vers le script OPS (dry-run par défaut) :
   ```bash
   cat worker/genre_backfill/data/knn/*.ndjson | ssh diggy-vps \
     "cd /root/diggy && docker compose exec -T api python scripts/classify_genres.py --input -"
   # → lire compteurs, histogrammes de confiance et échantillons ; DUMP PROD chiffré (docs/restore.md)
   cat worker/genre_backfill/data/knn/*.ndjson | ssh diggy-vps \
     "cd /root/diggy && docker compose exec -T api python scripts/classify_genres.py --input - --apply --max-writes 100000"
   # passes suivantes : ajouter --after-id <valeur affichée en fin de rapport>, à quelques jours d'écart
   # re-dry-run final : written = cleared = 0
   ```
   `--max-writes` étale la vague d'UPDATE sur `catalog` (churn autovacuum, AV10).

## Volumes et durées estimés (~1 M vecteurs en tout)

| Étape | Ordre de grandeur |
|-------|-------------------|
| Transfert | ~13 Ko de texte par vecteur → ~13 Go bruts, ~5-6 Go après `gzip -1`, ~15-30 min sur une ligne résidentielle ; ~50 lots de 20k |
| Disque local | float16 → 2,5 Ko par vecteur → ~2,5 Go |
| knn | ~441k × ~600k × 1280 × 2 ≈ 7·10¹⁴ flop → ~1-3 h sur un PC 8 cœurs récent (BLAS multi-thread) |
| Script OPS | signaux SQL par lots de 500, sans pgvector ; quelques heures pour le stock |

## Différence assumée avec la prod

Ici le KNN est **exact** ; la tâche nocturne (lot suivant) passe par l'index HNSW de
pgvector, **approché**. Quelques voisins en bordure peuvent différer, le vote sur 20 en
est à peine affecté. Les cibles embeddées après le pull n'ont pas de voisins dans le
fichier (compteur `knn_missing_embedded` du rapport — ils sont classés sans vote audio) :
si leur volume compte, refaire `pull` + `knn` dans un `--workdir` neuf (le checkpoint
`knn` d'un ancien workdir sauterait les cibles d'id inférieur à son dernier id).

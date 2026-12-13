# Entraînement du classifieur de genre (C16 L5b) — outil LOCAL

Produit `server/workers/genre_model/model.json`, lu en Python pur par
`server/workers/genre_classifier.py` (le serveur n'a ni numpy ni scikit-learn). Tourne sur le
PC de l'opérateur, Python local (pas de Docker) :

```bash
pip install -r worker/genre_classifier/requirements.txt
```

Les variables sont calculées par `featurize` du SERVEUR (importé, jamais réimplémenté ici) :
mêmes chiffres à l'entraînement et en prod. La simulation des trous de la cible (bpm, année,
audio, Deezer) est faite ICI seulement.

Piège : `HistGradientBoostingClassifier` est cassé sur le Python local de William (benchmark) →
régression logistique, comme le benchmark.

## Entrées (exports de prod en LECTURE SEULE)

Depuis le VPS (`docker compose exec -T api …`, script `export_genre_signals.py`, lecture seule) :

| Fichier | Commande |
|---|---|
| `train.ndjson` | `python scripts/export_genre_signals.py --population beatport --sample 20000 --seed 7 --knn` |
| `gold.ndjson` | `python scripts/export_genre_signals.py --ids-file /tmp/gold_ids.txt --knn` (les 320 `catalog_id` de `validation_answers.json`) |
| `target.ndjson` (optionnel) | `python scripts/export_genre_signals.py --population target --after-id <id> --limit 3000 --knn` (taux de trous de la cible) |
| `taxonomy.json` | `psql … -At -c "SELECT json_agg(t) FROM (SELECT id, beatport_id, kind, name, parent_id, category, family FROM genre_taxonomy) t"` |

`--knn` coûte ~0,6 s/titre (pgvector) : à réserver aux petits volumes ci-dessus. Sans `--knn` à
l'entraînement, les variables audio sont constantes et le modèle les ignore — l'exporter de la
même façon pour le gold set et la cible. La taxonomie doit venir de la base (les labels pointent
vers les PK `genre_taxonomy`) ; la réponse API sauvée par `seed_genre_taxonomy.py --save-json`
ne porte pas ces PK.

## Entraîner

```bash
python worker/genre_classifier/train.py --train train.ndjson --gold gold.ndjson \
    --answers docs/c16-benchmark/validation_answers.json --taxonomy taxonomy.json \
    --target-sample target.ndjson --out server/workers/genre_model/model.json
```

- **A (genre)** : régression logistique multinomiale (StandardScaler, C=0,1) sur les titres
  Beatport, trous de la cible simulés ; holdout 20 % rapporté.
- **B (électro / Autre)** : régression logistique binaire (C=0,5) sur le gold set, validée lot 1 →
  lot 2 et lot 2 → lot 1, puis réentraînée sur tout le gold set.

## Rapport

Stdout + `<out>.report.txt` : couverture et justesse électro / Autre aux seuils 0,6-0,9 dans les
deux sens ; justesse genre fin / famille sur les réponses électro selon le seuil ; seuils proposés
= le plus bas atteignant la cible de la DoD (électro / Autre 90 % dans LES DEUX sens, genre fin
85 %, famille 85 %) sur au moins 10 titres. Cible non atteinte → le rapport l'écrit et le modèle
prend la valeur la plus stricte de la grille (`metrics.targets_met` à false). Les seuils restent
surchargeables en prod par `GENRE_MODEL_BINARY_MIN` / `GENRE_MODEL_FINE_MIN` /
`GENRE_MODEL_FAMILY_MIN`.

Gold set : `not_electronic` → Autre ; `model` / `other_genre` → genre par NOM (genres, pas
sous-genres), Autre si Open Format ; `unsure` ignoré ; un nom introuvable est compté et listé.
